# SPDX-License-Identifier: MIT
# Copyright (c) 2021-2026
"""The stored files after an interrupted, refused or foreign write."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import threading
import time
from typing import Any, cast
from unittest.mock import patch

import pytest

from aiohomematic.async_support import Looper
from aiohomematic.central.coordinators import CacheCoordinator
from aiohomematic.const import (
    FILE_CALLBACK_ID,
    FILE_DEVICES,
    FILE_INCIDENTS,
    FILE_PARAMSETS,
    SUB_DIRECTORY_CACHE,
    DataOperationResult,
)
from aiohomematic.store import IncidentSeverity, IncidentType, Storage
from aiohomematic.store.persistent import (
    CallbackIdStore,
    DeviceDescriptionRegistry,
    IncidentStore,
    ParamsetDescriptionRegistry,
)

from tests.test_central_cache_coordinator import _FakeCentral
from tests.test_store_files import _Central, _write_cache

_INTERFACE_ID = "ccu-BidCos-RF"

# pylint: disable=protected-access


def _description(*, address: str) -> Any:
    """Return a minimal description."""
    return {"ADDRESS": address, "TYPE": "HM-X", "CHILDREN": [], "PARAMSETS": ["MASTER"], "VERSION": 1}


def _cache_coordinator(*, tmp_path: Path) -> CacheCoordinator:
    """Return a coordinator with real stores, whose files start with the slug ccu."""
    central = cast(Any, _FakeCentral(tmp_dir=str(tmp_path)))
    storage_factory = _Central(tmp_path=tmp_path).storage_factory
    return CacheCoordinator(
        central_info=central,
        device_provider=central,
        client_provider=central,
        data_point_provider=central,
        event_bus_provider=central,
        primary_client_provider=central,
        config_provider=central,
        storage_factory=storage_factory,
        task_scheduler=central.looper,
        session_recorder_active=False,
    )


class TestNewerSchema:
    """A file of a newer release, after a way back to this one."""

    @pytest.mark.parametrize(
        ("registry_type", "key"),
        [
            (CallbackIdStore, FILE_CALLBACK_ID),
            (DeviceDescriptionRegistry, FILE_DEVICES),
            (IncidentStore, FILE_INCIDENTS),
            (ParamsetDescriptionRegistry, FILE_PARAMSETS),
        ],
    )
    async def test_file_is_discarded(self, registry_type: Any, key: str, tmp_path: Path) -> None:
        """The content is not taken over, its format is unknown."""
        _write_cache(tmp_path=tmp_path, key=key, content={"_schema_version": registry_type.SCHEMA_VERSION + 1, "x": []})
        registry = _Central(tmp_path=tmp_path).create_registry(registry_type=registry_type, key=key)
        assert await registry.load() == DataOperationResult.VERSION_MISMATCH
        assert not any(registry._content.values())

    async def test_one_newer_file_clears_both(self, tmp_path: Path) -> None:
        """Device and paramset descriptions are rebuilt together."""
        devices = _write_cache(tmp_path=tmp_path, key=FILE_DEVICES, content={"_schema_version": 99})
        paramsets = _write_cache(
            tmp_path=tmp_path,
            key=FILE_PARAMSETS,
            content={"_schema_version": ParamsetDescriptionRegistry.SCHEMA_VERSION},
        )
        assert await _cache_coordinator(tmp_path=tmp_path).load_all() is False
        assert not devices.exists()
        assert not paramsets.exists()


class TestUnusableFile:
    """A file that cannot be read, written or removed."""

    @pytest.mark.parametrize("content", [b"", b"\x00" * 512, b'{"_schema_version":2,"ccu-Bid'])
    async def test_content_after_a_power_cut(self, content: bytes, tmp_path: Path) -> None:
        """An empty or cut file is removed, and the next fetch fills it again."""
        path = _write_cache(tmp_path=tmp_path, key=FILE_DEVICES, content={})
        path.write_bytes(content)
        assert await _cache_coordinator(tmp_path=tmp_path).load_all() is False
        assert not path.exists()

    async def test_directory_cannot_be_created(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        """A delayed save that fails is logged, its task does not end with an exception."""
        (tmp_path / SUB_DIRECTORY_CACHE).write_text("a file where the directory should be")
        storage = Storage(
            key="ccu_x", base_directory=str(tmp_path), sub_directory=SUB_DIRECTORY_CACHE, task_scheduler=Looper()
        )
        await storage.delay_save(data_func=lambda: {"a": 1}, delay=60)
        await storage.flush()
        assert "Delayed save failed for ccu_x" in caplog.text

    async def test_file_cannot_be_removed(self, tmp_path: Path) -> None:
        """An unusable file that stays does not prevent the start."""
        (tmp_path / SUB_DIRECTORY_CACHE / f"ccu_{FILE_DEVICES}.json").mkdir(parents=True)
        coordinator = _cache_coordinator(tmp_path=tmp_path)
        assert await coordinator.load_all() is False
        assert not coordinator.device_descriptions.get_interface_ids()


class TestWrite:
    """Writing while something else happens."""

    async def test_change_during_a_save_is_saved_later(self, tmp_path: Path) -> None:
        """What is added while the file is written still counts as unsaved."""
        registry = _Central(tmp_path=tmp_path).create_registry(
            registry_type=DeviceDescriptionRegistry, key=FILE_DEVICES
        )
        registry.add_device(interface_id=_INTERFACE_ID, device_description=_description(address="A"))
        written, go_on = threading.Event(), threading.Event()
        save_sync = Storage._save_sync

        def slow_save(self: Storage, *, data: Any) -> None:
            save_sync(self, data=data)
            written.set()
            go_on.wait(5)

        with patch.object(Storage, "_save_sync", slow_save):
            save = asyncio.create_task(registry.save())
            await asyncio.to_thread(written.wait, 5)
            registry.add_device(interface_id=_INTERFACE_ID, device_description=_description(address="B"))
            go_on.set()
            await save
        assert registry.has_unsaved_changes
        assert await registry.save() == DataOperationResult.SAVE_SUCCESS
        stored = json.loads((tmp_path / SUB_DIRECTORY_CACHE / f"ccu_{FILE_DEVICES}.json").read_text())
        assert [description["ADDRESS"] for description in stored[_INTERFACE_ID]] == ["A", "B"]

    async def test_content_is_synced_before_the_rename(self, tmp_path: Path) -> None:
        """The new file is on the disk before it takes the place of the old one."""
        steps: list[str] = []
        replace, fsync = Path.replace, os.fsync

        def record_replace(self: Path, target: Any) -> Any:
            steps.append("replace")
            return replace(self, target)

        def record_fsync(descriptor: int) -> None:
            steps.append("fsync")
            fsync(descriptor)

        storage = Storage(key="ccu_x", base_directory=str(tmp_path), task_scheduler=Looper())
        with patch.object(Path, "replace", record_replace), patch.object(os, "fsync", record_fsync):
            await storage.save(data={"a": 1})
        assert steps == ["fsync", "replace", "fsync"]

    async def test_leftover_temporary_files(self, tmp_path: Path) -> None:
        """The file of a killed write goes at the next load, the one of a running write stays."""
        old = tmp_path / "ccu_x.json.0123456789abcdef.tmp"
        young = tmp_path / "ccu_x.json.fedcba9876543210.tmp"
        other = tmp_path / "ccu2_x.json.0123456789abcdef.tmp"
        for path in (old, young, other):
            path.write_text("{")
        for path in (old, other):
            os.utime(path, (time.time() - 7200,) * 2)
        await Storage(key="ccu_x", base_directory=str(tmp_path), task_scheduler=Looper()).load()
        assert not old.exists()
        assert young.exists()
        assert other.exists()

    async def test_paramsets_are_saved_before_devices(self, tmp_path: Path) -> None:
        """A process killed between both files leaves no device without its paramsets."""
        coordinator = _cache_coordinator(tmp_path=tmp_path)
        saved: list[str] = []
        save = Storage.save

        async def record_save(self: Storage, *, data: Any) -> None:
            saved.append(self.key.split("_")[-1])
            await save(self, data=data)

        await coordinator.load_persistent_caches()
        with patch.object(Storage, "save", record_save):
            await coordinator.save_all(save_device_descriptions=True, save_paramset_descriptions=True)
            assert saved == ["paramsets", "devices"]

    async def test_stop_before_load_keeps_the_files(self, tmp_path: Path) -> None:
        """A central that is stopped before it has loaded its files does not empty them."""
        coordinator = _cache_coordinator(tmp_path=tmp_path)
        await coordinator.load_persistent_caches()
        await coordinator.save_all(save_device_descriptions=True, save_paramset_descriptions=True)
        files = {path: path.read_bytes() for path in tmp_path.rglob("*.json")}
        assert len(files) == 2
        for path in files:
            path.write_bytes(files[path] + b" ")

        await _cache_coordinator(tmp_path=tmp_path).save_all(
            save_device_descriptions=True, save_paramset_descriptions=True
        )
        assert {path: path.read_bytes() for path in files} == {path: files[path] + b" " for path in files}

    async def test_stop_during_load_keeps_the_files(self, tmp_path: Path) -> None:
        """A load that is cancelled half way through does not count as loaded."""
        coordinator = _cache_coordinator(tmp_path=tmp_path)
        await coordinator.load_persistent_caches()
        coordinator.device_descriptions.add_device(
            interface_id=_INTERFACE_ID, device_description=_description(address="VCU0000001")
        )
        await coordinator.save_all(save_device_descriptions=True, save_paramset_descriptions=True)
        files = {path: path.read_bytes() for path in tmp_path.rglob("*.json")}

        async def hang(*_: Any, **__: Any) -> None:
            await asyncio.sleep(3600)

        coordinator = _cache_coordinator(tmp_path=tmp_path)
        with patch.object(Storage, "load", hang):
            load = asyncio.create_task(coordinator.load_persistent_caches())
            await asyncio.sleep(0.01)
            load.cancel()
            await asyncio.wait((load,))
        await coordinator.save_all(save_device_descriptions=True, save_paramset_descriptions=True)
        assert {path: path.read_bytes() for path in files} == files


class TestIncidentHistory:
    """Incidents cannot be fetched again."""

    async def test_first_incident_of_a_run_keeps_the_history(self, tmp_path: Path) -> None:
        """Incidents of former runs stay, also if several are recorded at once."""

        async def record(*, store: IncidentStore, messages: tuple[str, ...]) -> None:
            await asyncio.gather(
                *(
                    store.record_incident(
                        incident_type=IncidentType.CONNECTION_LOST, severity=IncidentSeverity.ERROR, message=message
                    )
                    for message in messages
                )
            )
            await store.flush()

        for messages in (("a", "b"), ("c", "d")):
            await record(
                store=_Central(tmp_path=tmp_path).create_registry(registry_type=IncidentStore, key=FILE_INCIDENTS),
                messages=messages,
            )
        store = _Central(tmp_path=tmp_path).create_registry(registry_type=IncidentStore, key=FILE_INCIDENTS)
        assert {incident.message for incident in await store.get_all_incidents()} == {"a", "b", "c", "d"}
        stored = json.loads((tmp_path / SUB_DIRECTORY_CACHE / f"ccu_{FILE_INCIDENTS}.json").read_text())
        assert stored["_schema_version"] == IncidentStore.SCHEMA_VERSION
