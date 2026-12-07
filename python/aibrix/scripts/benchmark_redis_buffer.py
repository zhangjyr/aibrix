# Copyright 2026 The Aibrix Team.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#       http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Compare buffered and unbuffered unlock_request() against local Redis.

Run from python/aibrix with an asyncio-capable redis-py (redis >= 4.2):

    poetry run python scripts/benchmark_redis_buffer.py
    poetry run python scripts/benchmark_redis_buffer.py --redis-url redis://127.0.0.1:6379/15
    poetry run python scripts/benchmark_redis_buffer.py --requests-per-job 2000 \\
        --job-concurrency 10 --max-seconds 60 --output /tmp/redis-buffer-results.json

For a disposable server:

    docker run --rm -p 127.0.0.1:6379:6379 redis:7-alpine \\
        redis-server --save "" --appendonly no

Only unlock calls are timed. All keys are fresh and unique; nothing is pre-seeded.
Jobs default to ceil(concurrency / job_concurrency), each with 2,000 requests.
Submission stops on stable persisted throughput, after 60 seconds, or when the
per-job budgets are exhausted. Accepted requests always finish and drain afterward.
Stability means five positive one-second throughput windows with coefficient of
variation <= 5%. At high concurrency each job uses ten workers, not 2,000 tasks.
Each case uses a UUID namespace and removes only its own keys, including storage
indexes; no FLUSHDB/FLUSHALL is used.

Submission throughput measures API acceptance, not persistence. Durable
throughput includes the storage flush boundary, any fallback drain, and checks
that the buffer is empty. Value and index verification runs outside the timer.
Round trips count client commands/pipeline executions, not individual TCP packets.
Latency percentiles cover the last 100,000 accepted requests (bounded memory).
API latency includes outstanding-write credit waiting after global admission.
Unlock-service latency excludes benchmark-side credit waiting, but includes the
implementation's own admission waiting inside unlock_request(). Queued latency
also includes the global concurrency gate. Older result files measured only
unlock-service time under api_* and are not directly comparable on API latency.

Verify production admission without an additional benchmark-side limiter:
    --modes buffered --concurrency 4096 --buffer-items 128 \\
        --persist-delay-ms 50 --finish-workload --timeout 900

Opt-in callback and producer experiments:
    --concurrency 4096 --finish-workload --timeout 900
    --buffer-items 4096 --persist-delay-ms 50 --flush-concurrency 8 --max-pending 4096

--max-pending applies backpressure until backend persistence releases credits.
It is a separate benchmark-side limit, disabled by default. The implementation
already bounds reserved, active, and in-flight writes to 2 * buffer_items,
excluding unlimited fallback. CountedWriteSlots observes that internal queue
with the same asyncio.Queue behavior; it does not add another admission gate.
Backlog fields are issued minus persisted, including calls waiting for internal
admission. implementation_admission reports the actual storage-side slot usage.
--admission-control production-uncounted keeps the production queue without
per-slot counters, to measure instrumentation overhead.
--admission-control external-only disables only the benchmark instance's internal
queue and requires --max-pending; this approximates the earlier external limiter.
It is not a supported production configuration or a change to storage policy.
Additional benchmark-only diagnostics:
--entry-representation tuple replaces the storage entry factory with a compact
immutable tuple record (still one entry object per write, without a __dict__).
--release-mode raw-loop compares slot replenishment with a direct queue loop.
--measure-release measures replenishment only, excluding buffer-lock waiting.
--loop-delay-probe-ms 10 measures asyncio sleep overshoot during submission.
--unlock-path legacy rebuilds reference options on each call through set_metadata.
It uses the loaded storage implementation, not a frozen historical admission path.
--finish-workload disables time/stability exits to compare identical request totals.
The delay is a flush-start trigger, not a guarantee of persistence within 50 ms.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import math
import statistics
import sys
import time
from collections import deque
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, NamedTuple
from urllib.parse import urlparse
from uuid import uuid4

from aibrix.batch.storage import batch_metastore
from aibrix.storage import base as storage_base
from aibrix.storage import intermediate_buffer as storage_buffer
from aibrix.storage.base import PutObjectOptionsBuilder
from aibrix.storage.intermediate_buffer import BufferedEntry, _PrefixBoundFlushBuffer
from aibrix.storage.redis import RedisStorage


@dataclass
class BackendStats:
    """Count timed client submissions without Redis MONITOR/server-global stats."""

    enabled: bool = False
    commands: int = 0
    round_trips: int = 0
    pipelines: int = 0
    flush_sizes: list[int] = field(default_factory=list)
    flush_errors: int = 0
    persisted_entries: int = 0
    overwrite_repairs: int = 0
    issued_entries: int = 0
    peak_backlog: int = 0
    active_flushes: int = 0
    peak_flush_concurrency: int = 0
    max_flush_ms: float = 0.0
    release_calls: int = 0
    release_items: int = 0
    release_total_ms: float = 0.0


