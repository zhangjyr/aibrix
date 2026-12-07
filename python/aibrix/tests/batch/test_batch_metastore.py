import asyncio
import runpy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from aibrix import envs
from aibrix.batch.storage import batch_metastore
from aibrix.storage import StorageType
from aibrix.storage.base import PutObjectOptions
from aibrix.storage.local import LocalStorage


@pytest.fixture(autouse=True)
def isolate_unlock_options(monkeypatch):
    monkeypatch.setattr(batch_metastore, "p_unlock_options", None)


@pytest.mark.parametrize("configured,expected", [(None, 50), ("1000", 1000), ("0", 0)])
def test_unlock_buffer_persist_delay_default_and_override(
    monkeypatch, configured, expected
):
    name = "AIBRIX_BATCH_UNLOCK_BUFFER_PERSIST_DELAY_MS"
    if configured is None:
        monkeypatch.delenv(name, raising=False)
    else:
        monkeypatch.setenv(name, configured)
    settings = runpy.run_path(envs.__file__)
    assert settings["BATCH_UNLOCK_BUFFER_PERSIST_DELAY_MS"] == expected


def test_initialize_batch_metastore_warns_for_unsupported_unlock_buffer_provider(
    monkeypatch, tmp_path
):
    warnings = []

    def capture_warning(message: str, **kwargs) -> None:
        warnings.append((message, kwargs))

    monkeypatch.setenv("STORAGE_LOCAL_PATH", str(tmp_path))
    monkeypatch.setattr(envs, "BATCH_UNLOCK_BUFFER_PROVIDER", "local")
    monkeypatch.setattr(batch_metastore, "p_metastore", None)
    monkeypatch.setattr(batch_metastore, "p_unlock_buffer", None)
    monkeypatch.setattr(batch_metastore.logger, "warning", capture_warning)

    batch_metastore.initialize_batch_metastore(StorageType.LOCAL, {})

    assert batch_metastore.p_metastore is not None
    assert batch_metastore.p_unlock_buffer is None
    assert batch_metastore.p_unlock_options is None
    assert warnings == [
        (
            "Batch metastore unlock buffer provider is unsupported; unlock buffering is disabled.",
            {
                "provider": "local",
                "supported_providers": ["memory", "disabled"],
            },
        )
    ]


@pytest.mark.asyncio
async def test_flush_unlock_request_buffer_waits_for_storage_flush(monkeypatch):
    fake_buffer = SimpleNamespace(
        wait_for_storage_flush=AsyncMock(),
        flush=AsyncMock(),
    )
    monkeypatch.setattr(batch_metastore, "p_metastore", SimpleNamespace())
    monkeypatch.setattr(
        batch_metastore,
        "p_unlock_buffer",
        SimpleNamespace(buffer=fake_buffer),
    )

    await batch_metastore.flush_unlock_request_buffer()

    fake_buffer.wait_for_storage_flush.assert_awaited_once_with()
    fake_buffer.flush.assert_not_awaited()


@pytest.mark.asyncio
async def test_unlock_request_buffer_defers_backend_persistence(monkeypatch, tmp_path):
    monkeypatch.setattr(envs, "BATCH_UNLOCK_BUFFER_PROVIDER", "memory")
    monkeypatch.setattr(envs, "BATCH_UNLOCK_BUFFER_MAX_ITEMS", 8)
    monkeypatch.setattr(envs, "BATCH_UNLOCK_BUFFER_MAX_BYTES", 4096)
    monkeypatch.setattr(envs, "BATCH_UNLOCK_BUFFER_PERSIST_DELAY_MS", 60000)
    metastore = LocalStorage(str(tmp_path / "metastore"))
    monkeypatch.setattr(batch_metastore, "p_metastore", metastore)
    monkeypatch.setattr(
        batch_metastore,
        "p_unlock_buffer",
        metastore.get_global_buffer_reference(
            "batch-metastore-unlock",
            provider="memory",
            policy="boundflush",
            max_items=8,
            max_bytes=4096,
            persist_delay_ms=60000,
        ),
    )
    monkeypatch.setattr(
        batch_metastore,
        "p_unlock_options",
        PutObjectOptions(
            buffer_scope="global", buffer_reference=batch_metastore.p_unlock_buffer
        ),
    )
    key = "batch:test-job:done/0"

    assert await batch_metastore.unlock_request(key, "output:etag-0")
    value, exists = await batch_metastore.get_metadata(key)

    assert exists is True
    assert value == "output:etag-0"
    assert not (metastore.base_path / "batch:test-job:done" / "0").exists()

    await batch_metastore.flush_unlock_request_buffer()

    assert await metastore.get_object(key) == b"output:etag-0"


