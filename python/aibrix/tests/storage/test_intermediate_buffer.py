# Copyright 2024 The Aibrix Team.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
# 	http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Intermediate buffer policies, workers, stores, and storage integration tests."""

import asyncio
import logging
from dataclasses import FrozenInstanceError, is_dataclass, replace
from io import BytesIO, StringIO
from unittest.mock import AsyncMock

import pytest

from aibrix.storage import LocalStorage
from aibrix.storage.base import PutObjectOptionsBuilder
from aibrix.storage.intermediate_buffer import (
    BufferedEntry,
    BufferSpec,
    _create_prefix_buffer,
    _IntermediateBuffer,
    _LocalIntermediateStore,
    _MemoryIntermediateStore,
    _PrefixUnlimitedBuffer,
    _PreparedFlushEntry,
    _PreparedStoreFlush,
    _QueuedMemoryIntermediateStore,
)
from aibrix.storage.reader import Reader


@pytest.mark.parametrize(
    "factory,field",
    [
        (lambda: BufferedEntry(b"value", "text/plain", {"source": "test"}), "data"),
        (lambda: BufferSpec("memory"), "provider"),
        (lambda: _PreparedFlushEntry(0, "key", None), "index"),
        (lambda: _PreparedStoreFlush([]), "entries"),
    ],
)
def test_buffer_records_are_slotted_frozen_dataclasses(factory, field):
    record = factory()
    assert is_dataclass(record)
    assert not hasattr(record, "__dict__")
    assert replace(record) == record
    with pytest.raises(FrozenInstanceError):
        setattr(record, field, getattr(record, field))


def test_buffer_reference_is_slotted_frozen_dataclass(tmp_path):
    storage = LocalStorage(str(tmp_path / "storage"))
    reference = storage.get_global_buffer_reference("layout", provider="memory")
    try:
        assert is_dataclass(reference)
        assert not hasattr(reference, "__dict__")
        assert replace(reference) == reference
        with pytest.raises(FrozenInstanceError):
            reference.prefix = "changed"
    finally:
        reference.buffer.close()


@pytest.mark.asyncio
async def test_memory_store_reuses_records_across_retry_and_preserves_newer_version():
    store = _MemoryIntermediateStore()
    await store.stage("first", BufferedEntry(b"old"))
    await store.stage("second", BufferedEntry(b"second"))
    await store.drop("first")
    queue = store._queue
    staged = list(queue)
    assert store._latest["first"] is staged[2]
    assert await store.load("first") == (None, True)

    prepared = await store.prepare_flush(2)
    retried = await store.prepare_flush(2)
    assert prepared.entries is not retried.entries
    for index in range(2):
        assert prepared.entries[index] is staged[index]
        assert retried.entries[index] is staged[index]
    assert store._queue is queue
    assert len(queue) == 3

    newer = BufferedEntry(b"new")
    await store.stage("first", newer)
    latest = queue[-1]
    await store.done_flush(prepared)
    assert store._queue is queue
    assert store._latest["first"] is latest
    assert await store.load("first") == (newer, True)
    assert await store.load("second") == (None, False)
    remaining = await store.prepare_flush()
    assert remaining.entries[0] is staged[2]
    assert remaining.entries[1] is latest
    assert [item.index for item in remaining.entries] == [2, 3]
    await store.done_flush(remaining)
    assert store._queue is queue
    assert not store.has_entries()
    assert store.item_count() == 0
    assert await store.load("first") == (None, False)
    store.close()


@pytest.mark.asyncio
async def test_queued_memory_store_transfers_existing_records_without_mutation():
    store = _QueuedMemoryIntermediateStore()
    await store.stage("key", BufferedEntry(b"old"))
    await store.stage("key", None)
    await store.stage("key", BufferedEntry(b"new"))
    queue = store._queue
    staged = list(queue)
    first = await store.flush(2)
    assert first.entries[0] is staged[0]
    assert first.entries[1] is staged[1]
    assert store._queue is queue
    last = await store.flush()
    assert last.entries[0] is staged[2]
    assert store._queue is queue
    assert not store.has_entries()
    assert [item.entry for item in first.entries] == [BufferedEntry(b"old"), None]
    assert last.entries[0].entry == BufferedEntry(b"new")
    store.close()


@pytest.mark.parametrize("key", ["ascii/key", "caf\u00e9/\u96ea"])
@pytest.mark.parametrize("tombstone", [False, True])
def test_buffer_key_size_preserves_utf8_and_metadata_accounting(key, tombstone):
    buffer = _create_prefix_buffer(None, BufferSpec("memory"), AsyncMock())
    entry = (
        None if tombstone else BufferedEntry(b"value", "type", {"field": "caf\u00e9"})
    )
    try:
        expected = len(key.encode("utf-8"))
        if entry is not None:
            expected += len(b"value") + len("type") + len("field") + len("caf\u00e9")
        assert buffer._entry_size(key, entry) == expected
    finally:
        buffer.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["memory", "local"])
@pytest.mark.parametrize("policy", ["unlimited", "boundflush"])
@pytest.mark.parametrize("data", [b"", b"raw", "caf\u00e9"])
async def test_storage_put_object_with_reference_preserves_payload_and_metadata(
    tmp_path, provider, policy, data
):
    storage = LocalStorage(str(tmp_path / "storage"))
    reference = storage.get_global_buffer_reference(
        "raw-writes",
        provider=provider,
        policy=policy,
        max_items=8,
        local_path=str(tmp_path / "intermediate"),
        persist_delay_ms=60000,
    )
    options = PutObjectOptionsBuilder().buffer_instance(reference).build()
    metadata = {"source": "raw-write"}
    try:
        assert await storage.put_object(
            "objects/item", data, "text/plain", metadata, options=options
        )
        await reference.buffer.flush()
        assert await storage.get_object("objects/item") == (
            data.encode("utf-8") if isinstance(data, str) else data
        )
        head = await storage.head_object("objects/item")
        assert head.content_type == "text/plain"
        assert head.metadata == metadata
    finally:
        reference.buffer.close()


@pytest.mark.asyncio
async def test_storage_put_object_with_reference_admits_before_conversion(tmp_path):
    started = asyncio.Event()
    release = asyncio.Event()
    encoded = []

    class GatedStorage(LocalStorage):
        async def put_object(self, key, data, **kwargs):
            if "options" in kwargs:
                assert kwargs["options"] is options
            return await super().put_object(key, data, **kwargs)

        async def _persist_buffered_entries(self, entries):
            started.set()
            await release.wait()
            await super()._persist_buffered_entries(entries)

    class ObservedText(str):
        def encode(self, *args, **kwargs):
            encoded.append(str(self))
            return super().encode(*args, **kwargs)

    storage = GatedStorage(str(tmp_path / "storage"))
    reference = storage.get_global_buffer_reference(
        "admission", provider="memory", policy="boundflush", max_items=1
    )
    options = PutObjectOptionsBuilder().buffer_instance(reference).build()
    pending = None
    try:
        await storage.put_object("objects/first", b"first", options=options)
        await storage.put_object("objects/second", b"second", options=options)
        await asyncio.wait_for(started.wait(), timeout=1)
        slots = reference.buffer._write_slots
        assert slots.qsize() == 0
        pending = asyncio.create_task(
            storage.put_object("objects/third", ObservedText("third"), options=options)
        )
        await asyncio.sleep(0)
        assert not pending.done()
        assert encoded == []
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
        assert slots.qsize() == 0
        release.set()
        await reference.buffer.flush()
        assert slots.qsize() == slots.maxsize
        assert await storage.get_object("objects/first") == b"first"
        assert await storage.get_object("objects/second") == b"second"
        assert not await storage.object_exists("objects/third")
    finally:
        release.set()
        if pending is not None and not pending.done():
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
        reference.buffer.close()


