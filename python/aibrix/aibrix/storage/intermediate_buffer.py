import asyncio
import shutil
import tempfile
import time
from bisect import bisect_right
from dataclasses import dataclass
from itertools import count, islice
from pathlib import Path
from typing import Awaitable, Callable, Optional, Protocol, Tuple, runtime_checkable

from aibrix.logger import init_logger

_DEFAULT_LOCAL_BUFFER_ROOT = "/tmp/aibrix/intermediate-buffer"
_DEFAULT_BOUNDFLUSH_PERSIST_DELAY_MS = 50
_ROOT_MARKER = "__buffer_root__"
logger = init_logger(__name__)


@dataclass(frozen=True, slots=True)
class BufferedEntry:
    """Compact buffered payload and metadata, without an instance dictionary."""

    data: bytes
    content_type: Optional[str] = None
    metadata: Optional[dict[str, str]] = None

    def size_bytes(self) -> int:
        metadata_size = 0
        if self.metadata is not None:
            for key, value in self.metadata.items():
                metadata_size += len(key) + len(value)
        content_type_size = 0 if self.content_type is None else len(self.content_type)
        return len(self.data) + metadata_size + content_type_size


@dataclass(frozen=True, slots=True)
class BufferSpec:
    provider: str
    policy: str = "unlimited"
    local_root: Optional[str] = None
    max_items: Optional[int] = None
    max_bytes: Optional[int] = None
    persist_delay_ms: Optional[int] = None


@dataclass(frozen=True, slots=True)
class IntermediateBufferReference:
    prefix: Optional[str]
    buffer: "_PrefixBuffer"


@dataclass(frozen=True, slots=True)
class _PreparedFlushEntry:
    """One immutable operation shared by staging, prepared batches, and indexes."""

    index: int
    key: str
    entry: BufferedEntry | None  # None is an ordered backend delete operation.


@dataclass(frozen=True, slots=True)
class _PreparedStoreFlush:
    entries: list[_PreparedFlushEntry]


@runtime_checkable
class _IntermediateBuffer(Protocol):
    """Append-only staging buffer owned by one event loop, with no query view."""

    async def stage(self, key: str, entry: BufferedEntry | None) -> None:
        """Append a write or delete tombstone in generation order; return None."""
        ...

    async def flush(
        self, max_items: Optional[int] = None
    ) -> _PreparedStoreFlush | None:
        """Remove and return up to max_items operations, or None when empty.

        max_items is positive or None for no limit. Preserve generation order
        and tombstones; providers may coalesce overwritten versions.
        This transfers ownership, not backend persistence:
        the worker must retain returned operations for retry or fallback.
        """
        ...

    def has_entries(self) -> bool:
        """Return whether any staged operation remains."""
        ...

    def item_count(self) -> int:
        """Return the staged operation count after provider-specific coalescing."""
        ...

    def close(self) -> None:
        """Discard remaining staging state without persistence; return None."""
        ...


class _IntermediateStore(Protocol):
    """Uncommitted operations complementing backend storage for one buffer.

    Original storage keys are preserved in prepared batches, although providers
    may translate them internally. Missing buffered data does not imply backend
    absence. Unlike _IntermediateBuffer, stores retain prepared operations until
    persistence or fallback handoff is acknowledged with done_flush().
    Stores are single-event-loop owned: index allocation and queue publication
    do not yield, and direct cross-thread access is not supported.
    """

    async def stage(self, key: str, entry: BufferedEntry | None) -> None:
        """Append an uncommitted write or delete (entry=None); return None.

        Assign a monotonic index without persisting to backend storage. Providers
        may write to their intermediate storage and coalesce overwritten values.
        """
        ...

    async def load(self, key: str) -> Tuple[Optional[BufferedEntry], bool]:
        """Return (entry, has_pending_operation) for the newest buffered operation.

        A write returns (entry, True), a delete returns (None, True), and no
        uncommitted operation returns (None, False). Only the last case permits
        falling through to backend storage.
        """
        ...

    async def contains(self, key: str) -> bool:
        """Return True for any pending operation, including a delete tombstone.

        False means no buffered operation, not that the backend key is absent.
        """
        ...

    async def drop(self, key: str) -> bool:
        """Append a pending delete and return True when accepted.

        Backend-only or missing keys may still require deletion, so buffered
        membership must not gate acceptance.
        """
        ...

    async def prepare_flush(
        self, max_items: Optional[int] = None
    ) -> _PreparedStoreFlush | None:
        """Read up to max_items operations in index order without committing them.

        max_items is positive or None for no limit. Return a prepared batch, or
        None if there is no flushable operation. Tombstones are delete operations,
        not skipped no-ops. Provider-specific overwrite coalescing is allowed.
        Prepared operations stay retryable until done_flush() acknowledges them.
        """
        ...

    async def done_flush(self, prepared: _PreparedStoreFlush) -> None:
        """Commit a successfully persisted or safely handed-off batch; return None.

        Retire operations through its last index. Clear latest-key state only
        when it still points at or behind that boundary, preserving later writes
        and deletes. Callers serialize commits and never acknowledge failed work.
        """
        ...

    def has_entries(self) -> bool:
        """Return whether uncommitted operations remain, including tombstones."""
        ...

    def item_count(self) -> int:
        """Return the count of latest pending keys, including delete tombstones.

        This trigger count may be smaller than the operation queue when it holds
        multiple versions of a key.
        """
        ...

    def close(self) -> None:
        """Discard buffered state and release intermediate resources; return None.

        This does not persist to backend storage; callers must flush first when
        pending operations need to be retained.
        """
        ...