class CompactBufferedEntry(NamedTuple):
    """Benchmark-only immutable record without the dataclass instance dictionary."""

    data: bytes
    content_type: str | None = None
    metadata: dict[str, str] | None = None

    def size_bytes(self) -> int:
        metadata_size = (
            sum(len(k) + len(v) for k, v in self.metadata.items())
            if self.metadata is not None
            else 0
        )
        return (
            len(self.data)
            + metadata_size
            + (len(self.content_type) if self.content_type is not None else 0)
        )


@dataclass
class AdmissionStats:
    """Observe production slot reservations separately from waiting API calls."""

    limit: int
    acquired: int = 0
    released: int = 0
    peak_outstanding: int = 0


class CountedWriteSlots(asyncio.Queue[None]):
    """Keep standard queue admission semantics while counting actual slot use."""

    def __init__(self, limit: int, backend: BackendStats):
        super().__init__(maxsize=limit)
        self.backend = backend
        self.stats = AdmissionStats(limit=limit)
        for _ in range(limit):
            self.put_nowait(None)

    def get_nowait(self) -> None:
        slot = super().get_nowait()
        if self.backend.enabled:
            self.stats.acquired += 1
            self.stats.peak_outstanding = max(
                self.stats.peak_outstanding, self.maxsize - self.qsize()
            )
        return slot

    def put_nowait(self, item: None) -> None:
        super().put_nowait(item)
        if self.backend.enabled:
            self.stats.released += 1


class CountedPipeline:
    def __init__(self, pipeline: Any, stats: BackendStats):
        self.pipeline = pipeline
        self.stats = stats

    def __getattr__(self, name: str) -> Any:
        command = getattr(self.pipeline, name)

        def enqueue(*args: Any, **kwargs: Any) -> Any:
            if self.stats.enabled:
                self.stats.commands += 1
            return command(*args, **kwargs)

        return enqueue

    async def execute(self, *args: Any, **kwargs: Any) -> Any:
        if self.stats.enabled:
            self.stats.round_trips += 1
            self.stats.pipelines += 1
        return await self.pipeline.execute(*args, **kwargs)


class CountedClient:
    def __init__(self, client: Any, stats: BackendStats):
        self.client = client
        self.stats = stats

    def pipeline(self, *args: Any, **kwargs: Any) -> CountedPipeline:
        return CountedPipeline(self.client.pipeline(*args, **kwargs), self.stats)

    def __getattr__(self, name: str) -> Any:
        command = getattr(self.client, name)
        if not callable(command):
            return command

        def submit(*args: Any, **kwargs: Any) -> Any:
            if self.stats.enabled:
                self.stats.commands += 1
                self.stats.round_trips += 1
                if name == "zscore":
                    self.stats.overwrite_repairs += 1
            return command(*args, **kwargs)

        return submit


class BenchmarkStorage(RedisStorage):
    """Use the real storage path with an explicit local client and key namespace."""

    def __init__(
        self,
        client: Any,
        namespace: str,
        stats: BackendStats,
        flush_concurrency: int = 1,
        pending_slots: asyncio.Queue[None] | None = None,
        measure_release: bool = False,
    ):
        super().__init__()
        # Inject the explicit client so PSM/password/prefix envs cannot redirect
        # benchmark traffic to a different Redis instance.
        self._redis_clients[id(asyncio.get_running_loop())] = client
        self._global_prefix = namespace
        self.stats = stats
        self.flush_concurrency = flush_concurrency
        self.pending_slots = pending_slots
        self.measure_release = measure_release

    async def _get_redis(self) -> Any:
        return CountedClient(await super()._get_redis(), self.stats)

    async def _persist_buffered_entries(
        self, entries: list[tuple[str, BufferedEntry | None]]
    ) -> None:
        # Experiment at the callback boundary, not a production policy change.
        # A barrier between callbacks preserves detached-generation ordering.
        # Duplicate keys or complex operations stay serial within each callback.
        simple_unique = len({key for key, _ in entries}) == len(entries) and all(
            entry is not None and entry.content_type is None and entry.metadata is None
            for _, entry in entries
        )
        if self.flush_concurrency == 1 or not simple_unique:
            await self._persist_chunk(entries)
            return
        chunks = [
            entries[lane :: self.flush_concurrency]
            for lane in range(min(self.flush_concurrency, len(entries)))
        ]
        # Wait for all siblings, even on failure; never leave a pipeline running
        # after returning an error to the buffer's retry/fallback lifecycle.
        results = await asyncio.gather(
            *(self._persist_chunk(chunk) for chunk in chunks),
            return_exceptions=True,
        )
        for result in results:
            if isinstance(result, BaseException):
                raise result

    async def _persist_chunk(
        self, entries: list[tuple[str, BufferedEntry | None]]
    ) -> None:
        started = time.perf_counter()
        if self.stats.enabled:
            self.stats.flush_sizes.append(len(entries))
            self.stats.active_flushes += 1
            self.stats.peak_flush_concurrency = max(
                self.stats.peak_flush_concurrency, self.stats.active_flushes
            )
        try:
            await super()._persist_buffered_entries(entries)
            if self.stats.enabled:
                self.stats.persisted_entries += len(entries)
                if self.pending_slots is not None:
                    release_started = (
                        time.perf_counter() if self.measure_release else 0.0
                    )
                    for _ in entries:
                        self.pending_slots.put_nowait(None)
                    if self.measure_release:
                        self.stats.release_calls += 1
                        self.stats.release_items += len(entries)
                        self.stats.release_total_ms += (
                            time.perf_counter() - release_started
                        ) * 1000
        except Exception:
            if self.stats.enabled:
                self.stats.flush_errors += 1
            raise
        finally:
            if self.stats.enabled:
                self.stats.active_flushes -= 1
                self.stats.max_flush_ms = max(
                    self.stats.max_flush_ms, (time.perf_counter() - started) * 1000
                )