@pytest.mark.asyncio
async def test_storage_put_object_with_reference_conversion_failure_restores_capacity(
    tmp_path,
):
    storage = LocalStorage(str(tmp_path / "storage"))
    reference = storage.get_global_buffer_reference(
        "conversion", provider="memory", policy="boundflush", max_items=8
    )
    options = PutObjectOptionsBuilder().buffer_instance(reference).build()
    try:
        slots = reference.buffer._write_slots
        with pytest.raises(UnicodeEncodeError):
            await storage.put_object("objects/bad", "\ud800", options=options)
        assert slots.qsize() == slots.maxsize
        assert not reference.buffer.has_entries()
        assert await storage.put_object("objects/good", "good", options=options)
        await reference.buffer.flush()
        assert await storage.get_object("objects/good") == b"good"
        assert slots.qsize() == slots.maxsize
    finally:
        reference.buffer.close()


@pytest.mark.asyncio
async def test_storage_put_object_with_reference_close_rejects_waiting_producers(
    tmp_path,
):
    started = asyncio.Event()
    release = asyncio.Event()

    class GatedStorage(LocalStorage):
        async def _persist_buffered_entries(self, entries):
            started.set()
            await release.wait()
            await super()._persist_buffered_entries(entries)

    storage = GatedStorage(str(tmp_path / "storage"))
    reference = storage.get_global_buffer_reference(
        "closing", provider="memory", policy="boundflush", max_items=1
    )
    options = PutObjectOptionsBuilder().buffer_instance(reference).build()
    await storage.put_object("objects/first", b"first", options=options)
    await storage.put_object("objects/second", b"second", options=options)
    await asyncio.wait_for(started.wait(), timeout=1)
    pending = [
        asyncio.create_task(
            storage.put_object(f"objects/{i}", "waiting", options=options)
        )
        for i in range(5)
    ]
    await asyncio.sleep(0)
    reference.buffer.close()
    results = await asyncio.wait_for(
        asyncio.gather(*pending, return_exceptions=True), timeout=1
    )
    assert all(
        isinstance(result, RuntimeError)
        and str(result) == "Intermediate buffer is closed"
        for result in results
    )
    with pytest.raises(RuntimeError, match="Intermediate buffer is closed"):
        await storage.put_object("objects/new", "new", options=options)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "data_factory",
    [
        lambda: BytesIO(b"stream"),
        lambda: StringIO("caf\u00e9"),
        lambda: Reader(BytesIO(b"reader")),
    ],
)
async def test_storage_put_object_with_reference_preserves_streams(
    tmp_path, data_factory
):
    storage = LocalStorage(str(tmp_path / "storage"))
    reference = storage.get_global_buffer_reference("streams", provider="memory")
    options = PutObjectOptionsBuilder().buffer_instance(reference).build()
    data = data_factory()
    expected = (
        b"caf\xc3\xa9"
        if isinstance(data, StringIO)
        else (b"reader" if isinstance(data, Reader) else b"stream")
    )
    try:
        assert await storage.put_object("objects/item", data, options=options)
        await reference.buffer.flush()
        assert await storage.get_object("objects/item") == expected
        assert options.buffer_reference is reference
    finally:
        reference.buffer.close()


@pytest.mark.asyncio
async def test_put_object_buffer_reuses_prefix_and_cleans_when_empty(tmp_path):
    storage = LocalStorage(str(tmp_path / "storage"))
    buffer_root = tmp_path / "buffer-root"
    buffer_options = (
        PutObjectOptionsBuilder()
        .buffer(
            ".multipart/session-1",
            "local",
            local_path=str(buffer_root),
        )
        .build()
    )

    assert await storage.put_object(
        ".multipart/session-1/metadata",
        b"metadata",
        options=buffer_options,
    )
    assert await storage.put_object(
        ".multipart/session-1/part_00001",
        b"part-1",
        options=buffer_options,
    )

    assert await storage.object_exists(".multipart/session-1/metadata")
    assert await storage.get_object(".multipart/session-1/metadata") == b"metadata"
    assert await storage.get_object_size(".multipart/session-1/part_00001") == 6
    assert not (storage.base_path / ".multipart" / "session-1" / "metadata").exists()
    assert buffer_root.exists()

    await storage.delete_object(".multipart/session-1/metadata")
    assert await storage.get_object(".multipart/session-1/part_00001") == b"part-1"

    await storage.delete_object(".multipart/session-1/part_00001")
    with pytest.raises(FileNotFoundError):
        await storage.get_object(".multipart/session-1/part_00001")
    assert buffer_root.exists()


@pytest.mark.asyncio
async def test_buffer_flush_persists_entries(tmp_path):
    storage = LocalStorage(str(tmp_path / "storage"))
    buffer_root = tmp_path / "buffer-root"
    buffer_options = (
        PutObjectOptionsBuilder()
        .buffer(
            "buffered/output",
            "local",
            local_path=str(buffer_root),
        )
        .build()
    )

    assert await storage.put_object(
        "buffered/output/result.jsonl",
        b'{"ok":true}\n',
        content_type="application/jsonl",
        metadata={"stage": "buffered"},
        options=buffer_options,
    )

    reference = storage.get_buffer_reference("buffered/output", provider=None)
    assert reference is not None
    result = await reference.buffer.flush()

    assert result is None
    assert await storage.get_object("buffered/output/result.jsonl") == b'{"ok":true}\n'
    object_metadata = await storage.head_object("buffered/output/result.jsonl")
    assert object_metadata.content_type == "application/jsonl"
    assert object_metadata.metadata == {"stage": "buffered"}


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["prefix", "global"])
async def test_buffer_reference_flush_returns_none(tmp_path, scope):
    storage = LocalStorage(str(tmp_path / "storage"))
    prefix = "buffered/output"
    key = f"{prefix}/result"
    if scope == "prefix":
        reference = storage.get_buffer_reference(prefix, provider="memory")
    else:
        reference = storage.get_global_buffer_reference("output", provider="memory")
    assert reference is not None
    try:
        await reference.buffer.put(key, BufferedEntry(data=b"value"))
        assert await reference.buffer.flush() is None
        assert not reference.buffer.has_entries()
        assert await storage.get_object(key) == b"value"
    finally:
        reference.buffer.close()