class _MemoryIntermediateStore:
    """Unbounded uncommitted operations complementing the backend storage view.

    This is not a full object store: a missing key says nothing about backend
    existence. load() returns (entry, True) for a pending write, (None, True)
    for a pending delete, or (None, False) when no pending operation covers the key.
    contains() reports pending operations, including tombstones, not backend
    existence. drop() always appends a delete, even for backend-only keys.

    Operations remain in generation order until persistence succeeds and
    done_flush() commits them. Committing an older operation preserves a newer
    pending write or delete for the same key.
    """

    def __init__(self) -> None:
        self._indices = count()
        self._queue: list[_PreparedFlushEntry] = []
        self._latest: dict[str, _PreparedFlushEntry] = {}

    async def stage(self, key: str, entry: BufferedEntry | None) -> None:
        operation = _PreparedFlushEntry(self._reserve_index(), key, entry)
        self._queue.append(operation)
        self._latest[key] = operation

    async def load(self, key: str) -> Tuple[Optional[BufferedEntry], bool]:
        """Return the newest entry and whether an uncommitted operation exists."""
        latest = self._latest.get(key)
        if latest is None:
            return None, False
        return latest.entry, True

    async def contains(self, key: str) -> bool:
        """Report whether this key has any uncommitted operation."""
        return key in self._latest

    async def drop(self, key: str) -> bool:
        """Accept a pending delete without assuming backend existence."""
        await self.stage(key, None)
        return True

    async def prepare_flush(
        self, max_items: Optional[int] = None
    ) -> _PreparedStoreFlush | None:
        # Persist every staged operation, including overwrites and delete tombstones.
        # The immutable records remain store-owned until successful commit.
        # Retried prepares copy only the bounded list of references.
        prepared_entries = self._queue[:max_items]
        if not prepared_entries:
            return None
        return _PreparedStoreFlush(entries=prepared_entries)

    async def done_flush(self, prepared: _PreparedStoreFlush) -> None:
        max_index = prepared.entries[-1].index
        # Derive the committed prefix from the last prepared operation's index.
        prefix_len = bisect_right(self._queue, max_index, key=lambda item: item.index)
        for operation in islice(self._queue, prefix_len):
            latest = self._latest.get(operation.key)
            if latest is not None and latest.index <= max_index:
                del self._latest[operation.key]
        # Keep both newer operations and the queue object, without a tail copy.
        del self._queue[:prefix_len]

    def has_entries(self) -> bool:
        return len(self._queue) > 0

    def item_count(self) -> int:
        return len(self._latest)

    def close(self) -> None:
        self._queue.clear()
        self._latest.clear()

    def _reserve_index(self) -> int:
        return next(self._indices)


class _QueuedMemoryIntermediateStore:
    """Append-only buffer transferring its staged immutable operation records."""

    def __init__(self) -> None:
        self._indices = count()
        self._queue: list[_PreparedFlushEntry] = []

    async def stage(self, key: str, entry: BufferedEntry | None) -> None:
        self._queue.append(_PreparedFlushEntry(self._reserve_index(), key, entry))

    async def flush(
        self, max_items: Optional[int] = None
    ) -> _PreparedStoreFlush | None:
        """Transfer a bounded queue prefix to the worker, preserving all versions."""
        # Transfer references to the same records; do not reconstruct each
        # operation or allocate an additional temporary prefix list.
        prepared_entries = self._queue[:max_items]
        if not prepared_entries:
            return None
        # Keep the queue object instead of copying its unconsumed tail into a
        # new list. Prefix deletion still shifts the remaining references.
        del self._queue[: len(prepared_entries)]
        return _PreparedStoreFlush(entries=prepared_entries)

    def has_entries(self) -> bool:
        return len(self._queue) > 0

    def item_count(self) -> int:
        return len(self._queue)

    def close(self) -> None:
        self._queue.clear()

    def _reserve_index(self) -> int:
        return next(self._indices)


class _LocalIntermediateStore:
    """Local pending view supporting retryable commits and worker-owned draining.

    Unlimited callers use prepare_flush()/done_flush() to retain data until
    persistence succeeds. Bound callers use flush() to transfer loaded entries
    to the worker, which owns retries and fallback after local cleanup.
    """

    def __init__(self, root: str, base_root: str, prefix: Optional[str]) -> None:
        self._root = Path(root)
        self._base_root = Path(base_root)
        self._prefix = prefix
        self._indices = count()
        self._queue: list[tuple[int, str, bool]] = []
        self._latest: dict[str, tuple[int, bool]] = {}
        self._root.mkdir(parents=True, exist_ok=True)
        from aibrix.storage.local import LocalStorage

        self._storage = LocalStorage(base_path=str(self._root))

    async def stage(self, key: str, entry: BufferedEntry | None) -> None:
        if entry is None:
            await self._storage.delete_object(self._storage_key(key))
            index = self._reserve_index()
            self._queue.append((index, key, False))
            self._latest[key] = (index, False)
            return
        await self._storage.put_object(
            self._storage_key(key),
            entry.data,
            content_type=entry.content_type,
            metadata=entry.metadata,
        )
        index = self._reserve_index()
        self._queue.append((index, key, True))
        self._latest[key] = (index, True)

    async def load(self, key: str) -> Tuple[Optional[BufferedEntry], bool]:
        latest = self._latest.get(key)
        if latest is None:
            return None, False
        if not latest[1]:
            return None, True
        storage_key = self._storage_key(key)
        data = await self._storage.get_object(storage_key)
        metadata = await self._storage.head_object(storage_key)
        return BufferedEntry(
            data=data,
            content_type=metadata.content_type,
            metadata=metadata.metadata,
        ), True

    async def contains(self, key: str) -> bool:
        return key in self._latest

    async def drop(self, key: str) -> bool:
        await self.stage(key, None)
        return True

    async def prepare_flush(
        self, max_items: Optional[int] = None
    ) -> _PreparedStoreFlush | None:
        prepared_entries: list[_PreparedFlushEntry] = []
        for index, key, present in self._queue:
            latest = self._latest.get(key)
            if latest is None or latest[0] != index:
                continue
            entry: BufferedEntry | None = None
            if present:
                loaded, has_pending_operation = await self.load(key)
                if not has_pending_operation or loaded is None:
                    continue
                entry = loaded
            prepared_entries.append(
                _PreparedFlushEntry(index=index, key=key, entry=entry)
            )
            if max_items is not None and len(prepared_entries) >= max_items:
                break
        if not prepared_entries:
            return None
        return _PreparedStoreFlush(entries=prepared_entries)

    async def done_flush(self, prepared: _PreparedStoreFlush) -> None:
        for entry in prepared.entries:
            latest = self._latest.get(entry.key)
            if latest is not None and latest[0] <= entry.index:
                await self._storage.delete_object(self._storage_key(entry.key))
        max_index = prepared.entries[-1].index
        prefix_len = bisect_right(self._queue, max_index, key=lambda item: item[0])
        for _, key, _ in self._queue[:prefix_len]:
            latest = self._latest.get(key)
            if latest is not None and latest[0] <= max_index:
                del self._latest[key]
        self._queue = self._queue[prefix_len:]

    async def flush(
        self, max_items: Optional[int] = None
    ) -> _PreparedStoreFlush | None:
        """Load and retire a bounded batch, transferring ownership to the worker."""
        prepared = await self.prepare_flush(max_items)
        if prepared is not None:
            await self.done_flush(prepared)
        return prepared

    def has_entries(self) -> bool:
        return len(self._queue) > 0

    def item_count(self) -> int:
        return len(self._latest)

    def close(self) -> None:
        self._queue.clear()
        self._latest.clear()
        if self._root.exists():
            shutil.rmtree(self._root, ignore_errors=True)
            self._prune_empty_dirs(self._root.parent)

    def _prune_empty_dirs(self, path: Path) -> None:
        while path != self._base_root and path.exists():
            if any(path.iterdir()):
                return
            path.rmdir()
            path = path.parent

    def _storage_key(self, key: str) -> str:
        normalized_key = key.rstrip("/")
        if not normalized_key:
            raise ValueError("Intermediate buffer key must not be empty")
        if self._prefix is None:
            return normalized_key
        if normalized_key == self._prefix:
            return _ROOT_MARKER
        if not normalized_key.startswith(f"{self._prefix}/"):
            raise ValueError(
                f"Buffer prefix {self._prefix} does not cover storage key {key}"
            )
        return normalized_key[len(self._prefix) + 1 :]

    def _reserve_index(self) -> int:
        return next(self._indices)


