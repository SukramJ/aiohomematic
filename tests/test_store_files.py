# SPDX-License-Identifier: MIT
# Copyright (c) 2021-2026
"""Tests for the files the library writes: caches, recordings and exports."""

import asyncio
import json
import os
from pathlib import Path
import stat
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock
import zipfile

import pytest

from aiohomematic.async_support import Looper
from aiohomematic.const import (
    FILE_DEVICES,
    FILE_INCIDENTS,
    FILE_PARAMSETS,
    SUB_DIRECTORY_CACHE,
    SUB_DIRECTORY_SESSION,
    DataOperationResult,
    ParamsetKey,
    RPCType,
)
from aiohomematic.model import device as device_module
from aiohomematic.store import LocalStorageFactory, Storage, StorageError
from aiohomematic.store.persistent import (
    DeviceDescriptionRegistry,
    IncidentStore,
    ParamsetDescriptionRegistry,
    SessionRecorder,
    cleanup_files,
)
from aiohomematic.support.file_ops import create_safe_file_name, write_file_atomic

_INTERFACE_ID = "ccu-HmIP-RF"

# pylint: disable=protected-access


class _Central:
    """The parts of a central the stores need."""

    def __init__(self, *, tmp_path: Path, name: str = "ccu") -> None:
        self.name = name
        self.config = SimpleNamespace(use_caches=True, storage_directory=str(tmp_path))
        self.devices: list[Any] = []
        self.looper = Looper()
        self.storage_factory = LocalStorageFactory(
            base_directory=str(tmp_path), central_name=name, task_scheduler=self.looper
        )

    def create_recorder(self) -> SessionRecorder:
        """Return a session recorder."""
        return SessionRecorder(
            central_info=cast(Any, self),
            config_provider=self,
            device_provider=cast(Any, self),
            task_scheduler=self.looper,
            storage_factory=self.storage_factory,
            active=False,
            ttl_seconds=600,
        )

    def create_registry(self, *, registry_type: Any, key: str) -> Any:
        """Return a registry with its storage."""
        return registry_type(
            storage=self.storage_factory.create_storage(key=key, sub_directory=SUB_DIRECTORY_CACHE),
            config_provider=self,
        )


def _write_cache(*, tmp_path: Path, key: str, content: Any) -> Path:
    """Write a cache file of the central ccu."""
    directory = tmp_path / SUB_DIRECTORY_CACHE
    directory.mkdir(exist_ok=True)
    path = directory / f"ccu_{key}.json"
    path.write_text(json.dumps(content), encoding="utf-8")
    return path