def percentile(values: list[float], fraction: float) -> float:
    """Return a nearest-rank latency percentile in milliseconds."""
    ordered = sorted(values)
    return ordered[max(0, math.ceil(len(ordered) * fraction) - 1)] * 1000


async def cleanup(client: Any, namespace: str) -> None:
    """Delete only the benchmark namespace, never clear a database."""
    keys = []
    async for key in client.scan_iter(match=f"{namespace}:*", count=1000):
        keys.append(key)
        if len(keys) >= 1000:
            await client.delete(*keys)
            keys.clear()
    if keys:
        await client.delete(*keys)


async def legacy_unlock_request(key: str, status: str) -> bool:
    """Rebuild options per call through the loaded metadata/storage write path."""
    reference = batch_metastore.p_unlock_buffer
    options = (
        PutObjectOptionsBuilder().buffer_instance(reference).build()
        if reference is not None
        else None
    )
    return await batch_metastore.set_metadata(key, status, options=options)


async def run_case(
    args: argparse.Namespace,
    redis_module: Any,
    mode: str,
    concurrency: int,
    repeat: int,
) -> dict[str, Any]:
    jobs = args.jobs or math.ceil(concurrency / args.job_concurrency)
    lanes = min(args.job_concurrency, args.requests_per_job)
    namespace = f"aibrix-buffer-bench:{uuid4().hex}"
    stats = BackendStats()
    client = redis_module.Redis.from_url(
        args.redis_url,
        max_connections=concurrency + 4,
        socket_connect_timeout=5,
        socket_timeout=args.timeout,
        decode_responses=False,
    )
    # Queue wakeups pop waiters in O(1). A burst of Semaphore.release() calls
    # scans already-awakened waiters repeatedly before they can resume, adding
    # quadratic measurement overhead to large flush completions.
    pending_slots: asyncio.Queue[None] | None = None
    if args.max_pending is not None:
        pending_slots = asyncio.Queue(maxsize=args.max_pending)
        for _ in range(args.max_pending):
            pending_slots.put_nowait(None)
    storage = BenchmarkStorage(
        client,
        namespace,
        stats,
        args.flush_concurrency,
        pending_slots,
        args.measure_release,
    )
    bound_buffer: _PrefixBoundFlushBuffer | None = None
    implementation_slots: CountedWriteSlots | None = None
    old_storage, old_buffer, old_options = (
        batch_metastore.p_metastore,
        batch_metastore.p_unlock_buffer,
        getattr(batch_metastore, "p_unlock_options", None),
    )
    old_entry_factory = storage_base.BufferedEntry
    old_buffer_entry_factory = storage_buffer.BufferedEntry
    implementation_hashes = {}
    for name, module in (
        ("intermediate_buffer", storage_buffer),
        ("storage_base", storage_base),
        ("batch_metastore", batch_metastore),
    ):
        source_file = module.__file__
        if source_file is None:
            raise RuntimeError(f"Cannot identify benchmark implementation: {name}")
        implementation_hashes[name] = hashlib.sha256(
            Path(source_file).read_bytes()
        ).hexdigest()
    unlock = (
        legacy_unlock_request
        if args.unlock_path == "legacy"
        else batch_metastore.unlock_request
    )
    entry_factory = (
        CompactBufferedEntry
        if args.entry_representation == "tuple"
        else old_entry_factory
    )
    # Warm the factory and shared-key dictionary sizing outside timed work.
    prototype: Any = None
    operation_prototype: Any = None
    batch_prototype: Any = None
    for _ in range(100):
        prototype = entry_factory(data=b"prototype")
        operation_prototype = storage_buffer._PreparedFlushEntry(
            0, "prototype", prototype
        )
        batch_prototype = storage_buffer._PreparedStoreFlush([operation_prototype])
    entry_record_bytes = sys.getsizeof(prototype)
    entry_dict = getattr(prototype, "__dict__", None)
    entry_dict_bytes = sys.getsizeof(entry_dict) if entry_dict is not None else 0
    operation_dict = getattr(operation_prototype, "__dict__", None)
    batch_dict = getattr(batch_prototype, "__dict__", None)
    record_probe = storage_buffer._QueuedMemoryIntermediateStore()
    await record_probe.stage("prototype", prototype)
    staged_operation = record_probe._queue[0]
    prepared_probe = await record_probe.flush()
    if prepared_probe is None:
        raise RuntimeError("Expected the untimed record-reuse probe to flush")
    memory_records_reused = prepared_probe.entries[0] is staged_operation
    record_probe.close()
    batch_metastore.p_metastore = storage
    batch_metastore.p_unlock_buffer = None
    batch_metastore.p_unlock_options = None
    padding = "x" * args.payload_bytes
    global_gate = asyncio.Semaphore(concurrency)
    completed = [[0] * lanes for _ in range(jobs)]
    active = 0
    peak_active = 0
    accepted = 0
    api_latencies: deque[float] = deque(maxlen=args.latency_samples)
    service_latencies: deque[float] = deque(maxlen=args.latency_samples)
    queued_latencies: deque[float] = deque(maxlen=args.latency_samples)
    tasks: list[asyncio.Task[None]] = []
    stop = asyncio.Event()
    stop_reason = "workload_exhausted"
    windows: list[dict[str, float | int]] = []
    watcher: asyncio.Task[None] | None = None
    loop_probe: asyncio.Task[None] | None = None
    loop_delays: deque[float] = deque(maxlen=args.latency_samples)
    deadline = 0.0

    def key_and_value(job: int, request: int) -> tuple[str, str]:
        return (
            f"batch:bench-job-{job}:done/{request}",
            f"output:etag-{job}-{request}:{padding}",
        )

    async def serve_job_lane(job: int, lane: int) -> None:
        nonlocal active, peak_active, accepted, stop_reason
        for request in range(lane, args.requests_per_job, lanes):
            if stop.is_set():
                return
            queued_at = time.perf_counter()
            async with global_gate:
                api_started = time.perf_counter()
                if pending_slots is not None:
                    await pending_slots.get()
                    pending_slots.task_done()
                if stop.is_set():
                    if pending_slots is not None:
                        pending_slots.put_nowait(None)
                    return
                if not args.finish_workload and time.perf_counter() >= deadline:
                    stop_reason = "time_limit"
                    stop.set()
                    if pending_slots is not None:
                        pending_slots.put_nowait(None)
                    return
                active += 1
                peak_active = max(peak_active, active)
                stats.issued_entries += 1
                stats.peak_backlog = max(
                    stats.peak_backlog,
                    stats.issued_entries - stats.persisted_entries,
                )
                key, value = key_and_value(job, request)
                service_started = time.perf_counter()
                try:
                    if not await unlock(key, value):
                        raise RuntimeError(f"unlock_request rejected {key}")
                    ended = time.perf_counter()
                    api_latencies.append(ended - api_started)
                    service_latencies.append(ended - service_started)
                    queued_latencies.append(ended - queued_at)
                    completed[job][lane] += 1
                    accepted += 1
                    if mode == "unbuffered":
                        stats.persisted_entries += 1
                        if pending_slots is not None:
                            pending_slots.put_nowait(None)
                finally:
                    active -= 1
            # Buffered put can finish without yielding. Cooperatively schedule
            # other jobs and the persistence worker instead of starving them.
            await asyncio.sleep(0)

    async def observe_throughput() -> None:
        nonlocal stop_reason
        previous_time = time.perf_counter()
        previous_count = stats.persisted_entries
        rates: deque[float] = deque(maxlen=args.stable_windows)
        while not stop.is_set():
            await asyncio.sleep(
                1.0
                if args.finish_workload
                else min(1.0, max(0.0, deadline - time.perf_counter()))
            )
            now = time.perf_counter()
            count = stats.persisted_entries
            rate = (count - previous_count) / max(now - previous_time, 1e-9)
            windows.append(
                {
                    "seconds": now - started,
                    "persisted": count,
                    "rps": rate,
                    "backlog": stats.issued_entries - count,
                    "implementation_outstanding": (
                        implementation_slots.maxsize - implementation_slots.qsize()
                        if implementation_slots is not None
                        else 0
                    ),
                }
            )
            rates.append(rate)
            previous_time, previous_count = now, count
            if args.finish_workload:
                continue
            if now >= deadline:
                stop_reason = "time_limit"
                stop.set()
            elif (
                len(rates) == args.stable_windows
                and min(rates) > 0
                and statistics.pstdev(rates) / statistics.mean(rates)
                <= args.stable_tolerance
            ):
                stop_reason = "stable"
                stop.set()

    async def observe_loop_delay() -> None:
        interval = args.loop_delay_probe_ms / 1000
        while True:
            wake_at = time.perf_counter() + interval
            await asyncio.sleep(interval)
            loop_delays.append(max(0.0, time.perf_counter() - wake_at))

    try:
        await client.ping()
        # Warm connections identically for both modes, outside measured time.
        warm_concurrency = min(concurrency, jobs * lanes)
        await asyncio.gather(*(client.ping() for _ in range(warm_concurrency)))
        if mode == "buffered":
            reference = storage.get_global_buffer_reference(
                "batch-metastore-unlock",
                provider="memory",
                policy="boundflush",
                max_items=args.buffer_items,
                max_bytes=args.buffer_bytes,
                persist_delay_ms=args.persist_delay_ms,
            )
            if reference is None:
                raise RuntimeError("Failed to create the unlock buffer")
            if not isinstance(reference.buffer, _PrefixBoundFlushBuffer):
                raise RuntimeError("Expected a boundflush unlock buffer")
            bound_buffer = reference.buffer
            slots = bound_buffer._write_slots
            if slots is None or slots.maxsize != 2 * args.buffer_items:
                raise RuntimeError(
                    "Expected implementation write limit of 2 * buffer_items"
                )
            if slots.qsize() != slots.maxsize:
                raise RuntimeError("Expected unused implementation admission slots")
            if args.admission_control == "external-only":
                # Benchmark-only baseline: the external queue owns admission.
                # Never disable production admission outside this experiment.
                bound_buffer._write_slots = None
            elif args.admission_control == "production":
                # Install the observational Queue subclass before any timed writes.
                # The production put/release paths still own all admission decisions.
                implementation_slots = CountedWriteSlots(slots.maxsize, stats)
                bound_buffer._write_slots = implementation_slots
            if bound_buffer._write_slots is not None and (
                args.measure_release or args.release_mode == "raw-loop"
            ):
                release_buffer = bound_buffer
                release_queue = bound_buffer._write_slots
                original_release = bound_buffer._release_write_slots

                def measured_release(item_count: int) -> None:
                    release_started = (
                        time.perf_counter()
                        if args.measure_release and stats.enabled
                        else 0.0
                    )
                    if (
                        args.release_mode == "raw-loop"
                        and not release_buffer._closed
                        and release_queue is not None
                    ):
                        for _ in range(item_count):
                            release_queue.put_nowait(None)
                    else:
                        # Keep the real closed-buffer wakeup behavior intact.
                        original_release(item_count)
                    if release_started:
                        stats.release_calls += 1
                        stats.release_items += item_count
                        stats.release_total_ms += (
                            time.perf_counter() - release_started
                        ) * 1000

                setattr(bound_buffer, "_release_write_slots", measured_release)
            batch_metastore.p_unlock_buffer = reference
            batch_metastore.p_unlock_options = (
                PutObjectOptionsBuilder().buffer_instance(reference).build()
            )

        setattr(storage_base, "BufferedEntry", entry_factory)
        setattr(storage_buffer, "BufferedEntry", entry_factory)
        stats.enabled = True
        cpu_start = time.process_time()
        started = time.perf_counter()
        deadline = started + args.max_seconds
        tasks = [
            asyncio.create_task(serve_job_lane(job, lane))
            for lane in range(lanes)
            for job in range(jobs)
        ]
        watcher = asyncio.create_task(observe_throughput())
        if args.loop_delay_probe_ms:
            loop_probe = asyncio.create_task(observe_loop_delay())
        await asyncio.gather(*tasks)
        watcher.cancel()
        await asyncio.gather(watcher, return_exceptions=True)
        if loop_probe is not None:
            loop_probe.cancel()
            await asyncio.gather(loop_probe, return_exceptions=True)
        submitted = time.perf_counter()
        backlog_at_submission_end = stats.issued_entries - stats.persisted_entries
        await batch_metastore.flush_unlock_request_buffer()
        if bound_buffer is not None:
            # Boundflush may complete by handing off to fallback. That is not
            # backend persistence, so include fallback completion in this timer.
            fallback = bound_buffer._fallback_store
            if fallback.has_entries():
                await fallback.flush()
            if bound_buffer.has_entries():
                raise RuntimeError("Flush completed with pending buffered operations")
        persisted = time.perf_counter()
        cpu_seconds = time.process_time() - cpu_start
        stats.enabled = False
        if not accepted or not (
            stats.issued_entries == accepted == stats.persisted_entries
        ):
            raise RuntimeError("Accepted and persisted request counts do not match")
        if args.max_pending is not None and stats.peak_backlog > args.max_pending:
            raise RuntimeError("Outstanding-write limit was exceeded")
        if implementation_slots is not None:
            admission = implementation_slots.stats
            if not (
                admission.acquired == admission.released == accepted
                and admission.peak_outstanding <= admission.limit
                and implementation_slots.qsize() == admission.limit
            ):
                raise RuntimeError("Implementation admission slot verification failed")
        if bound_buffer is not None and bound_buffer._write_slots is not None:
            slots = bound_buffer._write_slots
            if slots.qsize() != slots.maxsize:
                raise RuntimeError("Implementation admission capacity was not restored")
        if stats.overwrite_repairs:
            raise RuntimeError(
                "Unexpected existing-key overwrite in fresh-key benchmark"
            )

        # Per-lane sequential IDs reconstruct every accepted key without keeping
        # millions of key/value strings or request tasks resident in memory.
        batch: list[tuple[str, bytes]] = []

        async def verify_batch() -> None:
            values = await client.mget([key for key, _ in batch])
            if values != [value for _, value in batch]:
                raise RuntimeError("Backend value verification failed")
            batch.clear()

        for job, counts in enumerate(completed):
            for lane, count in enumerate(counts):
                for ordinal in range(count):
                    key, value = key_and_value(job, lane + ordinal * lanes)
                    batch.append((storage._prefixed_key(key), value.encode()))
                    if len(batch) >= 1000:
                        await verify_batch()
        if batch:
            await verify_batch()
        if await client.zcard(storage._prefixed_key("timestamps:all")) != accepted:
            raise RuntimeError("Global timestamp index count does not match requests")
        for job, counts in enumerate(completed):
            parent = f"batch:bench-job-{job}:done"
            count = sum(counts)
            if await client.scard(storage._prefixed_key(f"{parent}:index")) != count:
                raise RuntimeError(f"Membership index count is wrong for job {job}")
            if (
                await client.zcard(storage._prefixed_key(f"timestamps:{parent}"))
                != count
            ):
                raise RuntimeError(f"Timestamp index count is wrong for job {job}")

        return {
            "mode": mode,
            "admission_control": args.admission_control,
            "unlock_path": args.unlock_path,
            "implementation_hashes": implementation_hashes,
            "entry_representation": args.entry_representation,
            "entry_record_bytes": entry_record_bytes,
            "entry_dict_bytes": entry_dict_bytes,
            "operation_record_bytes": sys.getsizeof(operation_prototype),
            "operation_dict_bytes": (
                sys.getsizeof(operation_dict) if operation_dict is not None else 0
            ),
            "batch_record_bytes": sys.getsizeof(batch_prototype),
            "batch_dict_bytes": (
                sys.getsizeof(batch_dict) if batch_dict is not None else 0
            ),
            "memory_records_reused_on_flush": memory_records_reused,
            "release_mode": args.release_mode,
            "release_measurement_enabled": args.measure_release,
            "loop_delay": (
                {
                    "probe_interval_ms": args.loop_delay_probe_ms,
                    "samples": len(loop_delays),
                    "p50_ms": percentile(list(loop_delays), 0.50)
                    if loop_delays
                    else None,
                    "p95_ms": percentile(list(loop_delays), 0.95)
                    if loop_delays
                    else None,
                    "p99_ms": percentile(list(loop_delays), 0.99)
                    if loop_delays
                    else None,
                    "max_ms": max(loop_delays) * 1000 if loop_delays else 0.0,
                }
                if args.loop_delay_probe_ms
                else None
            ),
            "concurrency": concurrency,
            "repeat": repeat,
            "requests_per_job": args.requests_per_job,
            "request_budget": jobs * args.requests_per_job,
            "requests": accepted,
            "jobs": jobs,
            "job_concurrency": args.job_concurrency,
            "worker_tasks": jobs * lanes,
            "stop_reason": stop_reason,
            "throughput_windows": windows,
            "completed_per_job": [sum(counts) for counts in completed],
            "key_setup": "fresh_unique",
            "queue_drain_strategy": "copy_prefix_truncate_in_place",
            "api_latency_definition": (
                "benchmark_credit_wait_plus_unlock_including_internal_admission"
                "_after_global_admission"
            ),
            "unlock_service_latency_definition": (
                "unlock_request_including_internal_admission_wait"
            ),
            "backlog_definition": "issued_minus_persisted_includes_internal_admission_waiters",
            "implementation_admission": (
                {
                    **asdict(implementation_slots.stats),
                    "outstanding_after_drain": (
                        implementation_slots.maxsize - implementation_slots.qsize()
                    ),
                    "provider": "counted_production_queue",
                    "instrumented": True,
                    "fallback_included": False,
                }
                if implementation_slots is not None
                else (
                    {
                        "limit": bound_buffer._write_slots.maxsize,
                        "outstanding_after_drain": (
                            bound_buffer._write_slots.maxsize
                            - bound_buffer._write_slots.qsize()
                        ),
                        "peak_outstanding": None,
                        "provider": "production_queue",
                        "instrumented": False,
                        "fallback_included": False,
                    }
                    if bound_buffer is not None
                    and bound_buffer._write_slots is not None
                    else None
                )
            ),
            "flush_concurrency": args.flush_concurrency,
            "max_pending": args.max_pending,
            "pending_credit_provider": "queue" if pending_slots is not None else None,
            "backlog_at_submission_end": backlog_at_submission_end,
            "backlog_after_drain": stats.issued_entries - stats.persisted_entries,
            "peak_active_submissions": peak_active,
            "submission_seconds": submitted - started,
            "durable_seconds": persisted - started,
            "flush_tail_ms": (persisted - submitted) * 1000,
            "submission_rps": accepted / (submitted - started),
            "durable_rps": accepted / (persisted - started),
            "latency_sample_count": len(api_latencies),
            "api_p50_ms": percentile(list(api_latencies), 0.50),
            "api_p95_ms": percentile(list(api_latencies), 0.95),
            "api_p99_ms": percentile(list(api_latencies), 0.99),
            "unlock_service_p50_ms": percentile(list(service_latencies), 0.50),
            "unlock_service_p95_ms": percentile(list(service_latencies), 0.95),
            "unlock_service_p99_ms": percentile(list(service_latencies), 0.99),
            "queued_p95_ms": percentile(list(queued_latencies), 0.95),
            "cpu_seconds": cpu_seconds,
            "backend": asdict(stats),
            "verified": True,
        }
    finally:
        stats.enabled = False
        if watcher is not None:
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)
        if loop_probe is not None:
            loop_probe.cancel()
            await asyncio.gather(loop_probe, return_exceptions=True)
        setattr(storage_base, "BufferedEntry", old_entry_factory)
        setattr(storage_buffer, "BufferedEntry", old_buffer_entry_factory)
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if bound_buffer is not None:
            workers = [
                bound_buffer._flush_task,
                bound_buffer._fallback_store._flush_task,
            ]
            bound_buffer.close()
            await asyncio.gather(
                *(worker for worker in workers if worker is not None),
                return_exceptions=True,
            )
        (
            batch_metastore.p_metastore,
            batch_metastore.p_unlock_buffer,
            batch_metastore.p_unlock_options,
        ) = (
            old_storage,
            old_buffer,
            old_options,
        )
        try:
            await cleanup(client, namespace)
        finally:
            await storage.close()