@pytest.mark.asyncio
async def test_unlock_request_buffer_flushes_when_capacity_reached(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(envs, "BATCH_UNLOCK_BUFFER_PROVIDER", "memory")
    monkeypatch.setattr(envs, "BATCH_UNLOCK_BUFFER_MAX_ITEMS", 1)
    monkeypatch.setattr(envs, "BATCH_UNLOCK_BUFFER_MAX_BYTES", 4096)
    monkeypatch.setattr(envs, "BATCH_UNLOCK_BUFFER_PERSIST_DELAY_MS", 60000)
    metastore = LocalStorage(str(tmp_path / "metastore"))
    monkeypatch.setattr(batch_metastore, "p_metastore", metastore)
    monkeypatch.setattr(
        batch_metastore,
        "p_unlock_buffer",
        metastore.get_global_buffer_reference(
            "batch-metastore-unlock",
            provider="memory",
            policy="boundflush",
            max_items=1,
            max_bytes=4096,
            persist_delay_ms=60000,
        ),
    )
    monkeypatch.setattr(
        batch_metastore,
        "p_unlock_options",
        PutObjectOptions(
            buffer_scope="global", buffer_reference=batch_metastore.p_unlock_buffer
        ),
    )
    key = "batch:test-job:done/1"

    assert await batch_metastore.unlock_request(key, "output:etag-1")

    assert await metastore.get_object(key) == b"output:etag-1"


@pytest.mark.asyncio
async def test_unlock_request_reuses_options_through_put_object(monkeypatch):
    captured_options = []

    class FakeRedisMetastore:
        async def put_object(self, key: str, value: str, options=None) -> bool:
            assert key == "batch:test-job:done/0"
            assert value == "output:etag-0"
            captured_options.append(options)
            await asyncio.sleep(0)
            return True

    reference = SimpleNamespace(prefix=None)
    options = PutObjectOptions(buffer_scope="global", buffer_reference=reference)
    monkeypatch.setattr(batch_metastore, "p_metastore", FakeRedisMetastore())
    monkeypatch.setattr(batch_metastore, "p_unlock_buffer", reference)
    monkeypatch.setattr(batch_metastore, "p_unlock_options", options)

    results = await asyncio.gather(
        *(
            batch_metastore.unlock_request("batch:test-job:done/0", "output:etag-0")
            for _ in range(20)
        )
    )

    assert all(results)
    assert len(captured_options) == 20
    assert all(captured is options for captured in captured_options)
    assert options.buffer_reference is reference
    assert options.ttl_seconds is None
    assert options.set_if_not_exists is False


def test_initialize_batch_metastore_replaces_and_clears_unlock_options(
    monkeypatch, tmp_path
):
    storage = LocalStorage(str(tmp_path / "metastore"))
    monkeypatch.setattr(batch_metastore, "create_storage", lambda *a, **kw: storage)
    monkeypatch.setattr(batch_metastore, "p_metastore", None)
    monkeypatch.setattr(batch_metastore, "p_unlock_buffer", None)
    monkeypatch.setattr(envs, "BATCH_UNLOCK_BUFFER_PROVIDER", "memory")
    try:
        batch_metastore.initialize_batch_metastore(StorageType.LOCAL)
        first = batch_metastore.p_unlock_options
        assert first is not None
        assert first.buffer_reference is batch_metastore.p_unlock_buffer
        batch_metastore.initialize_batch_metastore(StorageType.LOCAL)
        second = batch_metastore.p_unlock_options
        assert second is not first
        assert second.buffer_reference is batch_metastore.p_unlock_buffer
        monkeypatch.setattr(envs, "BATCH_UNLOCK_BUFFER_PROVIDER", "disabled")
        batch_metastore.initialize_batch_metastore(StorageType.LOCAL)
        assert batch_metastore.p_unlock_options is None
        assert batch_metastore.p_unlock_buffer is None
    finally:
        first.buffer_reference.buffer.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "options",
    [
        None,
        PutObjectOptions(ttl_seconds=30),
        PutObjectOptions(ttl_seconds=0, set_if_not_exists=True),
    ],
)
async def test_set_metadata_passes_options_without_copying(monkeypatch, options):
    storage = SimpleNamespace(put_object=AsyncMock(return_value=True))
    monkeypatch.setattr(batch_metastore, "p_metastore", storage)
    assert await batch_metastore.set_metadata("key", "value", options=options)
    effective = storage.put_object.await_args.kwargs["options"]
    assert effective is options


@pytest.mark.asyncio
@pytest.mark.parametrize("result", [True, False])
async def test_lock_request_reuses_default_options(monkeypatch, result):
    storage = SimpleNamespace(put_object=AsyncMock(return_value=result))
    monkeypatch.setattr(batch_metastore, "p_metastore", storage)
    assert await batch_metastore.lock_request("first") is result
    assert (
        await batch_metastore.lock_request("second", expiration_seconds=3600) is result
    )
    first, second = storage.put_object.await_args_list
    options = first.kwargs["options"]
    assert second.kwargs["options"] is options
    assert options is batch_metastore._REQUEST_LOCK_OPTIONS
    assert options.ttl_seconds == 3600
    assert options.set_if_not_exists is True
    assert options.buffer_reference is None
    assert first.args == ("first", batch_metastore.STATUS_REQUEST_LOCKING)
    assert second.args == ("second", batch_metastore.STATUS_REQUEST_LOCKING)


@pytest.mark.asyncio
@pytest.mark.parametrize("expiration", [0, 60, 7200])
async def test_lock_request_preserves_custom_expiration(monkeypatch, expiration):
    storage = SimpleNamespace(put_object=AsyncMock(return_value=True))
    monkeypatch.setattr(batch_metastore, "p_metastore", storage)
    assert await batch_metastore.lock_request("key", expiration_seconds=expiration)
    options = storage.put_object.await_args.kwargs["options"]
    assert options.ttl_seconds == expiration
    assert options.set_if_not_exists is True
    assert options is not batch_metastore._REQUEST_LOCK_OPTIONS
    assert batch_metastore._REQUEST_LOCK_OPTIONS.ttl_seconds == 3600


@pytest.mark.asyncio
@pytest.mark.parametrize("buffered", [False, True])
async def test_unlock_request_requires_initialized_metastore(monkeypatch, buffered):
    monkeypatch.setattr(batch_metastore, "p_metastore", None)
    monkeypatch.setattr(
        batch_metastore, "p_unlock_buffer", SimpleNamespace() if buffered else None
    )
    with pytest.raises(RuntimeError, match="Batch metastore not initialized"):
        await batch_metastore.unlock_request("batch:test:done/0", "output:etag")