def _mode(*, path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


@pytest.fixture(name="umask_022")
def _umask_022() -> Any:
    """Run with the usual umask."""
    old = os.umask(0o022)
    yield
    os.umask(old)


class TestInvalidCacheContent:
    """An entry that cannot be used must not prevent a start."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("address", ["A:1:2", "A:x", "A:"])
    async def test_add_device_with_invalid_address(self, tmp_path: Path, address: str) -> None:
        """An invalid address is refused before anything is stored."""
        registry = _Central(tmp_path=tmp_path).create_registry(
            registry_type=DeviceDescriptionRegistry, key=FILE_DEVICES
        )
        with pytest.raises(ValueError):
            registry.add_device(
                interface_id=_INTERFACE_ID, device_description={"TYPE": "X", "ADDRESS": address, "PARAMSETS": []}
            )
        assert registry.size == 0

    @pytest.mark.asyncio
    async def test_add_paramset_with_invalid_address(self, tmp_path: Path) -> None:
        """An invalid address is refused before anything is stored."""
        registry = _Central(tmp_path=tmp_path).create_registry(
            registry_type=ParamsetDescriptionRegistry, key=FILE_PARAMSETS
        )
        with pytest.raises(ValueError):
            registry.add(
                interface_id=_INTERFACE_ID,
                channel_address="A:1:2",
                paramset_key=ParamsetKey.VALUES,
                paramset_description={"STATE": {"TYPE": "BOOL", "OPERATIONS": 7, "FLAGS": 1}},
                device_type="X",
            )
        assert registry.size == 0

    @pytest.mark.asyncio
    async def test_invalid_address_in_device_cache(self, tmp_path: Path) -> None:
        """Only the entry with the invalid address is dropped, and it is gone after the next save."""
        good = [
            {"TYPE": "X", "ADDRESS": "A", "PARAMSETS": [], "CHILDREN": ["A:1"]},
            {"TYPE": "Y", "ADDRESS": "A:1", "PARAMSETS": [], "CHILDREN": [], "PARENT": "A"},
        ]
        bad = {"TYPE": "Z", "ADDRESS": "A:1:2", "PARAMSETS": [], "CHILDREN": []}
        path = _write_cache(
            tmp_path=tmp_path, key=FILE_DEVICES, content={"_schema_version": 2, _INTERFACE_ID: [good[0], bad, good[1]]}
        )
        registry = _Central(tmp_path=tmp_path).create_registry(
            registry_type=DeviceDescriptionRegistry, key=FILE_DEVICES
        )
        assert await registry.load() == DataOperationResult.LOAD_SUCCESS
        assert set(registry.get_device_descriptions(interface_id=_INTERFACE_ID)) == {"A", "A:1"}
        assert registry.size == 2

        assert await registry.save() == DataOperationResult.SAVE_SUCCESS
        assert "A:1:2" not in path.read_text(encoding="utf-8")

    @pytest.mark.asyncio
    async def test_invalid_address_in_paramset_cache(self, tmp_path: Path) -> None:
        """Only the entry with the invalid address is dropped."""
        values = {"VALUES": {"STATE": {"TYPE": "BOOL", "OPERATIONS": 7, "FLAGS": 1}}}
        _write_cache(
            tmp_path=tmp_path,
            key=FILE_PARAMSETS,
            content={"_schema_version": 4, _INTERFACE_ID: {"A:1": values, "A:1:2": values}},
        )
        registry = _Central(tmp_path=tmp_path).create_registry(
            registry_type=ParamsetDescriptionRegistry, key=FILE_PARAMSETS
        )
        assert await registry.load() == DataOperationResult.LOAD_SUCCESS
        assert set(registry.raw_paramset_descriptions[_INTERFACE_ID]) == {"A:1"}

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("registry_type", "key", "content"),
        [
            (DeviceDescriptionRegistry, FILE_DEVICES, []),
            (DeviceDescriptionRegistry, FILE_DEVICES, {"_schema_version": 2, _INTERFACE_ID: 1}),
            (DeviceDescriptionRegistry, FILE_DEVICES, {"_schema_version": 2, _INTERFACE_ID: [{"TYPE": "X"}]}),
            (DeviceDescriptionRegistry, FILE_DEVICES, {"_schema_version": "x"}),
            (
                ParamsetDescriptionRegistry,
                FILE_PARAMSETS,
                {"_schema_version": 4, _INTERFACE_ID: {"A:1": {"OTHER": {}, "NEW": {"P": {"TYPE": "BOOL"}}}}},
            ),
        ],
    )
    async def test_unusable_content(self, tmp_path: Path, registry_type: Any, key: str, content: Any) -> None:
        """Content of a wrong structure is a failed load and leaves nothing behind."""
        _write_cache(tmp_path=tmp_path, key=key, content=content)
        registry = _Central(tmp_path=tmp_path).create_registry(registry_type=registry_type, key=key)
        assert await registry.load() == DataOperationResult.LOAD_FAIL
        assert registry.size == 0
        assert not registry._content

    @pytest.mark.asyncio
    async def test_unusable_incident(self, tmp_path: Path) -> None:
        """An incident of a wrong structure is skipped."""
        _write_cache(tmp_path=tmp_path, key=FILE_INCIDENTS, content={"incidents": ["x", None]})
        store = _Central(tmp_path=tmp_path).create_registry(registry_type=IncidentStore, key=FILE_INCIDENTS)
        assert await store.get_all_incidents() == []


@pytest.mark.usefixtures("umask_022")
class TestWriteFile:
    """Test how files are written."""

    def test_failure_keeps_the_target(self, tmp_path: Path) -> None:
        """After an error the target is unchanged and no temporary file is left."""
        target = tmp_path / "f.json"
        target.write_text("old", encoding="utf-8")

        def fail(file: Any) -> None:
            file.write(b"new")
            raise OSError("full")

        with pytest.raises(OSError, match="full"):
            write_file_atomic(path=target, write_func=fail)
        assert [p.name for p in tmp_path.iterdir()] == ["f.json"]
        assert target.read_text(encoding="utf-8") == "old"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("as_zip", [False, True])
    async def test_link_is_not_followed(self, tmp_path: Path, as_zip: bool) -> None:
        """A link next to the target does not redirect the content."""
        other = tmp_path / "other"
        other.write_text("untouched", encoding="utf-8")
        name = "q.json.zip" if as_zip else "q.json"
        (tmp_path / f"{name}.tmp").symlink_to(other)
        storage = Storage(key="q", base_directory=str(tmp_path), task_scheduler=Looper(), as_zip=as_zip)
        await storage.save(data={"a": 1})
        assert other.read_text(encoding="utf-8") == "untouched"
        assert await storage.load() == {"a": 1}

    def test_temporary_file_is_private_from_the_start(self, tmp_path: Path) -> None:
        """Only the owner can read the file, already while it is written."""
        modes: list[int] = []

        def write(file: Any) -> None:
            modes.extend(_mode(path=p) for p in tmp_path.iterdir())
            file.write(b"content")

        write_file_atomic(path=tmp_path / "f.json", write_func=write)
        assert modes == [0o600]
        assert _mode(path=tmp_path / "f.json") == 0o600

    @pytest.mark.asyncio
    async def test_write_error_is_a_storage_error(self, tmp_path: Path) -> None:
        """A target that cannot be replaced raises StorageError."""
        (tmp_path / "q.json").mkdir()
        storage = Storage(key="q", base_directory=str(tmp_path), task_scheduler=Looper())
        with pytest.raises(StorageError):
            await storage.save(data={"a": 1})
        assert [p.name for p in tmp_path.iterdir()] == ["q.json"]


class TestRemoveFiles:
    """Test which files are removed."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("name", ["My CCU", "ccu"])
    async def test_cleanup_files(self, tmp_path: Path, name: str) -> None:
        """All files of the central are removed, also recordings, and none of another central."""
        slug = name.lower().replace(" ", "-")
        own = {
            f"{SUB_DIRECTORY_CACHE}/{slug}_homematic_devices.json",
            f"{SUB_DIRECTORY_CACHE}/{slug}_homematic_paramsets.json.0123456789abcdef.tmp",
            f"{SUB_DIRECTORY_SESSION}/{slug}_{slug}_homematic_session_recorder.json.zip",
            f"{SUB_DIRECTORY_SESSION}/{slug}_{slug}_homematic_session_recorder_20260101_101010.json.zip",
        }
        foreign = {
            f"{SUB_DIRECTORY_CACHE}/{slug}2_homematic_devices.json",
            f"{SUB_DIRECTORY_CACHE}/{slug}-2_homematic_devices.json",
            f"{SUB_DIRECTORY_CACHE}/{slug}_notes.txt",
            f"{SUB_DIRECTORY_SESSION}/{slug}-2_{slug}-2_homematic_session_recorder.json.zip",
        }
        for sub_directory in (SUB_DIRECTORY_CACHE, SUB_DIRECTORY_SESSION):
            (tmp_path / sub_directory).mkdir()
        for file in own | foreign:
            (tmp_path / file).write_text("{}", encoding="utf-8")

        cleanup_files(central_name=name, storage_directory=str(tmp_path))
        await asyncio.get_running_loop().shutdown_default_executor()

        assert {str(p.relative_to(tmp_path)) for p in tmp_path.rglob("*") if p.is_file()} == foreign

    @pytest.mark.asyncio
    async def test_factory_cleanup_files(self, tmp_path: Path) -> None:
        """The factory removes JSON files and archives of its central only."""
        for name in ("ccu_a.json", "ccu_b.json.zip", "ccu2_a.json", "ccu-2_b.json.zip"):
            (tmp_path / name).write_text("{}", encoding="utf-8")
        assert await _Central(tmp_path=tmp_path).storage_factory.cleanup_files() == 2
        assert {p.name for p in tmp_path.iterdir()} == {"ccu2_a.json", "ccu-2_b.json.zip"}

    @pytest.mark.asyncio
    async def test_remove_archive(self, tmp_path: Path) -> None:
        """An archive is removed as well, otherwise it would be loaded again."""
        storage = Storage(key="q", base_directory=str(tmp_path), task_scheduler=Looper(), as_zip=True)
        await storage.save(data={"a": 1})
        await storage.remove()
        assert await storage.load() is None
        assert list(tmp_path.iterdir()) == []


class TestRecorder:
    """Test the end of a recording and what is saved."""

    @pytest.mark.asyncio
    async def test_ended_recording_does_not_end_the_next(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """The timer of a recording that was ended by hand has no effect on the next one."""
        monkeypatch.setattr("aiohomematic.store.persistent.session._MAX_ON_TIME", 0.2)
        options: dict[str, Any] = {"auto_save": False, "randomize_output": False, "use_ts_in_file_name": False}
        recorder = _Central(tmp_path=tmp_path).create_recorder()
        assert await recorder.activate(on_time=0, **options)
        await asyncio.sleep(0.1)
        assert await recorder.deactivate(delay=0, **options)
        assert await recorder.activate(on_time=0, **options)
        await asyncio.sleep(0.15)
        assert recorder.active is True
        await asyncio.sleep(0.15)
        assert recorder.active is False

    @pytest.mark.asyncio
    @pytest.mark.parametrize("on_time", [0, 900])
    async def test_recording_ends(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, on_time: int) -> None:
        """A recording ends by itself, is saved and leaves nothing in memory."""
        monkeypatch.setattr("aiohomematic.store.persistent.session._MAX_ON_TIME", 0.05, raising=False)
        recorder = _Central(tmp_path=tmp_path).create_recorder()
        assert await recorder.activate(
            on_time=on_time, auto_save=True, randomize_output=False, use_ts_in_file_name=False
        )
        recorder.set(rpc_type=str(RPCType.XML_RPC), method="m", params=(1,), response="x")
        await asyncio.sleep(0.5)
        assert recorder.active is False
        assert (tmp_path / SUB_DIRECTORY_SESSION / "ccu_ccu_homematic_session_recorder.json.zip").exists()
        assert recorder.get(rpc_type=str(RPCType.XML_RPC), method="m", params=(1,)) is None

    @pytest.mark.asyncio
    async def test_save_randomized(self, tmp_path: Path) -> None:
        """No address and no name is in the file, also with a single device."""
        central = _Central(tmp_path=tmp_path)
        central.devices.append(SimpleNamespace(address="0001D3C99C6AB3"))
        recorder = central.create_recorder()
        recorder.set(rpc_type=str(RPCType.XML_RPC), method="getValue", params=("0001D3C99C6AB3:1", "A"), response=1)
        recorder.set(
            rpc_type=str(RPCType.JSON_RPC),
            method="Room.getAll",
            params={"_session_id_": "abc"},
            response={"result": [{"name": "Schlafzimmer"}]},
        )
        await recorder.save(randomize_output=True, use_ts_in_file_name=False)
        with zipfile.ZipFile(tmp_path / SUB_DIRECTORY_SESSION / "ccu_ccu_homematic_session_recorder.json.zip") as zf:
            text = zf.read(zf.namelist()[0]).decode()
        assert "getValue" in text
        assert "0001D3C99C6AB3" not in text
        assert "Schlafzimmer" not in text


@pytest.mark.usefixtures("umask_022")
class TestExportDeviceDefinition:
    """Test the export of a device definition."""

    @pytest.mark.asyncio
    async def test_export(self, tmp_path: Path) -> None:
        """The export holds no address of the installation and is written into the storage directory."""
        model = "../outside"
        descriptions = {
            "MEQ1234567": {
                "TYPE": model,
                "ADDRESS": "MEQ1234567",
                "CHILDREN": ["MEQ1234567:1"],
                "PARAMSETS": ["MASTER"],
                "FIRMWARE": "1.2",
                "INTERFACE": "NEQ1111111",
                "RF_ADDRESS": 4711471,
                "SERIAL_X": "LEQ2222222",
            },
            "MEQ1234567:1": {
                "TYPE": "SMOKE_DETECTOR",
                "ADDRESS": "MEQ1234567:1",
                "PARENT": "MEQ1234567",
                "PARAMSETS": ["VALUES"],
                "GROUP": "MEQ1234567:2",
                "TEAM": "*OEQ3333333:1",
                "TEAM_CHANNELS": ["OEQ3333333:1", "MEQ1234567:1"],
            },
        }
        storage_directory = tmp_path / "storage"
        client = MagicMock()
        client.get_all_paramset_descriptions = AsyncMock(return_value={"MEQ1234567:1": {"VALUES": {}}})
        device = SimpleNamespace(
            client=client,
            device_description_provider=SimpleNamespace(get_device_with_channels=lambda **_: descriptions),
            task_scheduler=None,
            config_provider=SimpleNamespace(config=SimpleNamespace(storage_directory=str(storage_directory))),
            interface_id=_INTERFACE_ID,
            address="MEQ1234567",
        )
        await device_module._DefinitionExporter(device=device).export_data()

        assert [p.name for p in tmp_path.iterdir()] == ["storage"]
        assert [p.name for p in storage_directory.iterdir()] == [".._outside.zip"]
        assert _mode(path=storage_directory / ".._outside.zip") == 0o600
        with zipfile.ZipFile(storage_directory / ".._outside.zip") as zf:
            content = {name.partition("/")[0]: zf.read(name).decode() for name in zf.namelist()}
        text = "".join(content.values())
        serials = ("MEQ1234567", "NEQ1111111", "4711471", "LEQ2222222", "OEQ3333333")
        assert [s for s in serials if s in text] == []

        device_export, channel_export = json.loads(content["device_descriptions"])
        address = device_export["ADDRESS"]
        assert (device_export["TYPE"], device_export["FIRMWARE"]) == (model, "1.2")
        assert device_export["CHILDREN"] == [f"{address}:1"]
        assert (channel_export["PARENT"], channel_export["GROUP"]) == (address, f"{address}:2")
        assert channel_export["TEAM"] == f"*{channel_export['TEAM_CHANNELS'][0]}"
        assert channel_export["TEAM_CHANNELS"][1] == f"{address}:1"
        assert channel_export["TEAM_CHANNELS"][0] != f"{address}:1"
        assert list(json.loads(content["paramset_descriptions"])) == [f"{address}:1"]

    @pytest.mark.parametrize(
        ("name", "expected"),
        [
            ("HmIP-BSM", "HmIP-BSM"),
            ("ZEL STG RM FEP 230V", "ZEL STG RM FEP 230V"),
            ("HM-Sec-SC_2.1", "HM-Sec-SC_2.1"),
            ("/etc/x\0\\y", "_etc_x__y"),
            ("", "_"),
            ("a" * 300, "a" * 100),
        ],
    )
    def test_safe_file_name(self, name: str, expected: str) -> None:
        """Usual models keep their name, other characters are replaced."""
        assert create_safe_file_name(name=name) == expected
