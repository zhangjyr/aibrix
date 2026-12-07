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

import hashlib
import uuid
from abc import ABC, abstractmethod
from contextvars import ContextVar
from dataclasses import dataclass, replace
from io import BytesIO, StringIO
from typing import AsyncIterator, Awaitable, BinaryIO, Callable, Optional, TextIO, Union

from aibrix import envs
from aibrix.storage.intermediate_buffer import (
    BufferedEntry,
    IntermediateBufferReference,
    PrefixIntermediateBufferManager,
)
from aibrix.storage.reader import Reader
from aibrix.storage.types import StorageListOrdering, StorageType
from aibrix.storage.utils import ObjectMetadata

# Internal multipart part flag: only parts carrying this marker may source their
# bytes from a caller-provided local callback instead of remote staged storage.
LOCAL_PART_PROVIDER_MARKER = "__aibrix_local_part__"
LOCAL_PART_PROVIDER_MARKER_VALUE = 1

# A replayed tombstone must reach the backend rather than stage another delete.
_PERSISTING_BUFFER_DELETE: ContextVar[tuple[int, str] | None] = ContextVar(
    "persisting_buffer_delete", default=None
)


@dataclass
class StorageConfig:
    """Configuration for storage implementations."""

    # Common configuration
    max_retries: int = 3
    timeout: int = 30

    # Upload/session configuration
    multipart_threshold: int = 5 * 1024 * 1024  # 5MB
    # Backend-specific total connection-pool sizing. Only S3 uses this today.
    max_concurrency: int = 100
    # Per-operation/session concurrency examples: staged-part prefetch fanout,
    # and multipart part fanout. This does not
    # impose a storage-wide total GET/PUT concurrency cap.
    max_session_concurrency: int = 10
    # Per-request multi-object delete batch size for backends such as S3/TOS.
    # Do not increase this value for S3/TOS, and do so if you know what you are doing.
    multi_object_delete_limit: int = 1000
    strict_multipart_min_part_size: Optional[bool] = None

    # Read configuration
    range_chunksize: int = 1024 * 1024  # 1MB for range reads
    readline_buffer_size: int = 8192  # 8KB buffer for readline
    list_ordering: Optional[StorageListOrdering] = None


@dataclass
class PutObjectOptions:
    """Options for put_object operations with advanced features."""

    # TTL support
    ttl_seconds: Optional[int] = None
    ttl_milliseconds: Optional[int] = None

    # Conditional operations
    set_if_not_exists: bool = False  # Like Redis NX
    set_if_exists: bool = False  # Like Redis XX

    # Optional intermediate buffering.
    buffer_scope: Optional[str] = None
    buffer_name: Optional[str] = None
    buffer_prefix: Optional[str] = None
    buffer_reference: Optional[IntermediateBufferReference] = None
    buffer_provider: Optional[str] = None
    buffer_local_path: Optional[str] = None
    buffer_policy: Optional[str] = None
    buffer_max_items: Optional[int] = None
    buffer_max_bytes: Optional[int] = None
    buffer_persist_delay_ms: Optional[int] = None

    # Optional storage-specific write optimization hint.
    pipeline_write: bool = False

    def __post_init__(self):
        """Validate options."""
        if self.set_if_not_exists and self.set_if_exists:
            raise ValueError("Cannot specify both set_if_not_exists and set_if_exists")

        if self.ttl_seconds is not None and self.ttl_milliseconds is not None:
            raise ValueError("Cannot specify both ttl_seconds and ttl_milliseconds")

        if self.buffer_provider is not None:
            self.buffer_provider = self.buffer_provider.strip().lower()
            if self.buffer_provider not in {"memory", "local"}:
                raise ValueError(
                    "Intermediate buffer provider must be either 'memory' or 'local'"
                )

        if self.buffer_reference is not None and self.buffer_prefix is None:
            self.buffer_prefix = self.buffer_reference.prefix

        if self.buffer_scope is not None:
            self.buffer_scope = self.buffer_scope.strip().lower()
            if self.buffer_scope not in {"prefix", "global"}:
                raise ValueError(
                    "Intermediate buffer scope must be either 'prefix' or 'global'"
                )

        if self.buffer_prefix is not None:
            self.buffer_prefix = self.buffer_prefix.rstrip("/")
            if self.buffer_scope is None:
                self.buffer_scope = "prefix"
        elif self.buffer_name is not None and self.buffer_scope is None:
            self.buffer_scope = "global"

        if self.buffer_scope == "prefix":
            if self.buffer_prefix is None:
                raise ValueError(
                    "Prefix intermediate buffer options require buffer_prefix to be set"
                )
        elif self.buffer_scope == "global":
            if self.buffer_reference is None and self.buffer_name is None:
                raise ValueError(
                    "Global intermediate buffer options require buffer_name or buffer_reference"
                )
        elif self.buffer_provider is not None or self.buffer_local_path is not None:
            raise ValueError(
                "Intermediate buffer options require either prefix or global scope"
            )

        if self.buffer_prefix is not None and self.buffer_policy is None:
            self.buffer_policy = "unlimited"
        if self.buffer_scope == "global" and self.buffer_policy is None:
            self.buffer_policy = "unlimited"

        if self.buffer_policy is not None:
            self.buffer_policy = self.buffer_policy.strip().lower()
            if self.buffer_policy == "bound":
                self.buffer_policy = "boundflush"
            if self.buffer_policy not in {"unlimited", "boundflush"}:
                raise ValueError(
                    "Intermediate buffer policy must be either 'unlimited', 'bound', or 'boundflush'"
                )

        if self.buffer_policy == "boundflush":
            if self.buffer_max_items is None and self.buffer_max_bytes is None:
                raise ValueError(
                    "Boundflush buffers require buffer_max_items or buffer_max_bytes"
                )
            if self.buffer_max_items is not None and self.buffer_max_items <= 0:
                raise ValueError("buffer_max_items must be greater than 0")
            if self.buffer_max_bytes is not None and self.buffer_max_bytes <= 0:
                raise ValueError("buffer_max_bytes must be greater than 0")
            if (
                self.buffer_persist_delay_ms is not None
                and self.buffer_persist_delay_ms < 0
            ):
                raise ValueError("buffer_persist_delay_ms must be non-negative")


