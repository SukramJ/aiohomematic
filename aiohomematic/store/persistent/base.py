# SPDX-License-Identifier: MIT
# Copyright (c) 2021-2026
"""
Base class for persistent caches using storage abstraction.

This module provides the foundation for all persistent caches. Instead of
handling file I/O directly, caches now delegate to StorageProtocol instances.

Key behaviors:
- Delegates file I/O to StorageProtocol
- Hash-based change detection for efficient saves
- Optional caching control via config
- Supports delayed saves for batching updates

Migration from old BasePersistentFile
-------------------------------------
The old implementation mixed cache logic with file operations. The new
BasePersistentCache separates concerns:

- Cache logic: Handled by BasePersistentCache and subclasses
- File operations: Delegated to StorageProtocol
- Factory creation: Via StorageFactoryProtocol
"""

from abc import ABC, abstractmethod
import asyncio
from datetime import datetime
import logging
from typing import TYPE_CHECKING, Any, Final

from slugify import slugify

from aiohomematic.const import FILE_NAME_TS_PATTERN, INIT_DATETIME, DataOperationResult
from aiohomematic.property_decorators import DelegatedProperty
from aiohomematic.support import hash_sha256

if TYPE_CHECKING:
    from aiohomematic.interfaces import ConfigProviderProtocol
    from aiohomematic.store.storage import StorageProtocol

_LOGGER: Final = logging.getLogger(__name__)