async def run(args: argparse.Namespace, redis_module: Any) -> None:
    import redis

    probe = redis_module.Redis.from_url(args.redis_url, socket_connect_timeout=5)
    try:
        server = await probe.info("server")
    finally:
        await probe.aclose()
    url = urlparse(args.redis_url)
    environment = {
        "python": sys.version.split()[0],
        "redis_client": redis.__version__,
        "redis_server": server["redis_version"],
        "host": url.hostname,
        "port": url.port or 6379,
        "db": url.path.lstrip("/") or "0",
    }
    results = []
    print(
        f"unlock_request only: {args.requests_per_job} fresh unique requests/job, "
        f"jobs={'auto' if args.jobs is None else args.jobs}, "
        f"{args.job_concurrency} concurrent requests/job; "
        f"buffer={args.buffer_items} items/{args.buffer_bytes} bytes/"
        f"{args.persist_delay_ms}ms; flush concurrency={args.flush_concurrency}; "
        f"max pending={args.max_pending}"
    )
    if args.finish_workload:
        print("Stop: full per-job budgets persisted (time/stability exits disabled).")
    else:
        print(
            f"Stop: stable ({args.stable_windows} windows, "
            f"CV <= {args.stable_tolerance:.0%}), {args.max_seconds:g}s, or budget exhaustion."
        )
    print(
        " conc mode        jobs requests stop               durable/s  api-p95-ms  flush-ms"
    )
    for concurrency in args.concurrency:
        for repeat in range(1, args.repeats + 1):
            # Alternate order across repeats to reduce systematic warmup bias.
            modes = (
                ("unbuffered", "buffered") if repeat % 2 else ("buffered", "unbuffered")
            )
            for mode in modes:
                if mode not in args.modes:
                    continue
                result = await asyncio.wait_for(
                    run_case(args, redis_module, mode, concurrency, repeat),
                    timeout=args.timeout,
                )
                results.append(result)
                print(
                    f"{concurrency:5d} {mode:11s} "
                    f"{result['jobs']:4d} {result['requests']:8d} "
                    f"{result['stop_reason']:18s} {result['durable_rps']:10.0f} "
                    f"{result['api_p95_ms']:11.3f} {result['flush_tail_ms']:9.3f}",
                    flush=True,
                )
                if args.output:
                    settings = {
                        key: value
                        for key, value in vars(args).items()
                        if key not in {"redis_url", "output"}
                    }
                    args.output.write_text(
                        json.dumps(
                            {
                                "environment": environment,
                                "settings": settings,
                                "results": results,
                            },
                            indent=2,
                        )
                        + "\n"
                    )
    if set(args.modes) != {"buffered", "unbuffered"}:
        return
    print("\nMedian durable throughput improvement (buffered / unbuffered):")
    for concurrency in args.concurrency:
        throughputs = {
            mode: statistics.median(
                result["durable_rps"]
                for result in results
                if result["concurrency"] == concurrency and result["mode"] == mode
            )
            for mode in ("unbuffered", "buffered")
        }
        print(
            f"  {concurrency:4d}: {throughputs['buffered'] / throughputs['unbuffered']:.2f}x"
        )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--redis-url", default="redis://127.0.0.1:6379/15")
    parser.add_argument(
        "--requests-per-job",
        "--requests",
        dest="requests_per_job",
        type=int,
        default=2000,
        help="Unlock request budget per job (not total per pass)",
    )
    parser.add_argument(
        "--jobs", type=int, help="Default: ceil(global concurrency / job concurrency)"
    )
    parser.add_argument("--job-concurrency", type=int, default=10)
    parser.add_argument(
        "--concurrency",
        nargs="+",
        type=int,
        default=[32, 64, 128, 256, 512, 1024, 2048, 4096, 8092],
    )
    parser.add_argument("--repeats", type=int, default=1)
    parser.add_argument(
        "--modes",
        nargs="+",
        choices=("unbuffered", "buffered"),
        default=["unbuffered", "buffered"],
    )
    parser.add_argument(
        "--finish-workload",
        action="store_true",
        help="Complete every job's budget; disable time/stability submission stops",
    )
    parser.add_argument(
        "--flush-concurrency",
        type=int,
        default=1,
        help="Experimental parallel pipelines per callback for simple unique keys",
    )
    parser.add_argument(
        "--max-pending",
        type=int,
        help="Additional benchmark-side credit limit; default: no external limiter",
    )
    parser.add_argument(
        "--admission-control",
        choices=("production", "production-uncounted", "external-only"),
        default="production",
        help="Benchmark-only admission/instrumentation comparison; default: production",
    )
    parser.add_argument(
        "--entry-representation",
        choices=("dataclass", "tuple"),
        default="dataclass",
        help="Benchmark-only entry factory; tuple avoids the per-entry instance dictionary",
    )
    parser.add_argument(
        "--unlock-path",
        choices=("production", "legacy"),
        default="production",
        help="Compare production unlocks with rebuilding reference options per call",
    )
    parser.add_argument(
        "--release-mode",
        choices=("production", "raw-loop"),
        default="production",
        help="Benchmark-only internal credit-replenishment implementation",
    )
    parser.add_argument(
        "--measure-release",
        action="store_true",
        help="Time slot replenishment, excluding buffer-lock acquisition",
    )
    parser.add_argument(
        "--loop-delay-probe-ms",
        type=float,
        default=0,
        help="Sample asyncio sleep overshoot at this interval; zero disables probing",
    )
    parser.add_argument(
        "--max-seconds", type=float, default=60, help="Submission time limit per pass"
    )
    parser.add_argument("--stable-windows", type=int, default=5)
    parser.add_argument("--stable-tolerance", type=float, default=0.05)
    parser.add_argument("--latency-samples", type=int, default=100000)
    parser.add_argument("--buffer-items", type=int, default=128)
    parser.add_argument("--buffer-bytes", type=int, default=262144)
    parser.add_argument("--persist-delay-ms", type=int, default=50)
    parser.add_argument(
        "--payload-bytes",
        type=int,
        default=32,
        help="Padding bytes after the output:etag status",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=300,
        help="Safety timeout including setup, draining, verification, and cleanup",
    )
    parser.add_argument(
        "--output", type=Path, help="Write raw per-case metrics as JSON"
    )
    args = parser.parse_args()
    for name in (
        "requests_per_job",
        "job_concurrency",
        "repeats",
        "buffer_items",
        "buffer_bytes",
        "timeout",
        "max_seconds",
        "latency_samples",
        "flush_concurrency",
    ):
        if getattr(args, name) <= 0:
            parser.error(f"--{name.replace('_', '-')} must be positive")
    if args.payload_bytes < 0 or args.persist_delay_ms < 0:
        parser.error("Payload bytes and persistence delay must be nonnegative")
    if args.jobs is not None and args.jobs <= 0:
        parser.error("--jobs must be positive")
    if args.max_pending is not None and args.max_pending <= 0:
        parser.error("--max-pending must be positive")
    if args.admission_control == "external-only" and args.max_pending is None:
        parser.error("--admission-control external-only requires --max-pending")
    if args.release_mode == "raw-loop" and args.admission_control == "external-only":
        parser.error("--release-mode raw-loop requires internal admission")
    if args.loop_delay_probe_ms < 0:
        parser.error("--loop-delay-probe-ms must be nonnegative")
    if args.stable_windows < 2 or not 0 < args.stable_tolerance < 1:
        parser.error("Stability requires >=2 windows and tolerance between 0 and 1")
    if args.timeout <= args.max_seconds:
        parser.error("--timeout must exceed --max-seconds to allow draining")
    if any(concurrency <= 0 for concurrency in args.concurrency):
        parser.error("Concurrency values must be positive")
    url = urlparse(args.redis_url)
    if url.scheme != "redis" or url.hostname not in {"127.0.0.1", "localhost", "::1"}:
        parser.error("--redis-url must point to a loopback Redis server")
    if args.output and not args.output.parent.is_dir():
        parser.error("--output parent directory must already exist")
    return args


def main() -> None:
    args = parse_args()
    try:
        import redis.asyncio as redis_module
    except ImportError:
        raise SystemExit(
            "This benchmark requires redis-py with redis.asyncio (>=4.2). "
            "Use an isolated environment; the current Poetry dependency may be Redis 3.x."
        ) from None
    try:
        asyncio.run(run(args, redis_module))
    except (Exception, KeyboardInterrupt) as exc:
        print(f"Benchmark failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