class PutObjectOptionsBuilder:
    """Helper class to construct PutObjectOptions."""

    def __init__(self):
        self._options = PutObjectOptions()

    def ttl_seconds(self, seconds: int) -> "PutObjectOptionsBuilder":
        """Set TTL in seconds."""
        self._options.ttl_seconds = seconds
        return self

    def ttl_milliseconds(self, milliseconds: int) -> "PutObjectOptionsBuilder":
        """Set TTL in milliseconds."""
        self._options.ttl_milliseconds = milliseconds
        return self

    def if_not_exists(self) -> "PutObjectOptionsBuilder":
        """Only set if key doesn't exist (like Redis NX)."""
        self._options.set_if_not_exists = True
        return self

    def if_exists(self) -> "PutObjectOptionsBuilder":
        """Only set if key exists (like Redis XX)."""
        self._options.set_if_exists = True
        return self

    def buffer(
        self,
        prefix: str,
        provider: Optional[str] = None,
        *,
        local_path: Optional[str] = None,
    ) -> "PutObjectOptionsBuilder":
        """Route matching puts through an intermediate buffer."""
        self._options.buffer_prefix = prefix
        self._options.buffer_provider = provider
        self._options.buffer_local_path = local_path
        self._options.buffer_scope = "prefix"
        return self

    def global_buffer(
        self,
        name: str,
        provider: Optional[str] = None,
        *,
        local_path: Optional[str] = None,
    ) -> "PutObjectOptionsBuilder":
        """Route puts through a storage-owned global intermediate buffer."""
        self._options.buffer_name = name
        self._options.buffer_provider = provider
        self._options.buffer_local_path = local_path
        self._options.buffer_scope = "global"
        return self

    def buffer_instance(
        self, reference: IntermediateBufferReference
    ) -> "PutObjectOptionsBuilder":
        """Route puts through an existing storage-owned intermediate buffer."""
        self._options.buffer_reference = reference
        self._options.buffer_scope = "global" if reference.prefix is None else "prefix"
        self._options.buffer_prefix = reference.prefix
        return self

    def boundflush(
        self,
        *,
        max_items: Optional[int] = None,
        max_bytes: Optional[int] = None,
        persist_delay_ms: Optional[int] = None,
    ) -> "PutObjectOptionsBuilder":
        """Configure a bounded buffer that flushes on capacity or delay."""
        self._options.buffer_policy = "boundflush"
        self._options.buffer_max_items = max_items
        self._options.buffer_max_bytes = max_bytes
        self._options.buffer_persist_delay_ms = persist_delay_ms
        return self

    def pipeline_write(self) -> "PutObjectOptionsBuilder":
        """Hint that the backend may use a write pipeline optimization."""
        self._options.pipeline_write = True
        return self

    def build(self) -> PutObjectOptions:
        """Build the options object."""
        return replace(self._options)