class _PrefixBuffer:
    """Shared base for policy-specific prefix buffer implementations."""

    def __init__(
        self,
        prefix: Optional[str],
        spec: BufferSpec,
        flush_entries: Callable[
            [list[tuple[str, BufferedEntry | None]]], Awaitable[None]
        ],
    ) -> None:
        # Buffer ownership and policy configuration.
        self.prefix = None if prefix is None else self._normalize_prefix(prefix)
        self.provider = spec.provider
        self._policy = spec.policy
        self._max_items = spec.max_items
        self._max_bytes = spec.max_bytes
        self._persist_delay_ms = self._effective_persist_delay_ms(spec.persist_delay_ms)
        self._local_root = spec.local_root

        # Backend flush callback that persists a detached batch to real storage.
        self._flush_entries = flush_entries

        # Single lock protecting staging, scheduling, and lifecycle state.
        # Workers release it before backend I/O; each policy owns its flush loop.
        self._lock = asyncio.Lock()
        self._pending_bytes = 0

        # One worker owns persistence. Explicit flush callers only wake it.
        self._flush_task: asyncio.Task[None] | None = None

        # Wakeup signal for new work or an immediate-flush condition. Clear it
        # under _lock before waiting so a later writer's signal is not lost.
        self._flush_signal = asyncio.Event()

        # Absolute monotonic deadline anchored to the first pending operation.
        # Policies reset it after the pending store empties or is detached.
        self._flush_deadline: float | None = None

        # Shutdown prevents future scheduling and cancels the owned worker.
        self._closed = False

    async def put(self, key: str, entry: BufferedEntry) -> None:
        raise NotImplementedError

    async def put_data(
        self,
        key: str,
        data: bytes | str,
        content_type: Optional[str] = None,
        metadata: Optional[dict[str, str]] = None,
    ) -> None:
        """Stage bytes or UTF-8 text; bounded policies admit before conversion."""
        await self.put(
            key,
            BufferedEntry(
                data=data.encode("utf-8") if isinstance(data, str) else data,
                content_type=content_type,
                metadata=metadata,
            ),
        )

    async def get(self, key: str) -> Tuple[Optional[BufferedEntry], bool]:
        raise NotImplementedError

    async def exists(self, key: str) -> bool:
        raise NotImplementedError

    async def delete(self, key: str) -> bool:
        raise NotImplementedError

    async def flush(self) -> None:
        """Signal the worker and wait for this policy's current flush boundary.

        Return no entries: the worker owns persistence, while store-level flush
        methods return prepared batches for the worker to consume.
        """
        raise NotImplementedError

    async def wait_for_storage_flush(self) -> bool:
        raise NotImplementedError

    def has_entries(self) -> bool:
        raise NotImplementedError

    def close(self) -> None:
        raise NotImplementedError

    def matches_spec(self, spec: BufferSpec) -> bool:
        return (
            self.provider == spec.provider
            and self._policy == spec.policy
            and self._max_items == spec.max_items
            and self._max_bytes == spec.max_bytes
            and self._persist_delay_ms
            == self._effective_persist_delay_ms(spec.persist_delay_ms)
        )

    def matches(self, key: str) -> bool:
        if self.prefix is None:
            return True
        normalized_key = key.rstrip("/")
        return normalized_key == self.prefix or key.startswith(f"{self.prefix}/")

    def _local_buffer_root(self, prefix: str, local_root: Optional[str]) -> str:
        root = Path(local_root or _DEFAULT_LOCAL_BUFFER_ROOT)
        return str(root / prefix.lstrip("/"))

    def _effective_persist_delay_ms(
        self, persist_delay_ms: Optional[int]
    ) -> Optional[int]:
        if self._policy == "boundflush" and persist_delay_ms is None:
            return _DEFAULT_BOUNDFLUSH_PERSIST_DELAY_MS
        return persist_delay_ms

    def _new_store(self) -> _IntermediateStore:
        if self.provider == "memory":
            return _MemoryIntermediateStore()
        if self.provider == "local":
            return self._new_local_store()
        raise ValueError(f"Unsupported intermediate buffer provider: {self.provider}")

    def _new_local_store(self) -> _LocalIntermediateStore:
        """Create an isolated local segment for a store or staging buffer."""
        base_root = self._local_root or _DEFAULT_LOCAL_BUFFER_ROOT
        local_prefix = self.prefix or "_global"
        generation_root = Path(self._local_buffer_root(local_prefix, base_root))
        generation_root.mkdir(parents=True, exist_ok=True)
        # Independent buffers may share a prefix/root. Allocate atomically so
        # active, detached, and fallback stores never reuse each other's files.
        store_root = tempfile.mkdtemp(prefix="segment-", dir=generation_root)
        return _LocalIntermediateStore(store_root, base_root, self.prefix)

    def _entry_size(self, key: str, entry: BufferedEntry | None) -> int:
        """Estimate operation bytes, including the key of a delete tombstone."""
        # ASCII byte count needs no temporary encoded key. Preserve UTF-8
        # accounting for non-ASCII keys instead of changing the byte trigger.
        key_size = len(key) if key.isascii() else len(key.encode("utf-8"))
        return key_size + (0 if entry is None else entry.size_bytes())

    def _spec_flush_due_locked(
        self, item_count: int, now: Optional[float] = None
    ) -> bool:
        """Check item, byte, and deadline triggers without policy-specific rules."""
        return (
            (self._max_items is not None and item_count >= self._max_items)
            or (self._max_bytes is not None and self._pending_bytes >= self._max_bytes)
            or (
                self._flush_deadline is not None
                and (time.monotonic() if now is None else now) >= self._flush_deadline
            )
        )

    def _arm_flush_deadline_locked(self) -> None:
        """Anchor a missing deadline without postponing it on subsequent puts."""
        if self._flush_deadline is None and self._persist_delay_ms is not None:
            self._flush_deadline = time.monotonic() + self._persist_delay_ms / 1000.0

    def _flush_timeout_locked(self) -> Optional[float]:
        """Return remaining deadline seconds, or None for a signal-only wait."""
        if self._flush_deadline is None:
            return None
        return max(0.0, self._flush_deadline - time.monotonic())

    async def _wait_for_flush_signal(self, timeout: Optional[float]) -> None:
        """Wait outside _lock until signaled or timed out; propagate cancellation."""
        try:
            await asyncio.wait_for(self._flush_signal.wait(), timeout=timeout)
        except asyncio.TimeoutError:
            pass

    def _cancel_flush_worker(self) -> None:
        """Stop scheduling and cancel this worker; leave policy cleanup to close."""
        self._closed = True
        self._flush_signal.set()
        if self._flush_task is not None and not self._flush_task.done():
            self._flush_task.cancel()
        self._flush_task = None

    @staticmethod
    def _normalize_prefix(prefix: str) -> str:
        normalized = prefix.rstrip("/")
        if not normalized:
            raise ValueError("Intermediate buffer prefix must not be empty")
        return normalized