@pytest.mark.asyncio
async def test_buffer_prefix_allows_parent_and_child_buffers(tmp_path):
    storage = LocalStorage(str(tmp_path / "storage"))

    root_buffer = PutObjectOptionsBuilder().buffer("buffered", "memory").build()
    leaf_buffer = PutObjectOptionsBuilder().buffer("buffered/output", "memory").build()

    assert await storage.put_object("buffered/root.json", b"{}", options=root_buffer)
    assert await storage.put_object(
        "buffered/output/result.jsonl",
        b'{"ok":true}\n',
        options=leaf_buffer,
    )
    assert await storage.get_object("buffered/root.json") == b"{}"
    assert await storage.get_object("buffered/output/result.jsonl") == b'{"ok":true}\n'


@pytest.mark.asyncio
async def test_boundflush_buffer_policy_flushes_when_capacity_reached(tmp_path):
    storage = LocalStorage(str(tmp_path / "storage"))
    options = (
        PutObjectOptionsBuilder()
        .buffer("buffered/unlock", "memory")
        .boundflush(max_items=1, persist_delay_ms=60000)
        .build()
    )

    assert await storage.put_object(
        "buffered/unlock/request-1",
        b"done:etag-1",
        options=options,
    )

    buffer_reference = storage.get_buffer_reference(
        "buffered/unlock",
        provider="memory",
        policy="boundflush",
        max_items=1,
        persist_delay_ms=60000,
    )
    assert buffer_reference is not None
    await buffer_reference.buffer.wait_for_storage_flush()

    assert await storage.get_object("buffered/unlock/request-1") == b"done:etag-1"
    assert (storage.base_path / "buffered" / "unlock" / "request-1").exists()


@pytest.mark.asyncio
async def test_memory_boundflush_query_warns_and_waits_for_flush_boundary(
    tmp_path, caplog
):
    flush_started = asyncio.Event()
    allow_flush = asyncio.Event()
    persisted_entries = []

    async def blocking_flush(entries):
        flush_started.set()
        await allow_flush.wait()
        persisted_entries.extend(entries)

    buffer = _create_prefix_buffer(
        "buffered/unlock",
        BufferSpec(
            provider="memory",
            policy="boundflush",
            max_items=1,
            persist_delay_ms=60000,
        ),
        blocking_flush,
    )

    caplog.set_level(logging.WARNING, logger="aibrix.storage.intermediate_buffer")
    await buffer.put("buffered/unlock/request-1", BufferedEntry(data=b"done:etag-1"))
    await asyncio.wait_for(flush_started.wait(), timeout=1)

    read_task = asyncio.create_task(buffer.get("buffered/unlock/request-1"))
    await asyncio.sleep(0)
    assert not read_task.done()
    assert persisted_entries == []

    allow_flush.set()
    entry, has_pending_operation = await asyncio.wait_for(read_task, timeout=1)

    assert entry is None
    assert not has_pending_operation
    await buffer.wait_for_storage_flush()
    assert [(key, persisted.data) for key, persisted in persisted_entries] == [
        ("buffered/unlock/request-1", b"done:etag-1")
    ]
    assert "forces a storage flush barrier" in caplog.text


@pytest.mark.asyncio
async def test_memory_boundflush_exists_warns_and_waits_for_flush_boundary(
    tmp_path, caplog
):
    flush_started = asyncio.Event()
    allow_flush = asyncio.Event()
    persisted_entries = []

    async def blocking_flush(entries):
        flush_started.set()
        await allow_flush.wait()
        persisted_entries.extend(entries)

    buffer = _create_prefix_buffer(
        "buffered/unlock",
        BufferSpec(
            provider="memory",
            policy="boundflush",
            max_items=1,
            persist_delay_ms=60000,
        ),
        blocking_flush,
    )

    caplog.set_level(logging.WARNING, logger="aibrix.storage.intermediate_buffer")
    await buffer.put("buffered/unlock/request-1", BufferedEntry(data=b"done:etag-1"))
    await asyncio.wait_for(flush_started.wait(), timeout=1)

    exists_task = asyncio.create_task(buffer.exists("buffered/unlock/request-1"))
    await asyncio.sleep(0)
    assert not exists_task.done()
    assert persisted_entries == []

    allow_flush.set()
    exists = await asyncio.wait_for(exists_task, timeout=1)

    assert exists is False
    await buffer.wait_for_storage_flush()
    assert [(key, persisted.data) for key, persisted in persisted_entries] == [
        ("buffered/unlock/request-1", b"done:etag-1")
    ]
    assert "forces a storage flush barrier" in caplog.text


@pytest.mark.asyncio
async def test_memory_boundflush_flush_preserves_stage_order(tmp_path):
    persisted_entries = []

    async def capture_flush(entries):
        persisted_entries.extend(entries)

    buffer = _create_prefix_buffer(
        "buffered/unlock",
        BufferSpec(
            provider="memory",
            policy="boundflush",
            max_items=8,
            persist_delay_ms=60000,
        ),
        capture_flush,
    )

    await buffer.put("buffered/unlock/request-2", BufferedEntry(data=b"two"))
    await buffer.put("buffered/unlock/request-1", BufferedEntry(data=b"one"))
    result = await buffer.flush()

    assert result is None
    assert [key for key, _ in persisted_entries] == [
        "buffered/unlock/request-2",
        "buffered/unlock/request-1",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["memory", "local"])
@pytest.mark.parametrize(
    "triggers",
    [
        {"max_items": 1},
        {"max_bytes": 1},
        {"persist_delay_ms": 10},
    ],
    ids=["items", "bytes", "delay"],
)
async def test_unlimited_worker_flushes_by_spec(tmp_path, provider, triggers):
    started = asyncio.Event()
    release = asyncio.Event()
    persisted = []

    async def persist(entries):
        started.set()
        await release.wait()
        persisted.extend(entries)

    buffer = _create_prefix_buffer(
        "buffered/output",
        BufferSpec(provider=provider, local_root=str(tmp_path / "buffer"), **triggers),
        persist,
    )
    key = "buffered/output/result"
    try:
        await buffer.put(key, BufferedEntry(data=b"value"))
        await asyncio.wait_for(started.wait(), timeout=1)
        worker = buffer._flush_task
        assert worker is not None
        entry, pending = await buffer.get(key)
        assert pending and entry.data == b"value"
        assert buffer.has_entries()
        release.set()
        await asyncio.wait_for(worker, timeout=1)
        assert [(key, entry.data) for key, entry in persisted] == [(key, b"value")]
        assert await buffer.get(key) == (None, False)
        assert not buffer.has_entries()
    finally:
        release.set()
        buffer.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["memory", "local"])
async def test_unlimited_worker_retries_without_new_signal(tmp_path, provider):
    failed = asyncio.Event()
    recovered = asyncio.Event()
    allow_recovery = asyncio.Event()
    attempts = []

    async def persist(entries):
        attempts.append(entries)
        if len(attempts) == 1:
            failed.set()
            raise RuntimeError("backend unavailable")
        await allow_recovery.wait()
        recovered.set()

    buffer = _create_prefix_buffer(
        "buffered/output",
        BufferSpec(
            provider=provider,
            local_root=str(tmp_path / "buffer"),
            persist_delay_ms=0,
        ),
        persist,
    )
    key = "buffered/output/result"
    try:
        await buffer.delete(key)
        await asyncio.wait_for(failed.wait(), timeout=1)
        worker = buffer._flush_task
        assert worker is not None
        assert await buffer.get(key) == (None, True)
        assert buffer.has_entries()
        allow_recovery.set()
        await asyncio.wait_for(recovered.wait(), timeout=1)
        await asyncio.wait_for(worker, timeout=1)
        assert attempts == [[(key, None)], [(key, None)]]
        assert await buffer.get(key) == (None, False)
    finally:
        allow_recovery.set()
        buffer.close()


