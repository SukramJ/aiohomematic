# SPDX-License-Identifier: MIT
# Copyright (c) 2021-2026
"""
Persistent store used to persist Homematic metadata between runs.

This package provides on-disk registries that complement the short-lived, in-memory
stores from aiohomematic.store.dynamic. The goal is to minimize expensive data
retrieval from the backend by storing stable metadata such as device and
paramset descriptions in JSON files inside a dedicated cache directory.

Package structure
-----------------
- base: BasePersistentFile abstract base class
- callback_id: CallbackIdStore for the ids used towards the backend
- device: DeviceDescriptionRegistry for device/channel metadata
- incident: IncidentStore for diagnostic incident snapshots
- paramset: ParamsetDescriptionRegistry for parameter descriptions
- session: SessionRecorder for RPC call/response recording

Key behaviors
-------------
- Saves only if caches are enabled and content has changed (hash comparison)
- Uses orjson for fast binary writes and json for reads
- Save/load/clear operations are synchronized via a semaphore

Public API
----------
- CallbackIdStore: Ids for the registration with the backend
- DeviceDescriptionRegistry: Device and channel description storage
- IncidentStore: Persistent diagnostic incident storage
- ParamsetDescriptionRegistry: Paramset description storage
- SessionRecorder: RPC session recording for testing
- cleanup_files: Clean up cache files for a central unit
"""

import asyncio
import logging
from typing import Final

from aiohomematic.async_support import loop_check
from aiohomematic.const import SUB_DIRECTORY_CACHE, SUB_DIRECTORY_SESSION
from aiohomematic.store.persistent.base import get_file_name, get_file_path
from aiohomematic.store.persistent.callback_id import CallbackIdStore
from aiohomematic.store.persistent.device import DeviceDescriptionRegistry
from aiohomematic.store.persistent.incident import IncidentStore
from aiohomematic.store.persistent.paramset import ParamsetDescriptionRegistry
from aiohomematic.store.persistent.session import SessionRecorder
from aiohomematic.support.file_ops import delete_file

_LOGGER: Final = logging.getLogger(__name__)

__all__ = [
    # Registries
    "CallbackIdStore",
    "DeviceDescriptionRegistry",
    "IncidentStore",
    "ParamsetDescriptionRegistry",
    "SessionRecorder",
    # Utilities
    "cleanup_files",
    "get_file_name",
    "get_file_path",
]


@loop_check
def cleanup_files(*, central_name: str, storage_directory: str) -> None:
    """Clean up the used files."""
    loop = asyncio.get_running_loop()
    cache_dir = get_file_path(storage_directory=storage_directory, sub_directory=SUB_DIRECTORY_CACHE)
    loop.run_in_executor(None, delete_file, cache_dir, f"{central_name}*.json".lower())  # type: ignore[unused-awaitable]  # fire-and-forget cleanup
    session_dir = get_file_path(storage_directory=storage_directory, sub_directory=SUB_DIRECTORY_SESSION)
    loop.run_in_executor(None, delete_file, session_dir, f"{central_name}*.json".lower())  # type: ignore[unused-awaitable]