class BaseStorage(ABC):
    """Base class for all storage implementations.

    Provides S3-like interface with support for:
    - Raw file read/write operations
    - Multipart uploads for large files
    - Range gets for partial file reads
    - Readline functionality backed by range gets
    - Advanced put_object options (TTL, conditional operations)
    """

    def __init__(self, config: Optional[StorageConfig] = None):
        self.config = config or StorageConfig()
        self._intermediate_buffer = PrefixIntermediateBufferManager(
            self._persist_buffered_entries
        )
        selected_ordering = self.config.list_ordering
        if selected_ordering is not None and (
            selected_ordering not in self.get_supported_list_orderings()
        ):
            raise ValueError(
                f"List ordering {selected_ordering.value} is not supported by "
                f"{self.get_type().value} storage"
            )
        self._selected_list_ordering = selected_ordering

    @abstractmethod
    def get_type(self) -> StorageType:
        """Get the type of storage.

        Returns:
            Type of storage
        """
        pass

    def is_ttl_supported(self) -> bool:
        """Check if TTL (Time To Live) is supported.

        Returns:
            True if TTL is supported, False otherwise
        """
        return False

    def is_set_if_not_exists_supported(self) -> bool:
        """Check if conditional SET IF NOT EXISTS is supported.

        Returns:
            True if SET IF NOT EXISTS is supported, False otherwise
        """
        return False

    def is_set_if_exists_supported(self) -> bool:
        """Check if conditional SET IF EXISTS is supported.

        Returns:
            True if SET IF EXISTS is supported, False otherwise
        """
        return False

    @classmethod
    def get_supported_list_orderings(cls) -> tuple[StorageListOrdering, ...]:
        """Return the supported ordering contracts for ``list_objects`` results."""
        return (StorageListOrdering.LEXICOGRAPHIC_ASC,)

    def get_list_ordering(self) -> StorageListOrdering:
        """Return the currently active ordering contract for ``list_objects``."""
        return self._selected_list_ordering or self.get_supported_list_orderings()[0]

    async def _persist_buffered_entries(
        self, entries: list[tuple[str, BufferedEntry | None]]
    ) -> None:
        for key, entry in entries:
            if entry is None:
                token = _PERSISTING_BUFFER_DELETE.set((id(self), key))
                try:
                    await self.delete_object(key)
                finally:
                    _PERSISTING_BUFFER_DELETE.reset(token)
                continue
            await self.put_object(
                key,
                entry.data,
                content_type=entry.content_type,
                metadata=entry.metadata,
            )

    def get_buffer_reference(
        self,
        prefix: str,
        *,
        provider: Optional[str],
        local_path: Optional[str] = None,
        policy: str = "unlimited",
        max_items: Optional[int] = None,
        max_bytes: Optional[int] = None,
        persist_delay_ms: Optional[int] = None,
    ) -> IntermediateBufferReference | None:
        return self._intermediate_buffer.get_buffer_reference(
            prefix,
            provider=provider,
            local_root=local_path,
            policy=policy,
            max_items=max_items,
            max_bytes=max_bytes,
            persist_delay_ms=persist_delay_ms,
        )

    def get_global_buffer_reference(
        self,
        name: str,
        *,
        provider: Optional[str],
        local_path: Optional[str] = None,
        policy: str = "unlimited",
        max_items: Optional[int] = None,
        max_bytes: Optional[int] = None,
        persist_delay_ms: Optional[int] = None,
    ) -> IntermediateBufferReference | None:
        return self._intermediate_buffer.get_global_buffer_reference(
            name,
            provider=provider,
            local_root=local_path,
            policy=policy,
            max_items=max_items,
            max_bytes=max_bytes,
            persist_delay_ms=persist_delay_ms,
        )

    @abstractmethod
    async def put_object(
        self,
        key: str,
        data: Union[bytes, str, BinaryIO, TextIO, Reader],
        content_type: Optional[str] = None,
        metadata: Optional[dict[str, str]] = None,
        options: Optional[PutObjectOptions] = None,
    ) -> bool:
        """Put an object to storage.

        Args:
            key: Object key/path
            data: Data to write (bytes, string, or file-like object)
            content_type: MIME type of the content
            metadata: Additional metadata to store with object
            options: Advanced options for put operation

        Returns:
            True if object was stored, False if conditional operation failed

        Raises:
            ValueError: If unsupported options are specified
        """
        pass

    # [TODO][NOW] Should return Reader object
    @abstractmethod
    async def get_object(
        self,
        key: str,
        range_start: Optional[int] = None,
        range_end: Optional[int] = None,
    ) -> bytes:
        """Get an object from storage.

        Args:
            key: Object key/path
            range_start: Start byte position for range get
            range_end: End byte position for range get (inclusive)

        Returns:
            Object data as bytes
        """
        pass

    @abstractmethod
    async def delete_object(self, key: str) -> None:
        """Delete an object from storage.

        Args:
            key: Object key/path
        """
        pass

    async def delete_objects(self, keys: list[str]) -> None:
        """Delete multiple objects from storage.

        Backends may override this to use a native batch-delete API. The default
        implementation preserves compatibility by deleting sequentially.

        Args:
            keys: Object keys/paths to delete
        """
        for key in keys:
            await self.delete_object(key)

    @abstractmethod
    async def list_objects(
        self,
        prefix: str = "",
        delimiter: Optional[str] = None,
        limit: Optional[int] = None,
        continuation_token: Optional[str] = None,
        after_key: Optional[str] = None,
    ) -> tuple[list[str], Optional[str]]:
        """List objects with given prefix using token-based pagination.

        Args:
            prefix: Key prefix to filter objects
            delimiter: Delimiter for hierarchical listing
            limit: Maximum number of objects to request in one page. ``None`` means
                no caller-specified page size; it does not mean an unlimited
                listing. Backends may still apply their default or maximum page
                size and return a continuation token.
            continuation_token: Token to continue from previous pagination call
            after_key: Key from the previous page to translate into a backend
                continuation position when continuation_token is not provided

        Returns:
            Tuple of (object_keys, next_continuation_token)
            - object_keys: List of object keys
            - next_continuation_token: Token for next page (None if no more pages)
        """
        pass

    @abstractmethod
    async def object_exists(self, key: str) -> bool:
        """Check if object exists.

        Args:
            key: Object key/path

        Returns:
            True if object exists, False otherwise
        """
        pass

    @abstractmethod
    async def get_object_size(self, key: str) -> int:
        """Get object size in bytes.

        Args:
            key: Object key/path

        Returns:
            Object size in bytes
        """
        pass

    @abstractmethod
    async def head_object(self, key: str) -> ObjectMetadata:
        """Get object metadata without downloading the object content.

        Args:
            key: Object key/path

        Returns:
            Object metadata with normalized fields

        Raises:
            FileNotFoundError: If object does not exist
        """
        pass

    def is_native_multipart_supported(self) -> bool:
        """Check if native multipart upload is supported.

        Returns:
            True if native multipart upload is supported, False otherwise
        """
        return False

    @abstractmethod
    async def _native_create_multipart_upload(
        self,
        key: str,
        content_type: Optional[str] = None,
        metadata: Optional[dict[str, str]] = None,
    ) -> str:
        """Create a multipart upload session.

        Args:
            key: Object key/path
            content_type: MIME type of the content
            metadata: Additional metadata to store with object

        Returns:
            Upload ID for the multipart upload session
        """
        pass

    @abstractmethod
    async def _native_upload_part(
        self,
        key: str,
        upload_id: str,
        part_number: int,
        data: Union[str, bytes, BinaryIO, TextIO, Reader],
    ) -> str:
        """Upload a part in a multipart upload.

        Args:
            key: Object key/path
            upload_id: Upload ID from create_multipart_upload
            part_number: Part number (1-based)
            data: Part data

        Returns:
            ETag for the uploaded part
        """
        pass

    @abstractmethod
    async def _native_complete_multipart_upload(
        self,
        key: str,
        upload_id: str,
        parts: list[dict[str, Union[str, int]]],
    ) -> None:
        """Complete a multipart upload.

        Args:
            key: Object key/path
            upload_id: Upload ID from create_multipart_upload
            parts: List of parts with 'part_number' and 'etag' keys
        """
        pass

    @abstractmethod
    async def _native_abort_multipart_upload(
        self,
        key: str,
        upload_id: str,
    ) -> None:
        """Abort a multipart upload.

        Args:
            key: Object key/path
            upload_id: Upload ID from create_multipart_upload
        """
        pass

    def _validate_put_options(self, options: Optional[PutObjectOptions]) -> None:
        """Validate put_object options against backend capabilities.

        Args:
            options: Options to validate

        Raises:
            ValueError: If unsupported options are specified
        """
        if options is None:
            return

        if options.ttl_seconds is not None or options.ttl_milliseconds is not None:
            if not self.is_ttl_supported():
                raise ValueError(
                    f"TTL not supported by {self.get_type().value} storage"
                )

        if options.set_if_not_exists and not self.is_set_if_not_exists_supported():
            raise ValueError(
                f"SET IF NOT EXISTS not supported by {self.get_type().value} storage"
            )

        if options.set_if_exists and not self.is_set_if_exists_supported():
            raise ValueError(
                f"SET IF EXISTS not supported by {self.get_type().value} storage"
            )

    async def _maybe_put_buffered_object(
        self,
        key: str,
        data: Union[bytes, str, BinaryIO, TextIO, Reader],
        content_type: Optional[str],
        metadata: Optional[dict[str, str]],
        options: Optional[PutObjectOptions],
    ) -> bool:
        """Stage an opted-in write without replacing the backend's public API.

        Existing references admit bytes/text before conversion and entry
        construction. Stream inputs retain the Reader-based staging path.
        Options are read-only here and can be reused across concurrent writes.
        """
        if options is None:
            return False
        if options.buffer_reference is None and options.buffer_prefix is None:
            return False
        if options.buffer_reference is not None and isinstance(data, (bytes, str)):
            await options.buffer_reference.buffer.put_data(
                key, data, content_type, metadata
            )
            return True
        part_data = self._wrap_data(data).read_all()
        return await self._intermediate_buffer.put(
            key,
            BufferedEntry(
                data=part_data,
                content_type=content_type,
                metadata=metadata,
            ),
            prefix=options.buffer_prefix or "",
            provider=options.buffer_provider,
            local_root=options.buffer_local_path,
            policy=options.buffer_policy or "unlimited",
            max_items=options.buffer_max_items,
            max_bytes=options.buffer_max_bytes,
            persist_delay_ms=options.buffer_persist_delay_ms,
            reference=options.buffer_reference,
        )

    async def _get_buffered_object(
        self,
        key: str,
        range_start: Optional[int] = None,
        range_end: Optional[int] = None,
    ) -> bytes | None:
        entry, has_pending_operation = await self._intermediate_buffer.get(key)
        if not has_pending_operation:
            return None
        if entry is None:
            raise FileNotFoundError(f"Object has a pending delete: {key}")
        data = entry.data
        if range_start is None:
            return data if range_end is None else data[: range_end + 1]
        if range_end is None:
            return data[range_start:]
        return data[range_start : range_end + 1]

    async def _buffered_object_exists(self, key: str) -> bool | None:
        entry, has_pending_operation = await self._intermediate_buffer.get(key)
        if not has_pending_operation:
            return None
        return entry is not None

    async def _get_buffered_object_size(self, key: str) -> int | None:
        entry, has_pending_operation = await self._intermediate_buffer.get(key)
        if has_pending_operation and entry is None:
            raise FileNotFoundError(f"Object has a pending delete: {key}")
        return None if entry is None else len(entry.data)

    async def _delete_buffered_object(self, key: str) -> bool:
        if _PERSISTING_BUFFER_DELETE.get() == (id(self), key):
            return False
        return await self._intermediate_buffer.delete(key)

    async def _delete_buffered_prefix(self, prefix: str) -> bool:
        return await self._intermediate_buffer.delete_prefix(prefix)

    def _multipart_buffer_prefix(self, upload_id: str) -> str:
        return self._multipart_upload_key(upload_id, "").rstrip("/")

    def _multipart_buffer_options(self, upload_id: str) -> Optional[PutObjectOptions]:
        prefix = self._multipart_buffer_prefix(upload_id)
        if self._intermediate_buffer.has_buffer(prefix):
            return PutObjectOptions(buffer_prefix=prefix)
        provider = envs.BATCH_MULTIPART_BUFFER_PROVIDER
        if provider not in {"memory", "local"}:
            return None
        local_path = (
            envs.BATCH_MULTIPART_BUFFER_LOCAL_PATH if provider == "local" else None
        )
        return PutObjectOptions(
            buffer_prefix=prefix,
            buffer_provider=provider,
            buffer_local_path=local_path,
            buffer_policy="unlimited",
        )

    async def multipart_upload(
        self,
        key: str,
        data: Union[str, bytes, BinaryIO, TextIO, Reader],
        content_type: Optional[str] = None,
        metadata: Optional[dict[str, str]] = None,
        byline: int = 0,
        bysize: int = 0,
        parts: int = 1,
    ) -> None:
        """Upload large object using multipart upload.

        This is a default implementation using the S3-like multipart APIs.

        Args:
            key: Object key/path
            data: File-like object to upload
            content_type: MIME type of the content
            metadata: Additional metadata to store with object
            byline: Upload parts by line(s) - number of lines per part (priority 1)
            bysize: Upload parts by chunk size in bytes (priority 2)
            parts: Automatically determine chunk size by number of parts (priority 3)

        Note: Priority order is byline > bysize > parts. Only one strategy is used.
        """
        if byline <= 0 and bysize <= 0 and parts <= 1:
            await self.put_object(key, data, content_type, metadata)
            return

        upload_parts: list[dict[str, Union[str, int]]] = []
        small_parts = False
        upload_id: Optional[str] = None

        reader = self._wrap_data(data)

        try:
            # Priority 1: Upload by lines
            if byline > 0:
                small_parts = True
                upload_id = await self.create_multipart_upload(
                    key, content_type, metadata, small_parts=True
                )
                await self._upload_by_lines(
                    reader, key, upload_id, byline, upload_parts
                )
                await self.complete_multipart_upload(key, upload_id, upload_parts)
                return

            # Priority 3: Upload by parts (auto-determine chunk size)
            if bysize <= 0 and parts > 1:
                bysize = self.config.multipart_threshold
                try:
                    file_size = reader.get_size()
                    bysize = file_size // parts
                except Exception:
                    # Use default multipart_threshold
                    pass

            # Priority 2: Upload by size
            if bysize >= self.config.multipart_threshold:
                upload_id = await self.create_multipart_upload(
                    key, content_type, metadata
                )
                await self._upload_by_size(reader, key, upload_id, bysize, upload_parts)
                await self._native_complete_multipart_upload(
                    key, upload_id, upload_parts
                )
            else:
                small_parts = True
                upload_id = await self.create_multipart_upload(
                    key, content_type, metadata, small_parts=True
                )
                await self._upload_by_size(reader, key, upload_id, bysize, upload_parts)
                await self.complete_multipart_upload(key, upload_id, upload_parts)

        except Exception:
            if upload_id is None:
                # Preserve the original error if creating the upload failed.
                raise
            if small_parts:
                # Abort small parts upload on error
                await self.abort_multipart_upload(key, upload_id)
            else:
                # Abort upload on error
                await self._native_abort_multipart_upload(key, upload_id)
            raise

    async def create_multipart_upload(
        self,
        key: str,
        content_type: Optional[str] = None,
        metadata: Optional[dict[str, str]] = None,
        small_parts: bool = False,
    ) -> str:
        """Default implementation for multipart upload creation.

        If small_parts is specified, creates a unique upload ID and stores upload metadata as a special object.
        Suitable for S3/TOS backends that don't have native multipart support for small files.

        Args:
            key: Object key/path
            content_type: MIME type of the content
            metadata: Additional metadata to store with object
            small_part: Use implementation for small parts

        Returns:
            Upload ID for the multipart upload session
        """
        if not small_parts and self.is_native_multipart_supported():
            return await self._native_create_multipart_upload(
                key, content_type, metadata
            )

        upload_id = str(uuid.uuid4())

        # Store upload metadata as a special object
        from datetime import datetime

        upload_metadata = {
            "key": key,
            "content_type": content_type,
            "metadata": metadata or {},
            "parts": {},
            "created_at": datetime.now().isoformat(),
        }

        buffer_options = (
            self._multipart_buffer_options(upload_id) if small_parts else None
        )

        await self.put_object(
            self._multipart_upload_key(upload_id),
            str(upload_metadata).encode("utf-8"),
            content_type="application/json",
            options=buffer_options,
        )
        return upload_id

    async def upload_part(
        self,
        key: str,
        upload_id: str,
        part_number: int,
        data: Union[str, bytes, BinaryIO, TextIO, Reader],
    ) -> str:
        """Default implementation for uploading a part.

        Stores each part as an individual object for later aggregation.
        Suitable for S3/TOS backends that don't have native multipart support for small files.

        Args:
            key: Object key/path
            upload_id: Upload ID from create_multipart_upload
            part_number: Part number (1-based)
            data: Part data

        Returns:
            ETag for the uploaded part
        """
        buffer_prefix = self._multipart_buffer_prefix(upload_id)
        buffered_upload_active = self._intermediate_buffer.has_buffer(buffer_prefix)

        # Use native_upload_part if metadata object doesn't exist
        if (
            self.is_native_multipart_supported()
            and not buffered_upload_active
            and not await self.object_exists(self._multipart_upload_key(upload_id))
        ):
            return await self._native_upload_part(key, upload_id, part_number, data)

        part_data = self._wrap_data(data).read_all()
        buffer_options = self._multipart_buffer_options(upload_id)

        # Store part as individual object
        await self.put_object(
            self._multipart_upload_part_key(upload_id, part_number),
            part_data,
            content_type="application/octet-stream",
            options=buffer_options,
        )

        # Calculate ETag (MD5 hash)
        etag = hashlib.md5(part_data).hexdigest()

        return etag

    async def complete_multipart_upload(
        self,
        key: str,
        upload_id: str,
        parts: list[dict[str, Union[str, int]]],
        *,
        tolerate_part_get_error: bool = False,
        local_part_provider: Callable[
            [dict[str, Union[str, int]]], Awaitable[bytes | str | None]
        ]
        | None = None,
    ) -> list[dict[str, Union[str, int]]]:
        _ = (key, upload_id, parts, tolerate_part_get_error, local_part_provider)
        raise NotImplementedError(
            "BaseStorage.complete_multipart_upload() must not be called; "
            "use BaseStorage2-backed storage implementations instead."
        )

    async def _collect_multipart_upload_objects(
        self, prefix: str, objects: list[str]
    ) -> None:
        """Collect before deleting so offset-based pagination stays stable."""
        continuation_token = None
        while True:
            page, next_token = await self.list_objects(
                prefix, continuation_token=continuation_token
            )
            objects.extend(page)
            if not next_token or next_token == continuation_token:
                return
            continuation_token = next_token

    async def abort_multipart_upload(
        self,
        key: str,
        upload_id: str,
    ) -> None:
        """Default implementation for aborting multipart upload.

        Cleans up all part objects and metadata for the upload.
        Suitable for S3/TOS backends that don't have native multipart support for small files.

        Args:
            key: Object key/path
            upload_id: Upload ID from create_multipart_upload
        """
        buffered_upload = await self._delete_buffered_prefix(
            self._multipart_buffer_prefix(upload_id)
        )
        # List and delete all objects related to this upload
        prefix = self._multipart_upload_key(upload_id, "")
        no_multipart_data = True
        objects_to_delete: list[str] = []
        try:
            await self._collect_multipart_upload_objects(prefix, objects_to_delete)
        except Exception:
            # If listing fails, try to delete known objects
            try:
                await self.delete_object(self._multipart_upload_key(upload_id))
                no_multipart_data = False
            except Exception:
                pass

        # Delete all related objects, including keys collected before a listing failure
        for obj_key in objects_to_delete:
            try:
                no_multipart_data = False
                await self.delete_object(obj_key)
            except Exception:
                # Continue deletion even if some objects fail
                pass

        # Last attempt, nothing we can do for small parts
        if (
            no_multipart_data
            and self.is_native_multipart_supported()
            and not buffered_upload
        ):
            await self._native_abort_multipart_upload(key, upload_id)

    async def _upload_by_lines(
        self,
        reader: Reader,
        key: str,
        upload_id: str,
        lines_per_part: int,
        parts: list[dict[str, Union[str, int]]],
    ) -> None:
        """Upload parts by number of lines per part."""
        from io import BytesIO

        part_number = 1
        line_count = 0

        # Reset data to beginning if possible
        if hasattr(reader, "seek"):
            reader.seek(0)

        # Create appropriate buffer for accumulating lines
        current_buffer = BytesIO()

        for line in reader.iter_lines():
            # Write line to buffer
            current_buffer.write(line)  # type: ignore
            line_count += 1

            if line_count >= lines_per_part:
                # Create TextIO/BinaryIO object for upload_part
                current_buffer.seek(0)  # Reset to beginning for reading

                etag = await self.upload_part(
                    key, upload_id, part_number, current_buffer
                )
                parts.append(
                    {
                        "part_number": part_number,
                        "etag": etag,
                    }
                )

                # Reset for next part
                current_buffer = BytesIO()

                line_count = 0
                part_number += 1

        # Upload remaining lines if any
        if line_count > 0:
            current_buffer.seek(0)  # Reset to beginning for reading

            etag = await self.upload_part(key, upload_id, part_number, current_buffer)
            parts.append(
                {
                    "part_number": part_number,
                    "etag": etag,
                }
            )

    async def _upload_by_size(
        self,
        reader: Reader,
        key: str,
        upload_id: str,
        chunk_size: int,
        parts: list[dict[str, Union[str, int]]],
    ) -> None:
        """Upload parts by specified chunk size in bytes."""
        part_number = 1

        while True:
            raw_chunk = reader.read(chunk_size)
            if not raw_chunk:
                break

            if chunk_size >= self.config.multipart_threshold:
                etag = await self._native_upload_part(
                    key, upload_id, part_number, raw_chunk
                )
            else:
                etag = await self.upload_part(key, upload_id, part_number, raw_chunk)

            parts.append(
                {
                    "part_number": part_number,
                    "etag": etag,
                }
            )
            part_number += 1

    async def readline_iter(self, key: str, start_line: int = 0) -> AsyncIterator[str]:
        """Iterator that reads lines from an object using range gets.

        This provides memory-efficient line-by-line reading of large files
        by using range requests to read chunks and yielding complete lines.
        Storage implementations can override this for native readline support.

        Args:
            key: Object key/path

        Yields:
            Lines from the file
        """
        try:
            file_size = await self.get_object_size(key)
        except Exception:
            return

        if file_size == 0:
            return

        buffer = b""
        offset = 0
        current_line = -1

        while offset < file_size:
            # Read a chunk
            chunk_end = min(offset + self.config.range_chunksize - 1, file_size - 1)
            chunk = await self.get_object(key, offset, chunk_end)

            if not chunk:
                break

            buffer += chunk
            offset = chunk_end + 1

            # Extract complete lines from buffer
            while b"\n" in buffer:
                line, buffer = buffer.split(b"\n", 1)
                current_line += 1
                if current_line >= start_line:
                    yield line.decode("utf-8") + "\n"

            # If we're at the end of file and there's remaining buffer, yield it
            if offset >= file_size and buffer:
                current_line += 1
                if current_line >= start_line:
                    yield buffer.decode("utf-8")
                break

    async def read_lines(
        self, key: str, start_line: int = 0, num_lines: Optional[int] = None
    ) -> list[str]:
        """Read specific lines from an object.

        Args:
            key: Object key/path
            start_line: Zero-based line number to start reading from
            num_lines: Number of lines to read (None for all remaining lines)

        Returns:
            List of lines
        """
        lines = []

        async for line in self.readline_iter(key, start_line):
            lines.append(line)
            if num_lines is not None and len(lines) >= num_lines:
                break

        return lines

    async def copy_object(self, source_key: str, dest_key: str) -> None:
        """Copy an object within storage.

        Default implementation downloads and re-uploads the object.
        Storage implementations can override this for native copy support.

        Args:
            source_key: Source object key/path
            dest_key: Destination object key/path
        """
        data = await self.get_object(source_key)
        await self.put_object(dest_key, data)

    def _multipart_upload_key(self, upload_id: str, subkey: str = "metadata") -> str:
        """Return the key for multipart upload metadata. For small parts multipart upload only."""
        return f".multipart/{upload_id}/{subkey}"

    def _multipart_upload_part_key(self, upload_id: str, part_number: int) -> str:
        """Return the key for a staged multipart part object."""
        return self._multipart_upload_key(upload_id, f"part_{part_number:05d}")

    def _wrap_data(self, data: Union[bytes, str, BinaryIO, TextIO, Reader]) -> Reader:
        """Wrap data in Reader if necessary."""
        # Wrap non-Reader objects in Reader for consistent handling
        if isinstance(data, str):
            return Reader(StringIO(data))
        elif isinstance(data, bytes):
            return Reader(BytesIO(data))
        elif not isinstance(data, Reader):
            # Assume it's a file-like object (BinaryIO, TextIO, etc.)
            return Reader(data)

        return data