@pytest.mark.asyncio
async def test_unlimited_worker_concurrent_flushes_pin_generation():
    started = asyncio.Event()
    release_first = asyncio.Event()
    second_started = asyncio.Event()
    release_second = asyncio.Event()
    persisted = []

    async def persist(entries):
        if not persisted:
            started.set()
            await release_first.wait()
        else:
            second_started.set()
            await release_second.wait()
        persisted.extend(entries)

    buffer = _create_prefix_buffer(
        "buffered/output", BufferSpec(provider="memory"), persist
    )
    first = ("buffered/output/first", BufferedEntry(data=b"one"))
    second = ("buffered/output/second", BufferedEntry(data=b"two"))
    requests = []
    try:
        await buffer.put(*first)
        requests = [asyncio.create_task(buffer.flush()) for _ in range(2)]
        await asyncio.wait_for(started.wait(), timeout=1)
        await buffer.put(*second)
        release_first.set()
        assert await asyncio.wait_for(asyncio.gather(*requests), timeout=1) == [
            None,
            None,
        ]
        await asyncio.wait_for(second_started.wait(), timeout=1)
        assert await buffer.get(second[0]) == (second[1], True)
        worker = buffer._flush_task
        release_second.set()
        await asyncio.wait_for(worker, timeout=1)
        assert persisted == [first, second]
    finally:
        release_first.set()
        release_second.set()
        buffer.close()
        await asyncio.gather(*requests, return_exceptions=True)


@pytest.mark.asyncio
async def test_unlimited_worker_close_cancels_persistence_and_request():
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def persist(entries):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    buffer = _create_prefix_buffer(
        "buffered/output", BufferSpec(provider="memory"), persist
    )
    await buffer.put("buffered/output/result", BufferedEntry(data=b"value"))
    request = asyncio.create_task(buffer.flush())
    await asyncio.wait_for(started.wait(), timeout=1)
    worker = buffer._flush_task
    buffer.close()
    with pytest.raises(RuntimeError, match="closed"):
        await request
    with pytest.raises(asyncio.CancelledError):
        await worker
    assert cancelled.is_set()
    assert not buffer.has_entries()
    with pytest.raises(RuntimeError, match="closed"):
        await buffer.put("buffered/output/later", BufferedEntry(data=b"later"))


@pytest.mark.asyncio
@pytest.mark.parametrize("policy", ["unlimited", "boundflush"])
async def test_prefix_flush_empty_returns_none(policy):
    persist = AsyncMock()
    buffer = _create_prefix_buffer(
        "buffered/output", BufferSpec(provider="memory", policy=policy), persist
    )
    try:
        assert await buffer.flush() is None
        persist.assert_not_awaited()
        assert not buffer.has_entries()
    finally:
        buffer.close()


@pytest.mark.asyncio
async def test_memory_unlimited_flush_preserves_stage_order(tmp_path):
    persist = AsyncMock()
    buffer = _create_prefix_buffer(
        "buffered/unlock",
        BufferSpec(
            provider="memory",
            policy="unlimited",
        ),
        persist,
    )

    await buffer.put("buffered/unlock/request-2", BufferedEntry(data=b"two"))
    await buffer.put("buffered/unlock/request-1", BufferedEntry(data=b"one"))
    result = await buffer.flush()

    assert result is None
    assert [key for key, _ in persist.await_args.args[0]] == [
        "buffered/unlock/request-2",
        "buffered/unlock/request-1",
    ]


@pytest.mark.asyncio
async def test_memory_unlimited_flush_preserves_overwritten_versions(tmp_path):
    persist = AsyncMock()
    buffer = _create_prefix_buffer(
        "buffered/unlock",
        BufferSpec(
            provider="memory",
            policy="unlimited",
        ),
        persist,
    )

    await buffer.put("buffered/unlock/request-1", BufferedEntry(data=b"old"))
    await buffer.put("buffered/unlock/request-2", BufferedEntry(data=b"two"))
    await buffer.put("buffered/unlock/request-1", BufferedEntry(data=b"new"))
    result = await buffer.flush()

    assert result is None
    assert [(key, entry.data) for key, entry in persist.await_args.args[0]] == [
        ("buffered/unlock/request-1", b"old"),
        ("buffered/unlock/request-2", b"two"),
        ("buffered/unlock/request-1", b"new"),
    ]


@pytest.mark.asyncio
async def test_memory_unlimited_chunk_commit_keeps_newer_pending_version():
    flush_entries = AsyncMock(side_effect=[None, RuntimeError("flush failed"), None])
    buffer = _create_prefix_buffer(
        "buffered/unlock",
        BufferSpec(provider="memory", policy="unlimited", max_items=1),
        flush_entries,
    )
    key = "buffered/unlock/request-1"
    await buffer.put(key, BufferedEntry(data=b"old"))
    await buffer.put(key, BufferedEntry(data=b"new"))

    with pytest.raises(RuntimeError, match="flush failed"):
        await buffer.flush()

    assert flush_entries.await_args_list[0].args[0] == [
        (key, BufferedEntry(data=b"old"))
    ]
    assert await buffer.get(key) == (BufferedEntry(data=b"new"), True)
    assert await buffer.flush() is None
    assert flush_entries.await_args.args[0] == [(key, BufferedEntry(data=b"new"))]
    assert await buffer.get(key) == (None, False)
    assert not buffer.has_entries()


@pytest.mark.asyncio
async def test_memory_unlimited_drop_during_prepared_flush_keeps_later_writes():
    persist = AsyncMock()
    buffer = _create_prefix_buffer(
        "buffered/unlock",
        BufferSpec(provider="memory", policy="unlimited", max_items=1),
        persist,
    )
    key = "buffered/unlock/request-1"
    await buffer.put(key, BufferedEntry(data=b"old"))
    prepared = await buffer._store.prepare_flush(1)
    assert prepared is not None

    assert await buffer.delete(key)
    assert not await buffer.exists(key)
    await buffer.put(key, BufferedEntry(data=b"new"))
    await buffer._store.done_flush(prepared)

    assert await buffer.get(key) == (BufferedEntry(data=b"new"), True)
    assert await buffer.flush() is None
    assert [entry for call in persist.await_args_list for entry in call.args[0]] == [
        (key, None),
        (key, BufferedEntry(data=b"new")),
    ]
    assert not buffer.has_entries()


@pytest.mark.asyncio
async def test_memory_unlimited_failed_delete_keeps_tombstone_pending():
    persist = AsyncMock(side_effect=[None, RuntimeError("delete failed"), None])
    buffer = _create_prefix_buffer(
        "buffered/unlock",
        BufferSpec(provider="memory", policy="unlimited", max_items=1),
        persist,
    )
    key = "buffered/unlock/request-1"
    await buffer.put(key, BufferedEntry(data=b"old"))
    assert await buffer.delete(key)

    with pytest.raises(RuntimeError, match="delete failed"):
        await buffer.flush()

    assert persist.await_args_list[1].args[0] == [(key, None)]
    assert buffer.has_entries()
    assert not await buffer.exists(key)
    assert await buffer.flush() is None
    assert persist.await_args.args[0] == [(key, None)]
    assert not buffer.has_entries()