class BasePersistentCache(ABC):
    """
    Base class for persistent caches.

    This abstract class provides common functionality for caches that need
    to persist their data. Subclasses define the cache structure and logic,
    while actual storage operations are delegated to a StorageProtocol.

    Key differences from old BasePersistentFile:
        - No direct file I/O - uses storage.save/load
        - No semaphore needed - storage handles synchronization
        - Hash-based change detection retained for efficiency
        - Simpler interface - only cache logic, no file path handling

    Subclasses must implement:
        - _create_empty_content(): Define initial data structure
        - _process_loaded_content(): Rebuild indexes after load

    Schema Versioning:
        - SCHEMA_VERSION: Subclasses override to define their schema version
        - _migrate_schema(): Subclasses override to implement migrations
    """

    # Subclasses override to define their schema version
    SCHEMA_VERSION: int = 1

    __slots__ = (
        "_config_provider",
        "_content",
        "_is_loaded",
        "_last_hash_saved",
        "_storage",
        "last_save_triggered",
    )

    def __init__(
        self,
        *,
        storage: StorageProtocol,
        config_provider: ConfigProviderProtocol,
    ) -> None:
        """
        Initialize the cache.

        Args:
            storage: Storage instance for persistence.
            config_provider: Provider for configuration access.

        """
        self._storage: Final = storage
        self._config_provider: Final = config_provider
        self._content: dict[str, Any] = self._create_empty_content()
        self._is_loaded: bool = False
        self._last_hash_saved: str = ""
        self.last_save_triggered: datetime = INIT_DATETIME

    storage_key: Final = DelegatedProperty[str](path="_storage.key")

    @property
    def _should_save(self) -> bool:
        """Determine if save operation should proceed."""
        self.last_save_triggered = datetime.now()
        use_caches = self._config_provider.config.use_caches
        # A central that stops before it has loaded its caches must not empty the files
        has_changes = self.has_unsaved_changes and (self._is_loaded or self._content != self._create_empty_content())
        _LOGGER.debug(
            "CACHE_SHOULD_SAVE: %s - use_caches=%s, has_unsaved_changes=%s, result=%s",
            self.storage_key,
            use_caches,
            has_changes,
            use_caches and has_changes,
        )
        return use_caches and has_changes

    @property
    def content_hash(self) -> str:
        """Return hash of current content."""
        return hash_sha256(value=self._content)

    @property
    def has_unsaved_changes(self) -> bool:
        """Return True if content changed since last save."""
        return self.content_hash != self._last_hash_saved

    async def clear(self) -> None:
        """Remove storage and clear content."""
        try:
            await self._storage.remove()
        except OSError:
            # The next save replaces the file. An unusable file must not prevent the start.
            _LOGGER.exception("CACHE: Failed to remove %s", self.storage_key)  # i18n-log: ignore
        self._clear_content()

    async def flush(self) -> None:
        """Flush any pending delayed saves immediately."""
        await self._storage.flush()

    async def load(self) -> DataOperationResult:
        """
        Load content from storage.

        After loading, calls _process_loaded_content to rebuild any
        derived structures or indexes. If the loaded schema version is
        newer than the current SCHEMA_VERSION, or older without a migration,
        VERSION_MISMATCH is returned to signal that the cache should be rebuilt.

        Stored data that cannot be processed is a failed load, never an exception:
        the content is empty then and LOAD_FAIL is returned.

        Returns:
            DataOperationResult indicating success/skip/failure/version_mismatch.

        """
        result = await self._load()
        # Not before: a cancelled load knows nothing about the file, and a save must not replace it
        self._is_loaded = True
        return result

    async def save(self) -> DataOperationResult:
        """
        Save content to storage if changed.

        Only saves if caching is enabled and content has changed since last save.
        Adds _schema_version to saved data for migration support.

        Returns:
            DataOperationResult indicating success/skip/failure.

        """
        if not self._should_save:
            _LOGGER.debug("CACHE_SAVE: Skipping save for %s (no changes or caching disabled)", self.storage_key)
            return DataOperationResult.NO_SAVE

        # Add schema version before saving
        save_data = {"_schema_version": self.SCHEMA_VERSION, **self._content}
        # Taken before the write: the content may change while the file is written, and that
        # change still has to be saved.
        saved_hash = self.content_hash

        try:
            _LOGGER.debug(
                "CACHE_SAVE: Saving %s to storage (content keys: %s, sizes: %s)",
                self.storage_key,
                list(self._content.keys()),
                {k: len(v) if isinstance(v, (list, dict)) else "?" for k, v in self._content.items()},
            )
            await self._storage.save(data=save_data)
            self._last_hash_saved = saved_hash
            _LOGGER.debug("CACHE_SAVE: Successfully saved %s", self.storage_key)
        except Exception:
            _LOGGER.exception("CACHE: Failed to save %s", self.storage_key)  # i18n-log: ignore
            return DataOperationResult.SAVE_FAIL
        else:
            return DataOperationResult.SAVE_SUCCESS

    async def save_delayed(self, *, delay: float = 1.0) -> None:
        """
        Schedule a delayed save.

        Multiple calls within the delay period will reset the timer.
        Useful for batching rapid updates.

        Args:
            delay: Delay in seconds before saving (default: 1.0).

        """
        if not self._config_provider.config.use_caches:
            return

        await self._storage.delay_save(
            data_func=lambda: {"_schema_version": self.SCHEMA_VERSION, **self._content},
            delay=delay,
        )

    def _clear_content(self) -> None:
        """Clear the in-memory content. Subclasses extend this to clear their indexes."""
        self._content.clear()
        self._content.update(self._create_empty_content())
        self._last_hash_saved = ""

    @abstractmethod
    def _create_empty_content(self) -> dict[str, Any]:
        """
        Create empty content structure.

        Subclasses override to define their data structure.

        Returns:
            Empty dict structure for this cache type.

        """

    async def _load(self) -> DataOperationResult:
        """Read the file and take its content over."""
        _LOGGER.debug("CACHE_LOAD: Starting load for %s", self.storage_key)
        try:
            data = await self._storage.load()
        except Exception:
            _LOGGER.exception("CACHE: Failed to load %s", self.storage_key)  # i18n-log: ignore
            return DataOperationResult.LOAD_FAIL

        if data is None:
            _LOGGER.debug("CACHE_LOAD: No data found for %s", self.storage_key)
            return DataOperationResult.NO_LOAD

        try:
            return await self._load_data(data=data)
        except Exception:
            _LOGGER.exception("CACHE: Failed to process the content of %s", self.storage_key)  # i18n-log: ignore
            self._clear_content()
            return DataOperationResult.LOAD_FAIL

    async def _load_data(self, *, data: dict[str, Any]) -> DataOperationResult:
        """Check the version of the loaded data, migrate it if needed and take it over."""
        _LOGGER.debug("CACHE_LOAD: Loaded data for %s (keys: %s)", self.storage_key, list(data.keys()))

        # A file of a newer release, after a way back to this one: its format is not known here
        if (loaded_version := data.get("_schema_version", 1)) > self.SCHEMA_VERSION:
            _LOGGER.warning(  # i18n-log: ignore
                "CACHE_LOAD: %s was written by a newer release (schema %s, supported %s), discarding it",
                self.storage_key,
                loaded_version,
                self.SCHEMA_VERSION,
            )
            return DataOperationResult.VERSION_MISMATCH

        # Check schema version - if outdated, attempt migration before falling back to cache clear
        if loaded_version < self.SCHEMA_VERSION:
            _LOGGER.info(  # i18n-log: ignore
                "CACHE_LOAD: Schema outdated for %s (loaded=%s, current=%s), attempting migration",
                self.storage_key,
                loaded_version,
                self.SCHEMA_VERSION,
            )
            try:
                data = self._migrate_schema(data=data, from_version=loaded_version)
            except Exception:  # noqa: BLE001 - migration of user data may fail for any reason; fall back to cache clear
                _LOGGER.warning(  # i18n-log: ignore
                    "CACHE_LOAD: Migration failed for %s, clearing cache",
                    self.storage_key,
                )
                return DataOperationResult.VERSION_MISMATCH

        # Remove schema version before processing
        data.pop("_schema_version", None)

        # Hashing and normalizing a large cache is pure CPU work. Run it off the
        # event loop so the loop keeps serving I/O meanwhile.
        if (loaded_hash := await asyncio.to_thread(hash_sha256, value=data)) == self._last_hash_saved:
            return DataOperationResult.NO_LOAD
        prepared = await asyncio.to_thread(self._prepare_loaded_content, data=data)

        self._content.clear()
        self._content.update(data)
        self._process_loaded_content(data=prepared)
        self._last_hash_saved = loaded_hash
        return DataOperationResult.LOAD_SUCCESS

    def _migrate_schema(self, *, data: dict[str, Any], from_version: int) -> dict[str, Any]:
        """
        Migrate data from older schema version.

        Called by ``load()`` when the loaded schema version is older than
        ``SCHEMA_VERSION``. Subclasses override this to implement incremental
        migrations.

        The default implementation raises ``NotImplementedError`` so that
        subclasses without a migration path fall back to ``VERSION_MISMATCH``
        (coordinated cache clearing). Subclasses that implement migration
        should return the migrated data dict.

        On any exception, ``load()`` falls back to ``VERSION_MISMATCH``.

        Args:
            data: Raw data loaded from storage.
            from_version: Schema version of loaded data.

        Returns:
            Migrated data dict.

        Raises:
            NotImplementedError: When no migration is implemented (default).

        """
        raise NotImplementedError

    def _prepare_loaded_content(self, *, data: dict[str, Any]) -> dict[str, Any]:
        """
        Return the loaded data in the form _process_loaded_content expects.

        Runs in a worker thread: it must only read data and must not touch the
        instance state. Subclasses move CPU-heavy normalization here.

        Args:
            data: Raw data loaded from storage, without the schema version.

        """
        return data

    @abstractmethod
    def _process_loaded_content(self, *, data: dict[str, Any]) -> None:
        """
        Process data after loading from storage.

        Subclasses implement to rebuild internal indexes or derived structures.

        Args:
            data: Raw data loaded from storage.

        """


# Helper functions for path/name generation


def get_file_path(*, storage_directory: str, sub_directory: str) -> str:
    """Return the content path."""
    return f"{storage_directory}/{sub_directory}"


def get_file_name(*, central_name: str, file_name: str, ts: datetime | None = None) -> str:
    """Return the content file name."""
    fn = f"{slugify(central_name)}_{file_name}"
    if ts:
        fn += f"_{ts.strftime(FILE_NAME_TS_PATTERN)}"
    return f"{fn}.json"