class _PrefixUnlimitedBuffer(_PrefixBuffer):
    """Unlimited pending view owning ordered persistence and successful commits.

    Its worker honors item, byte, and delay triggers without imposing a storage
    capacity limit. Without triggers, operations wait for an explicit flush().
    Once flushing starts, failures leave operations in the store for automatic
    retries. Only successful persistence is acknowledged with done_flush().
    Reads, staging, and prepare/commit share a lock; backend I/O does not hold it.
    """

    def __init__(
        self,
        prefix: Optional[str],
        spec: BufferSpec,
        flush_entries: Callable[
            [list[tuple[str, BufferedEntry | None]]], Awaitable[None]
        ],
    ) -> None:
        super().__init__(prefix, spec, flush_entries)
        self._store = self._new_store()
        self._flush_requested = False
        # Store indices start at zero. Each staged operation advances the
        # generation, including tombstones, so explicit waits pin a fixed target.
        self._next_flush_generation = 0
        self._completed_flush_generation = 0
        self._flush_waiters: list[tuple[int, asyncio.Future[None]]] = []

    async def put(self, key: str, entry: BufferedEntry | None) -> None:
        """Stage a write or tombstone and arm any configured worker triggers."""
        async with self._lock:
            if self._closed:
                raise RuntimeError("Intermediate buffer is closed")
            was_empty = not self._store.has_entries()
            await self._store.stage(key, entry)
            self._next_flush_generation += 1
            self._pending_bytes += self._entry_size(key, entry)
            if was_empty:
                self._flush_deadline = None
                self._arm_flush_deadline_locked()
            self._ensure_flush_worker_locked()

    async def get(self, key: str) -> Tuple[Optional[BufferedEntry], bool]:
        """Read the pending view, distinguishing deletion from no pending data."""
        async with self._lock:
            return await self._store.load(key)

    async def exists(self, key: str) -> bool:
        """Report a pending value; tombstones and missing operations return False."""
        async with self._lock:
            entry, _ = await self._store.load(key)
            return entry is not None

    async def delete(self, key: str) -> bool:
        """Append a pending delete, including for a backend-only key."""
        await self.put(key, None)
        return True

    async def flush(self) -> None:
        """Signal the worker and wait for operations pending at call time.

        Return None once this request's generation is committed. An attempt
        failure propagates to the caller, but the worker retains and retries the
        failed operations. Later writes do not extend the generation target.
        """
        async with self._lock:
            if self._closed:
                raise RuntimeError("Intermediate buffer is closed")
            if not self._store.has_entries():
                return
            waiter: asyncio.Future[None] = asyncio.get_running_loop().create_future()
            self._flush_waiters.append((self._next_flush_generation, waiter))
            self._flush_requested = True
            self._ensure_flush_worker_locked()
        await waiter

    def _should_flush_locked(self) -> bool:
        """Check explicit, count, byte, and first-operation deadline triggers."""
        return self._flush_requested or self._spec_flush_due_locked(
            self._store.item_count()
        )

    def _ensure_flush_worker_locked(self) -> None:
        """Create a spec-driven worker or wake it for an immediate flush."""
        if self._closed:
            return
        configured = (
            self._max_items is not None
            or self._max_bytes is not None
            or self._persist_delay_ms is not None
        )
        if not configured and not self._flush_requested:
            return
        if self._should_flush_locked():
            self._flush_signal.set()
        if self._flush_task is None or self._flush_task.done():
            self._flush_task = asyncio.create_task(self._serve_flushes())

    def _notify_flush_waiters_locked(
        self,
        error: Optional[Exception] = None,
    ) -> None:
        """Resolve fixed-generation requests, or report an attempt's failure."""
        pending = []
        for generation, waiter in self._flush_waiters:
            if waiter.done():
                continue
            if error is not None:
                waiter.set_exception(error)
                continue
            if generation <= self._completed_flush_generation:
                waiter.set_result(None)
            else:
                pending.append((generation, waiter))
        self._flush_waiters = pending

    async def _serve_flushes(self) -> None:
        """Wait for spec triggers and persist without retiring failed operations.

        Unlike the bound worker, this worker never drains or swaps the store.
        It prepares an ordered chunk under the state lock, releases the lock for
        backend persistence, and commits that exact chunk only after success.
        A flushing cycle drains pending work and retries failures until empty.
        """
        try:
            while True:
                async with self._lock:
                    if self._closed or not self._store.has_entries():
                        self._flush_requested = False
                        self._flush_deadline = None
                        self._pending_bytes = 0
                        self._flush_task = None
                        return
                    self._flush_signal.clear()
                    if self._should_flush_locked():
                        self._flush_requested = True
                        prepared = await self._store.prepare_flush(self._max_items)
                        timeout = None
                    else:
                        prepared = None
                        timeout = self._flush_timeout_locked()
                if prepared is None:
                    # Wait for next flush signal
                    await self._wait_for_flush_signal(timeout)
                    continue
                entries = [(item.key, item.entry) for item in prepared.entries]
                try:
                    await self._flush_entries(entries)
                except Exception as exc:
                    async with self._lock:
                        self._notify_flush_waiters_locked(error=exc)
                    logger.warning(
                        "Unlimited intermediate buffer storage flush failed; retrying later",
                        prefix=self.prefix,
                        provider=self.provider,
                        error=str(exc),
                    )
                    # Keep the prepared chunk in place. A new explicit request
                    # can wake this retry sooner, without creating another worker.
                    await self._wait_for_flush_signal(
                        _DEFAULT_BOUNDFLUSH_PERSIST_DELAY_MS / 1000.0
                    )
                    continue
                async with self._lock:
                    await self._store.done_flush(prepared)
                    self._completed_flush_generation = max(
                        self._completed_flush_generation, prepared.entries[-1].index + 1
                    )
                    self._pending_bytes = max(
                        0,
                        self._pending_bytes
                        - sum(self._entry_size(key, entry) for key, entry in entries),
                    )
                    self._notify_flush_waiters_locked()
        finally:
            async with self._lock:
                if self._flush_task is asyncio.current_task():
                    self._flush_task = None

    async def wait_for_storage_flush(self) -> bool:
        return False

    def has_entries(self) -> bool:
        return self._store.has_entries()

    def close(self) -> None:
        """Cancel the worker and explicit requests before discarding pending data."""
        self._cancel_flush_worker()
        self._notify_flush_waiters_locked(
            error=RuntimeError("Intermediate buffer is closed")
        )
        self._store.close()