@pytest.mark.asyncio
async def test_memory_unlimited_partial_view_deletes_backend_only_key(tmp_path):
    storage = LocalStorage(str(tmp_path / "storage"))
    key = "buffered/output/result"
    await storage.put_object(key, b"persisted")
    reference = storage.get_buffer_reference(
        "buffered/output", provider="memory", policy="unlimited"
    )
    assert reference is not None
    store = reference.buffer._store

    assert await store.load(key) == (None, False)
    assert not await store.contains(key)
    assert await storage.get_object(key) == b"persisted"
    assert await storage.object_exists(key)

    await storage.delete_object(key)
    assert await store.load(key) == (None, True)
    assert await store.contains(key)
    assert (storage.base_path / key).exists()
    assert not await storage.object_exists(key)
    with pytest.raises(FileNotFoundError, match="pending delete"):
        await storage.get_object(key)
    with pytest.raises(FileNotFoundError, match="pending delete"):
        await storage.get_object_size(key)

    await reference.buffer.flush()
    assert await store.load(key) == (None, False)
    assert not await store.contains(key)
    assert not (storage.base_path / key).exists()


@pytest.mark.asyncio
async def test_memory_unlimited_delete_without_pending_write_stages_tombstone():
    persist = AsyncMock()
    buffer = _create_prefix_buffer(
        "buffered/output",
        BufferSpec(provider="memory", policy="unlimited"),
        persist,
    )
    key = "buffered/output/missing"
    assert await buffer.get(key) == (None, False)
    assert await buffer.delete(key)
    assert await buffer.get(key) == (None, True)
    assert await buffer.flush() is None
    persist.assert_awaited_once_with([(key, None)])
    assert await buffer.get(key) == (None, False)


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["memory", "local"])
@pytest.mark.parametrize("reinsert", [False, True])
async def test_unlimited_tombstone_deletes_backend_before_later_write(
    tmp_path, provider, reinsert
):
    storage = LocalStorage(str(tmp_path / "storage"))
    key = "buffered/output/result"
    await storage.put_object(key, b"persisted")
    options = (
        PutObjectOptionsBuilder()
        .buffer("buffered/output", provider, local_path=str(tmp_path / "buffer"))
        .build()
    )
    await storage.put_object(key, b"old", options=options)
    await storage.delete_object(key)
    if reinsert:
        await storage.put_object(key, b"new", options=options)

    # A replayed delete must not consume the newer buffered write.
    reference = storage.get_buffer_reference("buffered/output", provider=None)
    assert reference is not None
    await reference.buffer.flush()
    if reinsert:
        assert (storage.base_path / key).read_bytes() == b"new"
        assert await storage.get_object(key) == b"new"
    else:
        assert not (storage.base_path / key).exists()


@pytest.mark.asyncio
async def test_memory_unlimited_flush_failure_keeps_entries_buffered(tmp_path):
    flush_entries = AsyncMock(side_effect=[RuntimeError("flush failed"), None])
    buffer = _create_prefix_buffer(
        "buffered/unlock",
        BufferSpec(
            provider="memory",
            policy="unlimited",
        ),
        flush_entries,
    )

    await buffer.put("buffered/unlock/request-1", BufferedEntry(data=b"one"))

    with pytest.raises(RuntimeError, match="flush failed"):
        await buffer.flush()

    assert await buffer.get("buffered/unlock/request-1") == (
        BufferedEntry(data=b"one"),
        True,
    )

    result = await buffer.flush()

    assert result is None
    assert [(key, entry.data) for key, entry in flush_entries.await_args.args[0]] == [
        ("buffered/unlock/request-1", b"one")
    ]


@pytest.mark.asyncio
async def test_memory_boundflush_queue_preserves_all_stage_versions(tmp_path):
    persisted_entries = []

    async def capture_flush(entries):
        persisted_entries.extend(entries)

    buffer = _create_prefix_buffer(
        "buffered/unlock",
        BufferSpec(
            provider="memory",
            policy="boundflush",
            max_items=8,
            persist_delay_ms=60000,
        ),
        capture_flush,
    )

    await buffer.put("buffered/unlock/request-1", BufferedEntry(data=b"old"))
    await buffer.put("buffered/unlock/request-2", BufferedEntry(data=b"two"))
    await buffer.put("buffered/unlock/request-1", BufferedEntry(data=b"new"))
    result = await buffer.flush()

    assert result is None
    assert [(key, entry.data) for key, entry in persisted_entries] == [
        ("buffered/unlock/request-1", b"old"),
        ("buffered/unlock/request-2", b"two"),
        ("buffered/unlock/request-1", b"new"),
    ]


@pytest.mark.asyncio
async def test_queued_memory_buffer_flush_transfers_bounded_operations():
    buffer = _QueuedMemoryIntermediateStore()
    assert isinstance(buffer, _IntermediateBuffer)
    await buffer.stage("key", BufferedEntry(data=b"old"))
    await buffer.stage("key", None)
    await buffer.stage("key", BufferedEntry(data=b"new"))

    assert buffer.item_count() == 3
    queue = buffer._queue
    batch = await buffer.flush(2)
    assert buffer._queue is queue
    assert batch is not None
    assert [(item.index, item.key, item.entry) for item in batch.entries] == [
        (0, "key", BufferedEntry(data=b"old")),
        (1, "key", None),
    ]
    assert buffer.item_count() == 1
    assert buffer.has_entries()

    batch = await buffer.flush(2)
    assert buffer._queue is queue
    assert batch is not None
    assert [(item.index, item.entry) for item in batch.entries] == [
        (2, BufferedEntry(data=b"new")),
    ]
    assert buffer.item_count() == 0
    assert not buffer.has_entries()
    assert await buffer.flush() is None


@pytest.mark.asyncio
async def test_local_buffer_flush_transfers_bounded_operations(tmp_path):
    buffer = _LocalIntermediateStore(str(tmp_path / "segment"), str(tmp_path), None)
    assert isinstance(buffer, _IntermediateBuffer)
    await buffer.stage("first", BufferedEntry(data=b"one"))
    await buffer.stage("deleted", None)
    await buffer.stage("last", BufferedEntry(data=b"three"))

    batch = await buffer.flush(2)
    assert batch is not None
    assert [(item.key, item.entry) for item in batch.entries] == [
        ("first", BufferedEntry(data=b"one", metadata={})),
        ("deleted", None),
    ]
    assert await buffer.load("first") == (None, False)
    assert await buffer.load("deleted") == (None, False)
    assert buffer.item_count() == 1

    batch = await buffer.flush(2)
    assert batch is not None
    assert [(item.key, item.entry) for item in batch.entries] == [
        ("last", BufferedEntry(data=b"three", metadata={})),
    ]
    assert not buffer.has_entries()
    assert await buffer.flush() is None
    buffer.close()


@pytest.mark.asyncio
async def test_memory_boundflush_delete_flushes_then_backend_deletes(tmp_path, caplog):
    storage = LocalStorage(str(tmp_path / "storage"))
    options = (
        PutObjectOptionsBuilder()
        .buffer("buffered/unlock", "memory")
        .boundflush(max_items=8, persist_delay_ms=60000)
        .build()
    )

    assert await storage.put_object(
        "buffered/unlock/request-1",
        b"done:etag-1",
        options=options,
    )
    assert await storage.put_object(
        "buffered/unlock/request-2",
        b"done:etag-2",
        options=options,
    )

    caplog.set_level(logging.WARNING, logger="aibrix.storage.intermediate_buffer")
    await storage.delete_object("buffered/unlock/request-1")

    assert not await storage.object_exists("buffered/unlock/request-1")
    assert await storage.get_object("buffered/unlock/request-2") == b"done:etag-2"
    assert (storage.base_path / "buffered" / "unlock" / "request-2").exists()
    assert "forces a storage flush barrier" in caplog.text


@pytest.mark.asyncio
async def test_memory_boundflush_flush_failure_falls_back_to_unlimited_buffer(
    tmp_path, caplog
):
    attempts = 0
    fallback_complete = asyncio.Event()
    third_attempt_started = asyncio.Event()
    allow_third_attempt = asyncio.Event()

    async def flaky_flush(entries):
        nonlocal attempts
        attempts += 1
        if attempts <= 2:
            if attempts == 2:
                fallback_complete.set()
            raise RuntimeError("persist failed")
        third_attempt_started.set()
        await allow_third_attempt.wait()

    buffer = _create_prefix_buffer(
        "buffered/unlock",
        BufferSpec(
            provider="memory",
            policy="boundflush",
            max_items=1,
            persist_delay_ms=60000,
        ),
        flaky_flush,
    )

    caplog.set_level(logging.WARNING, logger="aibrix.storage.intermediate_buffer")
    await buffer.put("buffered/unlock/request-1", BufferedEntry(data=b"done:etag-1"))
    await asyncio.wait_for(fallback_complete.wait(), timeout=1)
    await asyncio.wait_for(third_attempt_started.wait(), timeout=1)

    entry, has_pending_operation = await buffer.get("buffered/unlock/request-1")

    assert attempts == 3
    assert entry == BufferedEntry(data=b"done:etag-1")
    assert has_pending_operation
    await buffer.wait_for_storage_flush()
    worker = buffer._fallback_store._flush_task
    allow_third_attempt.set()
    await asyncio.wait_for(worker, timeout=1)
    assert not buffer.has_entries()
    buffer.close()
    assert "retrying once" in caplog.text
    assert "falling back to unlimited buffering" in caplog.text
    assert "forces a storage flush barrier" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["memory", "local"])
async def test_boundflush_single_fallback_buffer_retries_until_recovery(
    tmp_path, provider, monkeypatch
):
    outage_observed = asyncio.Event()
    recovered = asyncio.Event()
    attempts = 0
    persisted = []

    async def persist(entries):
        nonlocal attempts
        attempts += 1
        if not recovered.is_set():
            if attempts >= 4:
                outage_observed.set()
            raise RuntimeError("backend unavailable")
        persisted.extend(entries)

    buffer = _create_prefix_buffer(
        "buffered",
        BufferSpec(
            provider=provider,
            policy="boundflush",
            local_root=str(tmp_path),
            max_items=1,
            persist_delay_ms=60000,
        ),
        persist,
    )
    fallback = buffer._fallback_store
    assert isinstance(fallback, _PrefixUnlimitedBuffer)
    fallback_flush = AsyncMock(wraps=fallback._flush_entries)
    monkeypatch.setattr(fallback, "_flush_entries", fallback_flush)
    try:
        await buffer.put("buffered/first", BufferedEntry(data=b"one"))
        bound_worker = buffer._flush_task
        await asyncio.wait_for(outage_observed.wait(), timeout=1)
        await asyncio.wait_for(bound_worker, timeout=1)
        worker = fallback._flush_task
        assert worker is not None
        await asyncio.wait_for(buffer.wait_for_storage_flush(), timeout=1)
        entry, pending = await buffer.get("buffered/first")
        assert pending and entry.data == b"one"

        await buffer.put("buffered/second", BufferedEntry(data=b"two"))
        await asyncio.wait_for(buffer.wait_for_storage_flush(), timeout=1)
        assert buffer._fallback_store is fallback
        entry, pending = await buffer.get("buffered/second")
        assert pending and entry.data == b"two"
        assert fallback._store.item_count() == 2

        recovered.set()
        # No new put or manual flush is needed to resume persistence.
        await asyncio.wait_for(worker, timeout=2)
        assert [(key, entry.data) for key, entry in persisted] == [
            ("buffered/first", b"one"),
            ("buffered/second", b"two"),
        ]
        assert not fallback.has_entries()
        assert not buffer.has_entries()
        assert fallback_flush.await_count >= 3
    finally:
        buffer.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["memory", "local"])
async def test_boundflush_fallback_delete_survives_inflight_commit(tmp_path, provider):
    retry_started = asyncio.Event()
    allow_retry = asyncio.Event()
    persisted = []
    attempts = 0

    async def persist(entries):
        nonlocal attempts
        attempts += 1
        if attempts <= 2:
            raise RuntimeError("backend unavailable")
        if attempts == 3:
            retry_started.set()
            await allow_retry.wait()
        persisted.extend(entries)

    buffer = _create_prefix_buffer(
        "buffered",
        BufferSpec(
            provider=provider,
            policy="boundflush",
            local_root=str(tmp_path),
            max_items=1,
        ),
        persist,
    )
    try:
        await buffer.put("buffered/key", BufferedEntry(data=b"old"))
        await asyncio.wait_for(retry_started.wait(), timeout=1)
        worker = buffer._fallback_store._flush_task
        assert await buffer.delete("buffered/key")
        assert await buffer.get("buffered/key") == (None, True)
        assert not await buffer.exists("buffered/key")
        allow_retry.set()
        await asyncio.wait_for(worker, timeout=1)
        assert [
            (key, None if entry is None else entry.data) for key, entry in persisted
        ] == [
            ("buffered/key", b"old"),
            ("buffered/key", None),
        ]
        assert not buffer.has_entries()
    finally:
        allow_retry.set()
        buffer.close()


@pytest.mark.asyncio
async def test_boundflush_wait_covers_all_chunks_in_detached_buffer():
    second_chunk_started = asyncio.Event()
    allow_second_chunk = asyncio.Event()
    calls = 0

    async def persist(entries):
        nonlocal calls
        calls += 1
        if calls == 2:
            second_chunk_started.set()
            await allow_second_chunk.wait()

    buffer = _create_prefix_buffer(
        "buffered",
        BufferSpec(provider="memory", policy="boundflush", max_items=1),
        persist,
    )
    try:
        await buffer.put("buffered/first", BufferedEntry(data=b"one"))
        await buffer.put("buffered/second", BufferedEntry(data=b"two"))
        waiter = asyncio.create_task(buffer.wait_for_storage_flush())
        await asyncio.wait_for(second_chunk_started.wait(), timeout=1)
        assert not waiter.done()
        allow_second_chunk.set()
        await asyncio.wait_for(waiter, timeout=1)
        assert calls == 2
    finally:
        allow_second_chunk.set()
        buffer.close()