class _PrefixBoundFlushBuffer(_PrefixBuffer):
    """Bounded prefix buffer with background flush, retry, and fallback state.

    With max_items configured, at most twice that many writes may be reserved,
    staged, or in flight. Capacity returns after persistence or safe handoff to
    the unlimited fallback; fallback backlog is intentionally outside this cap.
    Byte-only configurations retain their existing soft flush trigger.
    """

    def __init__(
        self,
        prefix: Optional[str],
        spec: BufferSpec,
        flush_entries: Callable[
            [list[tuple[str, BufferedEntry | None]]], Awaitable[None]
        ],
    ) -> None:
        super().__init__(prefix, spec, flush_entries)

        # Condition used by waiters that snapshot a flush boundary and then wait
        # for that specific boundary generation to complete. The inherited lock
        # also protects store swaps; detached stores drain outside that lock.
        self._storage_flush_condition = asyncio.Condition(self._lock)

        # Count of detached batches currently being persisted to backend storage.
        self._inflight_flushes = 0

        # Monotonic sequence assigned to each staged write so a waiter can pin
        # "everything buffered up to now" without being delayed by later writes.
        self._next_flush_generation = 0
        self._active_flush_generation = 0
        self._completed_flush_generation = 0

        # Last backend flush error; boundary waiters do not raise this error.
        self._last_flush_error: Exception | None = None

        # One unlimited buffer owns failed/deferred operations and their
        # prepare/persist/commit lifecycle and independent spec-driven worker.
        # The fallback keeps pending entries visible until its own retry succeeds.
        self._fallback_store = _PrefixUnlimitedBuffer(
            self.prefix,
            BufferSpec(
                provider=self.provider,
                policy="unlimited",
                local_root=self._local_root,
                max_items=self._max_items,
                max_bytes=self._max_bytes,
                persist_delay_ms=_DEFAULT_BOUNDFLUSH_PERSIST_DELAY_MS,
            ),
            self._flush_entries,
        )

        # Detached stores still being drained or awaiting close after their
        # entries have been handed off to backend persistence.
        self._draining_stores: list[_IntermediateBuffer] = []
        self._draining_generations: dict[_IntermediateBuffer, int] = {}

        # Active append target for new writes.
        self._buffer = self._new_buffer()

        # Queue wakeups are O(1) per waiter, including large completion bursts.
        # Acquire outside _lock so waiting producers cannot block persistence.
        self._write_slots: asyncio.Queue[None] | None = None
        if self._max_items is not None:
            if self._max_items <= 0:
                raise ValueError("max_items must be greater than 0")
            self._write_slots = asyncio.Queue(maxsize=2 * self._max_items)
            for _ in range(2 * self._max_items):
                self._write_slots.put_nowait(None)

    def _new_buffer(self) -> _IntermediateBuffer:
        """Create memory or local staging with the same draining interface."""
        if self.provider == "memory":
            return _QueuedMemoryIntermediateStore()
        if self.provider == "local":
            return self._new_local_store()
        raise ValueError(f"Unsupported intermediate buffer provider: {self.provider}")

    async def put(self, key: str, entry: BufferedEntry) -> None:
        """Wait for admission, then stage without waiting for this write's flush.

        Cancellation or staging failure returns an acquired slot. A closed
        buffer rejects both new calls and producers already waiting for capacity.
        """
        if self._closed:
            raise RuntimeError("Intermediate buffer is closed")
        if self._write_slots is not None:
            await self._write_slots.get()
            self._write_slots.task_done()
        try:
            await self._stage_admitted_entry(key, entry)
        except BaseException:
            self._release_write_slots(1)
            raise

    async def put_data(
        self,
        key: str,
        data: bytes | str,
        content_type: Optional[str] = None,
        metadata: Optional[dict[str, str]] = None,
    ) -> None:
        """Admit raw data before encoding or constructing a buffered entry.

        Waiting producers retain only their caller's data, not a Reader,
        converted payload, or BufferedEntry. No permit object or task-local
        reservation is needed: this method owns admission through staging.
        Conversion/staging failure returns capacity; successful writes retain
        it until persistence or safe fallback handoff, exactly like put().
        """
        if self._closed:
            raise RuntimeError("Intermediate buffer is closed")
        if self._write_slots is not None:
            await self._write_slots.get()
            self._write_slots.task_done()
        try:
            if self._closed:
                raise RuntimeError("Intermediate buffer is closed")
            entry = BufferedEntry(
                data=data.encode("utf-8") if isinstance(data, str) else data,
                content_type=content_type,
                metadata=metadata,
            )
            await self._stage_admitted_entry(key, entry)
        except BaseException:
            self._release_write_slots(1)
            raise

    async def _stage_admitted_entry(self, key: str, entry: BufferedEntry) -> None:
        """Publish an admitted entry without extending the waiting call stack."""
        async with self._lock:
            if self._closed:
                raise RuntimeError("Intermediate buffer is closed")
            await self._buffer.stage(key, entry)
            self._last_flush_error = None
            self._next_flush_generation += 1
            self._active_flush_generation = self._next_flush_generation
            # Approximate byte accounting is enough for flush triggering.
            self._pending_bytes += self._entry_size(key, entry)
            self._sync_storage_flush_event_locked()
            self._ensure_flush_task_locked()

    def _release_write_slots(self, item_count: int) -> None:
        """Return completed reservations, or pass a shutdown wakeup to waiters."""
        if self._write_slots is None:
            return
        if self._closed:
            # One available slot cascades through rejected put calls, waking
            # every queued producer without exceeding the queue's capacity.
            if self._write_slots.empty():
                self._write_slots.put_nowait(None)
            return
        for _ in range(item_count):
            self._write_slots.put_nowait(None)

    async def get(self, key: str) -> Tuple[Optional[BufferedEntry], bool]:
        """Warn, wait for the active flush boundary, then consult fallback data."""
        if await self.wait_for_storage_flush():
            # Warn only if wait actually happens.
            logger.warning(
                "Query on boundflush intermediate buffer forces a storage flush barrier; avoid buffered read on this path",
                key=key,
                prefix=self.prefix,
                provider=self.provider,
                policy=self._policy,
            )
        async with self._lock:
            return await self._load_from_fallback_locked(key)

    async def exists(self, key: str) -> bool:
        """Warn, wait for the active flush boundary, then consult fallback data."""
        if await self.wait_for_storage_flush():
            logger.warning(
                "Exists on boundflush intermediate buffer forces a storage flush barrier; avoid buffered existence check on this path",
                key=key,
                prefix=self.prefix,
                provider=self.provider,
                policy=self._policy,
            )
        async with self._lock:
            return await self._contains_in_fallback_locked(key)

    async def delete(self, key: str) -> bool:
        """Warn, wait for the active flush boundary, then drop fallback data."""
        if await self.wait_for_storage_flush():
            logger.warning(
                "Delete on boundflush intermediate buffer forces a storage flush barrier; avoid buffered delete on this path",
                key=key,
                prefix=self.prefix,
                provider=self.provider,
                policy=self._policy,
            )
        async with self._lock:
            return await self._drop_from_fallback_locked(key)

    async def flush(self) -> None:
        """Wake the worker and wait for the active boundary, returning no entries."""
        async with self._lock:
            if self._buffer.has_entries():
                self._flush_deadline = time.monotonic()
            self._flush_signal.set()
            self._ensure_flush_task_locked()
            self._sync_storage_flush_event_locked()
        await self.wait_for_storage_flush()

    async def wait_for_storage_flush(self) -> bool:
        """Wait for writes already buffered at call time to cross a flush boundary.
        Return False if writes are all flushed.
        """
        async with self._storage_flush_condition:
            target_generation = self._current_flush_target_locked()
            if target_generation <= self._completed_flush_generation:
                return False
            while self._completed_flush_generation < target_generation:
                await self._storage_flush_condition.wait()
            return True

    def has_entries(self) -> bool:
        """Report whether any active, draining, or fallback data is still buffered."""
        return (
            self._buffer.has_entries()
            or bool(self._draining_stores)
            or self._fallback_store.has_entries()
        )

    def close(self) -> None:
        """Stop scheduling, cancel the worker, and release all local buffer state."""
        self._cancel_flush_worker()
        self._release_write_slots(0)
        self._buffer.close()
        for store in self._draining_stores:
            store.close()
        self._draining_stores.clear()
        self._draining_generations.clear()
        self._fallback_store.close()

    async def _flush_after_delay(self) -> None:
        """Serve active-buffer persistence or handoff to the fallback worker.

        Each iteration selects one action under _lock, then releases the lock
        before waiting, draining a detached buffer, or calling backend storage:

        - Closed: stop, clear the worker reference, and notify boundary waiters.
        - Active and fallback pending: detach active data for fallback handoff.
        - No active data: retire this worker; fallback retries independently.
        - Active data reaches a bound/deadline: detach it for backend persistence.
        - Active data is not due yet: wait for its deadline or a wakeup signal.

        The local variables describe the selected action, not persistent state:
        detached is (old_buffer, last_write_generation), or None. timeout is the
        remaining active-batch delay and is consumed only when no buffer detached.
        timeout=None in immediate-action branches does not request a wait.

        New puts append to the active buffer, never to a detached buffer. While
        fallback has pending operations (including its in-flight prepared chunk),
        newer active data goes into fallback rather than directly to the backend.
        Its unlimited worker preserves order and removes data only after success.

        A storage-flush boundary completes when every operation in that detached
        generation has persisted or reached fallback, not when fallback becomes
        durable. Retrying fallback therefore does not extend boundary waits.
        This method returns no data; close() may cancel it to stop the worker.
        """
        try:
            while True:
                # Select one action atomically with puts, deletes, and signals.
                # Re-evaluate state after every wait or chunk: writes may arrive
                # while this worker is outside the lock.
                async with self._lock:
                    if self._closed:
                        # Do not schedule any further retries after shutdown.
                        self._flush_task = None
                        self._sync_storage_flush_event_locked()
                        return
                    fallback_pending = self._fallback_store.has_entries()
                    if not self._buffer.has_entries():
                        # Fallback retries flush independently and does not depends on this worker
                        # Stop when active data is empty even if fallback remains;
                        # its own unlimited worker continues until it succeeds.
                        # Clear the reference under the put lock so a later
                        # active writer can reliably start a replacement task.
                        self._flush_deadline = None
                        self._flush_task = None
                        self._sync_storage_flush_event_locked()
                        return
                    if fallback_pending:
                        # Detach newer active operations for fallback, rather than
                        # persisting them ahead of the existing retry backlog.
                        # The swap installs a fresh active buffer and tracks the
                        # old generation until its entire fallback handoff ends.
                        detached = self._detach_buffer_locked(track_storage_flush=True)
                        # No timer or fallback attempt in this iteration; dispatch
                        # the detached-buffer action after releasing the lock.
                        timeout = None
                    elif self._should_flush_locked(time.monotonic()):
                        # No fallback backlog exists, and an item/byte bound,
                        # explicit immediate deadline, or time limit is reached.
                        # Detach now; backend work will not hold the put lock.
                        detached = self._detach_buffer_locked(track_storage_flush=True)
                        timeout = None
                    else:
                        # Active data exists but has not reached a flush trigger.
                        # Usually put() already armed its first-entry deadline.
                        # Only initialize a missing deadline; later writes must
                        # not reset it and keep postponing this batch.
                        if self._flush_deadline is None:
                            if self._persist_delay_ms is None:
                                raise RuntimeError(
                                    "Boundflush intermediate buffer requires a persist delay"
                                )
                            self._arm_flush_deadline_locked()
                        # Use remaining monotonic time, not another full delay,
                        # so a late wakeup does not add another persistence period.
                        timeout = self._flush_timeout_locked()
                        detached = None
                        # Clear while holding the selection lock. A later put()
                        # or manual flush can set the event before wait() starts;
                        # asyncio.Event retains that signal, so it is not lost.
                        self._flush_signal.clear()
                    # Publish lifecycle changes to fixed-generation waiters.
                    # This does not treat fallback retries as active-boundary work.
                    self._sync_storage_flush_event_locked()

                # No state lock is held across the waits or backend calls below.
                if detached is None:
                    # Only the not-yet-due active branch selects this action.
                    # A signal is a hint to reconsider state, not proof that a
                    # flush is due; timeout and signal both return to selection.
                    await self._wait_for_flush_signal(timeout)
                    continue
                flush_store, batch_generation = detached
                try:
                    if self._fallback_store.has_entries():
                        # Append all detached chunks after the existing backlog.
                        # The handoff helper completes batch_generation only once
                        # every chunk is safely owned by the fallback store.
                        await self._move_buffer_to_fallback(
                            flush_store, batch_generation
                        )
                    else:
                        # Persist chunks with one immediate retry. A double
                        # failure hands that chunk and all remaining operations
                        # to fallback; it does not raise to boundary waiters.
                        await self._flush_detached_store(flush_store, batch_generation)
                finally:
                    # Retire the old buffer's tracking/resources, not the fresh
                    # active buffer receiving puts while persistence was running.
                    await self._finish_detached_buffer(flush_store)
        except asyncio.CancelledError:
            # Shutdown cancellation is not a backend error or a retry request.
            raise

    async def _flush_detached_store(
        self, buffer: _IntermediateBuffer, batch_generation: int
    ) -> bool:
        """Persist one detached store chunk by chunk, falling back on failure."""
        flushed_any = False
        while True:
            prepared = await buffer.flush(self._max_items)
            if prepared is None:
                await self._complete_storage_flush(batch_generation)
                return flushed_any
            flushed_any = True
            flushed_entries = [
                (prepared_entry.key, prepared_entry.entry)
                for prepared_entry in prepared.entries
            ]
            flush_succeeded = await self._persist_flushed_entries(flushed_entries)
            if flush_succeeded:
                continue
            await self._enqueue_fallback_entries(flushed_entries)
            # Move remaining entries in the buffer to fallback
            await self._move_buffer_to_fallback(buffer, batch_generation)
            return True

    def _should_flush_locked(self, now: Optional[float] = None) -> bool:
        """Evaluate item, byte, immediate, and deadline-based flush triggers."""
        return self._persist_delay_ms == 0 or self._spec_flush_due_locked(
            self._buffer.item_count(), now
        )

    def _ensure_flush_task_locked(self) -> None:
        """Create or wake the worker after the buffer becomes flushable or timed."""
        if self._fallback_store.has_entries():
            self._flush_signal.set()
        elif self._should_flush_locked():
            self._flush_deadline = time.monotonic()
            self._flush_signal.set()
        elif self._flush_deadline is None:
            if self._persist_delay_ms is None:
                raise RuntimeError(
                    "Boundflush intermediate buffer requires a persist delay"
                )
            self._arm_flush_deadline_locked()
        if self._flush_task is None or self._flush_task.done():
            self._flush_task = asyncio.create_task(self._flush_after_delay())
        self._sync_storage_flush_event_locked()

    async def _persist_flushed_entries(
        self,
        flushed_entries: list[tuple[str, BufferedEntry | None]],
    ) -> bool:
        """Persist one detached chunk with one retry, keeping it staged on failure."""
        try:
            await self._flush_entries(flushed_entries)
        except Exception as first_exc:
            logger.warning(
                "Intermediate buffer storage flush failed; retrying once",
                prefix=self.prefix,
                provider=self.provider,
                policy=self._policy,
                error=str(first_exc),
            )
            try:
                await self._flush_entries(flushed_entries)
            except Exception as retry_exc:
                async with self._lock:
                    self._last_flush_error = retry_exc
                logger.warning(
                    "Intermediate buffer storage flush failed twice; falling back to unlimited buffering",
                    prefix=self.prefix,
                    provider=self.provider,
                    policy=self._policy,
                    error=str(retry_exc),
                )
                return False
        async with self._lock:
            self._last_flush_error = None
            self._release_write_slots(len(flushed_entries))
        return True

    async def _complete_storage_flush(self, generation: int) -> None:
        """Complete an active boundary only after all its chunks are handed off."""
        async with self._lock:
            self._completed_flush_generation = max(
                self._completed_flush_generation, generation
            )
            self._sync_storage_flush_event_locked()

    def _begin_storage_flush_locked(self) -> None:
        """Mark one detached batch as in flight and block storage-flush waiters."""
        self._inflight_flushes += 1

    def _detach_buffer_locked(
        self, *, track_storage_flush: bool
    ) -> tuple[_IntermediateBuffer, int] | None:
        """Swap out the active store in O(1) so draining happens outside the lock."""
        if not self._buffer.has_entries():
            return None
        buffer = self._buffer
        self._buffer = self._new_buffer()
        self._pending_bytes = 0
        self._flush_deadline = None
        store_generation = self._active_flush_generation
        self._active_flush_generation = self._completed_flush_generation
        if track_storage_flush:
            self._begin_storage_flush_locked()
            self._draining_stores.append(buffer)
            self._draining_generations[buffer] = store_generation
        return buffer, store_generation

    def _sync_storage_flush_event_locked(self) -> None:
        """Keep the flush-boundary event aligned with active and in-flight work only

        The event is cleared while any active-flush boundary work still exists:
        - `_store` has entries not yet detached
        - `_draining_stores` still represent detached batches not fully retired
        - `_flush_task` is still armed for the active store's deadline
        - `_inflight_flushes > 0` means backend persistence is still running

        `_fallback_store` is intentionally not counted here. Once a batch has
        been handed off there, the active flush boundary is considered reached,
        even though retry work may still remain visible in fallback.
        """
        if not (
            self._buffer.has_entries()
            or bool(self._draining_stores)
            or (
                self._flush_task is not None
                and (self._buffer.has_entries() or self._flush_deadline is not None)
            )
            or self._inflight_flushes > 0
        ):
            self._completed_flush_generation = max(
                self._completed_flush_generation, self._active_flush_generation
            )
        self._storage_flush_condition.notify_all()

    async def _finish_detached_buffer(
        self,
        buffer: _IntermediateBuffer,
    ) -> None:
        """Clear detached-store bookkeeping after backend persistence completes."""
        async with self._lock:
            if buffer in self._draining_stores:
                self._draining_stores.remove(buffer)
            self._draining_generations.pop(buffer, None)
            self._inflight_flushes = max(0, self._inflight_flushes - 1)
            self._sync_storage_flush_event_locked()
        buffer.close()

    def _current_flush_target_locked(self) -> int:
        """Return the latest active-boundary generation visible to the caller."""
        target_generation = self._active_flush_generation
        if self._draining_generations:
            target_generation = max(
                target_generation, max(self._draining_generations.values())
            )
        return target_generation

    async def _enqueue_fallback_entries(
        self, flushed_entries: list[tuple[str, BufferedEntry | None]]
    ) -> None:
        """Append failed or deferred operations to the shared ordered retry store."""
        async with self._lock:
            for key, entry in flushed_entries:
                await self._fallback_store.put(key, entry)
                # Ownership has transferred; unlimited fallback retries must
                # not keep producers blocked during a backend outage.
                self._release_write_slots(1)

    async def _load_from_fallback_locked(
        self, key: str
    ) -> Tuple[Optional[BufferedEntry], bool]:
        """Return the newest visible fallback value for a key, if any."""
        if not self._fallback_store.has_entries():
            return None, False
        return await self._fallback_store.get(key)

    async def _contains_in_fallback_locked(self, key: str) -> bool:
        """Check the newest pending operation; a tombstone hides older writes."""
        entry, _ = await self._load_from_fallback_locked(key)
        return entry is not None

    async def _drop_from_fallback_locked(self, key: str) -> bool:
        """Append an ordered tombstone when the fallback pending view is nonempty."""
        if not self._fallback_store.has_entries():
            return False
        deleted = await self._fallback_store.delete(key)
        return deleted

    async def _move_buffer_to_fallback(
        self, buffer: _IntermediateBuffer, generation: int
    ) -> None:
        """Move the remaining prepared chunks from one store into fallback order."""
        while True:
            prepared = await buffer.flush(self._max_items)
            if prepared is None:
                await self._complete_storage_flush(generation)
                return
            flushed_entries = [
                (prepared_entry.key, prepared_entry.entry)
                for prepared_entry in prepared.entries
            ]
            await self._enqueue_fallback_entries(flushed_entries)