@pytest.mark.asyncio
async def test_memory_boundflush_wait_targets_current_boundary_only(tmp_path):
    persisted_entries = []
    first_flush_started = asyncio.Event()
    allow_first_flush = asyncio.Event()
    second_flush_started = asyncio.Event()
    allow_second_flush = asyncio.Event()
    flush_calls = 0

    async def blocking_flush(entries):
        nonlocal flush_calls
        flush_calls += 1
        if flush_calls == 1:
            first_flush_started.set()
            await allow_first_flush.wait()
        else:
            second_flush_started.set()
            await allow_second_flush.wait()
        persisted_entries.extend(entries)

    buffer = _create_prefix_buffer(
        "buffered/unlock",
        BufferSpec(
            provider="memory",
            policy="boundflush",
            max_items=1,
            persist_delay_ms=60000,
        ),
        blocking_flush,
    )

    await buffer.put("buffered/unlock/request-1", BufferedEntry(data=b"done:etag-1"))
    await asyncio.wait_for(first_flush_started.wait(), timeout=1)

    wait_task = asyncio.create_task(buffer.wait_for_storage_flush())
    await asyncio.sleep(0)

    await buffer.put("buffered/unlock/request-2", BufferedEntry(data=b"done:etag-2"))
    allow_first_flush.set()

    await asyncio.wait_for(wait_task, timeout=1)
    assert persisted_entries == [
        ("buffered/unlock/request-1", BufferedEntry(data=b"done:etag-1"))
    ]

    await asyncio.wait_for(second_flush_started.wait(), timeout=1)
    allow_second_flush.set()
    await buffer.wait_for_storage_flush()
    assert [key for key, _ in persisted_entries] == [
        "buffered/unlock/request-1",
        "buffered/unlock/request-2",
    ]


@pytest.mark.asyncio
async def test_get_buffer_reference_reuses_existing_prefix_buffer(tmp_path):
    storage = LocalStorage(str(tmp_path / "storage"))

    first_reference = storage.get_buffer_reference(
        "buffered/unlock",
        provider="memory",
        policy="boundflush",
        max_items=8,
        max_bytes=4096,
        persist_delay_ms=1000,
    )
    second_reference = storage.get_buffer_reference(
        "buffered/unlock",
        provider="memory",
        policy="boundflush",
        max_items=8,
        max_bytes=4096,
        persist_delay_ms=1000,
    )

    assert first_reference is not None
    assert second_reference is not None
    assert first_reference == second_reference


@pytest.mark.asyncio
async def test_get_global_buffer_reference_reuses_existing_buffer(tmp_path):
    storage = LocalStorage(str(tmp_path / "storage"))

    first_reference = storage.get_global_buffer_reference(
        "metastore",
        provider="memory",
        policy="boundflush",
        max_items=8,
        max_bytes=4096,
        persist_delay_ms=1000,
    )
    second_reference = storage.get_global_buffer_reference(
        "metastore",
        provider="memory",
        policy="boundflush",
        max_items=8,
        max_bytes=4096,
        persist_delay_ms=1000,
    )

    assert first_reference is not None
    assert second_reference is not None
    assert first_reference == second_reference
    assert first_reference.prefix is None


@pytest.mark.asyncio
async def test_local_boundflush_swap_keeps_new_writes_during_old_flush(
    tmp_path, monkeypatch
):
    flush_started = asyncio.Event()
    allow_flush_to_continue = asyncio.Event()
    persisted_first_batch = asyncio.Event()
    original_prepare_flush = _LocalIntermediateStore.prepare_flush
    persisted_entries = []

    async def blocking_prepare_flush(self, max_items=None):
        flush_started.set()
        await allow_flush_to_continue.wait()
        return await original_prepare_flush(self, max_items)

    async def capture_flush(entries):
        persisted_entries.extend(entries)
        persisted_first_batch.set()

    monkeypatch.setattr(
        _LocalIntermediateStore, "prepare_flush", blocking_prepare_flush
    )
    buffer = _create_prefix_buffer(
        "buffered/unlock",
        BufferSpec(
            provider="local",
            policy="boundflush",
            local_root=str(tmp_path / "buffer-root"),
            max_items=1,
            persist_delay_ms=100,
        ),
        capture_flush,
    )
    first_put = asyncio.create_task(
        buffer.put(
            "buffered/unlock/request-1",
            BufferedEntry(data=b"done:etag-1"),
        )
    )
    await flush_started.wait()
    buffer._max_items = 2

    await buffer.put(
        "buffered/unlock/request-2",
        BufferedEntry(data=b"done:etag-2"),
    )

    allow_flush_to_continue.set()
    await first_put
    await asyncio.wait_for(persisted_first_batch.wait(), timeout=1)
    await buffer.wait_for_storage_flush()

    assert len(persisted_entries) == 2
    assert persisted_entries[0][0] == "buffered/unlock/request-1"
    assert persisted_entries[0][1].data == b"done:etag-1"
    assert persisted_entries[1][0] == "buffered/unlock/request-2"
    assert persisted_entries[1][1].data == b"done:etag-2"


@pytest.mark.asyncio
async def test_boundflush_defaults_persist_delay_to_50ms(tmp_path):
    buffer = _create_prefix_buffer(
        "buffered/unlock",
        BufferSpec(
            provider="memory",
            policy="boundflush",
        ),
        AsyncMock(),
    )

    assert buffer._persist_delay_ms == 50
    assert buffer._fallback_store._persist_delay_ms == 50
    buffer.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["memory", "local"])
async def test_boundflush_write_limit_counts_active_and_inflight(tmp_path, provider):
    first_started = asyncio.Event()
    second_started = asyncio.Event()
    allow_first = asyncio.Event()
    allow_remaining = asyncio.Event()
    persisted = []
    calls = 0

    async def persist(entries):
        nonlocal calls
        calls += 1
        if calls == 1:
            first_started.set()
            await allow_first.wait()
        else:
            second_started.set()
            await allow_remaining.wait()
        persisted.extend(entries)

    buffer = _create_prefix_buffer(
        "buffered",
        BufferSpec(
            provider=provider,
            policy="boundflush",
            max_items=2,
            local_root=str(tmp_path),
        ),
        persist,
    )
    pending = None
    try:
        for index in range(2):
            await buffer.put(f"buffered/{index}", BufferedEntry(data=b"value"))
        await asyncio.wait_for(first_started.wait(), timeout=1)
        for index in range(2, 4):
            await buffer.put(f"buffered/{index}", BufferedEntry(data=b"value"))
        pending = asyncio.create_task(
            buffer.put("buffered/4", BufferedEntry(data=b"value"))
        )
        await asyncio.sleep(0)
        assert not pending.done()
        assert buffer._buffer.item_count() == 2

        allow_first.set()
        await asyncio.wait_for(pending, timeout=1)
        await asyncio.wait_for(second_started.wait(), timeout=1)
        # The admitted write returns before its own backend persistence.
        assert [key for key, _ in persisted] == ["buffered/0", "buffered/1"]
        allow_remaining.set()
        await asyncio.wait_for(buffer.flush(), timeout=1)
        assert [key for key, _ in persisted] == [
            f"buffered/{index}" for index in range(5)
        ]
        assert buffer._write_slots.qsize() == 4
    finally:
        allow_first.set()
        allow_remaining.set()
        if pending is not None:
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
        buffer.close()