def _create_prefix_buffer(
    prefix: Optional[str],
    spec: BufferSpec,
    flush_entries: Callable[[list[tuple[str, BufferedEntry | None]]], Awaitable[None]],
) -> _PrefixBuffer:
    if spec.policy == "boundflush":
        return _PrefixBoundFlushBuffer(prefix, spec, flush_entries)
    return _PrefixUnlimitedBuffer(prefix, spec, flush_entries)


class PrefixIntermediateBufferManager:
    def __init__(
        self,
        flush_entries: Callable[
            [list[tuple[str, BufferedEntry | None]]], Awaitable[None]
        ],
    ) -> None:
        self._buffers: dict[str, _PrefixBuffer] = {}
        self._global_buffers: dict[str, _PrefixBuffer] = {}
        self._flush_entries = flush_entries

    def has_buffer(self, prefix: str) -> bool:
        return self._normalize_prefix(prefix) in self._buffers

    def get_global_buffer_reference(
        self,
        name: str,
        *,
        provider: Optional[str],
        local_root: Optional[str] = None,
        policy: str = "unlimited",
        max_items: Optional[int] = None,
        max_bytes: Optional[int] = None,
        persist_delay_ms: Optional[int] = None,
    ) -> IntermediateBufferReference | None:
        spec = BufferSpec(
            provider=provider or "",
            local_root=local_root,
            policy=policy,
            max_items=max_items,
            max_bytes=max_bytes,
            persist_delay_ms=persist_delay_ms,
        )
        buffer = self._global_buffers.get(name)
        if buffer is None:
            if provider is None:
                return None
            buffer = _create_prefix_buffer(None, spec, self._flush_entries)
            self._global_buffers[name] = buffer
        elif provider is not None and not buffer.matches_spec(spec):
            raise ValueError(
                f"Intermediate global buffer {name} already exists with a different spec"
            )
        return IntermediateBufferReference(prefix=None, buffer=buffer)

    def get_buffer_reference(
        self,
        prefix: str,
        *,
        provider: Optional[str],
        local_root: Optional[str] = None,
        policy: str = "unlimited",
        max_items: Optional[int] = None,
        max_bytes: Optional[int] = None,
        persist_delay_ms: Optional[int] = None,
    ) -> IntermediateBufferReference | None:
        normalized_prefix = self._normalize_prefix(prefix)
        spec = BufferSpec(
            provider=provider or "",
            local_root=local_root,
            policy=policy,
            max_items=max_items,
            max_bytes=max_bytes,
            persist_delay_ms=persist_delay_ms,
        )
        buffer = self._buffers.get(normalized_prefix)
        if buffer is None:
            if provider is None:
                return None
            buffer = _create_prefix_buffer(normalized_prefix, spec, self._flush_entries)
            self._buffers[normalized_prefix] = buffer
        elif provider is not None and not buffer.matches_spec(spec):
            raise ValueError(
                f"Intermediate buffer prefix {normalized_prefix} already exists with a different spec"
            )
        return IntermediateBufferReference(prefix=normalized_prefix, buffer=buffer)

    async def put(
        self,
        key: str,
        entry: BufferedEntry,
        *,
        prefix: str,
        provider: Optional[str],
        local_root: Optional[str] = None,
        policy: str = "unlimited",
        max_items: Optional[int] = None,
        max_bytes: Optional[int] = None,
        persist_delay_ms: Optional[int] = None,
        reference: Optional[IntermediateBufferReference] = None,
    ) -> bool:
        if reference is not None:
            await reference.buffer.put(key, entry)
            return True

        reference = self.get_buffer_reference(
            prefix,
            provider=provider,
            local_root=local_root,
            policy=policy,
            max_items=max_items,
            max_bytes=max_bytes,
            persist_delay_ms=persist_delay_ms,
        )
        if reference is None:
            return False
        await reference.buffer.put(key, entry)
        return True

    async def get(self, key: str) -> Tuple[Optional[BufferedEntry], bool]:
        matched = self._find_buffer_for_key(key)
        if matched is None:
            return None, False
        _, buffer = matched
        return await buffer.get(key)

    async def exists(self, key: str) -> bool:
        matched = self._find_buffer_for_key(key)
        if matched is None:
            return False
        _, buffer = matched
        return await buffer.exists(key)

    async def delete(self, key: str) -> bool:
        matched = self._find_buffer_for_key(key)
        if matched is None:
            return False
        _, buffer = matched
        deleted = await buffer.delete(key)
        return deleted

    async def delete_prefix(self, prefix: str) -> bool:
        normalized_prefix = self._normalize_prefix(prefix)
        buffer = self._buffers.pop(normalized_prefix, None)
        if buffer is None:
            if len(self._global_buffers) == 1:
                _, global_buffer = self._global_buffers.popitem()
                global_buffer.close()
                return True
            return False
        buffer.close()
        return True

    def _find_buffer_for_key(self, key: str) -> tuple[str, _PrefixBuffer] | None:
        normalized_key = self._normalize_prefix(key)
        parent_index = normalized_key.rfind("/")
        if parent_index < 0:
            if len(self._global_buffers) == 1:
                name, buffer = next(iter(self._global_buffers.items()))
                return name, buffer
            return None
        candidate = normalized_key[:parent_index]
        matched_buffer = self._buffers.get(candidate)
        if matched_buffer is not None:
            return candidate, matched_buffer
        if len(self._global_buffers) == 1:
            name, global_buffer = next(iter(self._global_buffers.items()))
            return name, global_buffer
        return None

    def _drop_buffer(self, prefix: str, buffer: _PrefixBuffer) -> None:
        buffer.close()
        self._buffers.pop(prefix, None)

    def _normalize_prefix(self, prefix: str) -> str:
        normalized = prefix.rstrip("/")
        if not normalized:
            raise ValueError("Intermediate buffer prefix must not be empty")
        return normalized