@pytest.mark.asyncio
async def test_boundflush_cancelled_admission_does_not_consume_capacity():
    started = asyncio.Event()
    allow_flush = asyncio.Event()

    async def persist(entries):
        started.set()
        await allow_flush.wait()

    buffer = _create_prefix_buffer(
        "buffered",
        BufferSpec(provider="memory", policy="boundflush", max_items=1),
        persist,
    )
    pending = None
    try:
        await buffer.put("buffered/first", BufferedEntry(data=b"one"))
        await asyncio.wait_for(started.wait(), timeout=1)
        await buffer.put("buffered/second", BufferedEntry(data=b"two"))
        pending = asyncio.create_task(
            buffer.put("buffered/cancelled", BufferedEntry(data=b"three"))
        )
        await asyncio.sleep(0)
        assert not pending.done()
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
        allow_flush.set()
        await asyncio.wait_for(buffer.flush(), timeout=1)
        assert buffer._write_slots.qsize() == 2
    finally:
        allow_flush.set()
        buffer.close()


@pytest.mark.asyncio
async def test_boundflush_cancellation_after_admission_returns_slot():
    buffer = _create_prefix_buffer(
        "buffered",
        BufferSpec(provider="memory", policy="boundflush", max_items=1),
        AsyncMock(),
    )
    try:
        async with buffer._lock:
            pending = asyncio.create_task(
                buffer.put("buffered/cancelled", BufferedEntry(data=b"value"))
            )
            await asyncio.sleep(0)
            assert buffer._write_slots.qsize() == 1
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending
        assert buffer._write_slots.qsize() == 2
        assert not buffer.has_entries()
    finally:
        buffer.close()


@pytest.mark.asyncio
async def test_boundflush_staging_failure_returns_slot(tmp_path, monkeypatch):
    buffer = _create_prefix_buffer(
        "buffered",
        BufferSpec(
            provider="local",
            policy="boundflush",
            max_items=1,
            local_root=str(tmp_path),
        ),
        AsyncMock(),
    )
    failed_write = AsyncMock(side_effect=OSError("disk unavailable"))
    monkeypatch.setattr(buffer._buffer._storage, "put_object", failed_write)
    try:
        with pytest.raises(OSError, match="disk unavailable"):
            await buffer.put("buffered/first", BufferedEntry(data=b"value"))
        failed_write.assert_awaited_once()
        assert buffer._write_slots.qsize() == 2
        assert not buffer.has_entries()
    finally:
        buffer.close()


@pytest.mark.asyncio
async def test_boundflush_close_rejects_all_waiting_writers():
    started = asyncio.Event()
    allow_flush = asyncio.Event()

    async def persist(entries):
        started.set()
        await allow_flush.wait()

    buffer = _create_prefix_buffer(
        "buffered",
        BufferSpec(provider="memory", policy="boundflush", max_items=1),
        persist,
    )
    pending = []
    try:
        await buffer.put("buffered/first", BufferedEntry(data=b"value"))
        await asyncio.wait_for(started.wait(), timeout=1)
        await buffer.put("buffered/second", BufferedEntry(data=b"value"))
        pending = [
            asyncio.create_task(
                buffer.put(f"buffered/waiting-{index}", BufferedEntry(data=b"value"))
            )
            for index in range(5)
        ]
        await asyncio.sleep(0)
        assert all(not task.done() for task in pending)
        worker = buffer._flush_task
        buffer.close()
        results = await asyncio.wait_for(
            asyncio.gather(*pending, return_exceptions=True), timeout=1
        )
        assert all(
            isinstance(result, RuntimeError)
            and str(result) == "Intermediate buffer is closed"
            for result in results
        )
        with pytest.raises(RuntimeError, match="Intermediate buffer is closed"):
            await buffer.put("buffered/new", BufferedEntry(data=b"value"))
        await asyncio.gather(worker, return_exceptions=True)
    finally:
        allow_flush.set()
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        buffer.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["memory", "local"])
async def test_boundflush_fallback_handoff_releases_write_limit(tmp_path, provider):
    first_started = asyncio.Event()
    allow_failure = asyncio.Event()
    retry_started = asyncio.Event()
    allow_retry = asyncio.Event()
    attempts = 0
    persisted = []

    async def persist(entries):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            first_started.set()
            await allow_failure.wait()
        if attempts <= 2:
            raise RuntimeError("backend unavailable")
        retry_started.set()
        await allow_retry.wait()
        persisted.extend(entries)

    buffer = _create_prefix_buffer(
        "buffered",
        BufferSpec(
            provider=provider,
            policy="boundflush",
            max_items=1,
            local_root=str(tmp_path),
        ),
        persist,
    )
    pending = None
    try:
        await buffer.put("buffered/0", BufferedEntry(data=b"value"))
        await asyncio.wait_for(first_started.wait(), timeout=1)
        await buffer.put("buffered/1", BufferedEntry(data=b"value"))
        pending = asyncio.create_task(
            buffer.put("buffered/2", BufferedEntry(data=b"value"))
        )
        await asyncio.sleep(0)
        assert not pending.done()
        allow_failure.set()
        await asyncio.wait_for(retry_started.wait(), timeout=1)
        await asyncio.wait_for(pending, timeout=1)
        await asyncio.wait_for(buffer.wait_for_storage_flush(), timeout=1)
        for index in range(3, 6):
            await asyncio.wait_for(
                buffer.put(f"buffered/{index}", BufferedEntry(data=b"value")),
                timeout=1,
            )
            await asyncio.wait_for(buffer.wait_for_storage_flush(), timeout=1)
        assert buffer._fallback_store._store.item_count() == 6
        assert buffer._write_slots.qsize() == 2
        allow_retry.set()
        await asyncio.wait_for(buffer._fallback_store.flush(), timeout=1)
        assert [key for key, _ in persisted] == [
            f"buffered/{index}" for index in range(6)
        ]
        assert buffer._write_slots.qsize() == 2
    finally:
        allow_failure.set()
        allow_retry.set()
        if pending is not None:
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
        buffer.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("policy,max_items", [("unlimited", 1), ("boundflush", None)])
async def test_unlimited_and_byte_only_buffers_have_no_item_admission_limit(
    policy, max_items
):
    allow_flush = asyncio.Event()

    async def persist(entries):
        await allow_flush.wait()

    buffer = _create_prefix_buffer(
        "buffered",
        BufferSpec(
            provider="memory",
            policy=policy,
            max_items=max_items,
            max_bytes=1,
        ),
        persist,
    )
    try:
        for index in range(6):
            await asyncio.wait_for(
                buffer.put(f"buffered/{index}", BufferedEntry(data=b"value")),
                timeout=1,
            )
        allow_flush.set()
        await asyncio.wait_for(buffer.flush(), timeout=1)
    finally:
        allow_flush.set()
        buffer.close()
