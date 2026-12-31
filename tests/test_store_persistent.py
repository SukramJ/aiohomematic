# SPDX-License-Identifier: MIT
# Copyright (c) 2021-2026
"""Tests for store/persistent.py of aiohomematic."""

import asyncio
import contextlib
from datetime import UTC, datetime
import json
import time
from typing import Any
import zipfile

import pytest

from aiohomematic.async_support import Looper
from aiohomematic.const import (
    ADDRESS_SEPARATOR,
    FILE_DEVICES,
    FILE_PARAMSETS,
    SUB_DIRECTORY_CACHE,
    SUB_DIRECTORY_SESSION,
    DataOperationResult,
    ParamsetKey,
    RPCType,
)
from aiohomematic.store import LocalStorageFactory, StorageProtocol, freeze_params, unfreeze_params
from aiohomematic.store.persistent import (
    DeviceDescriptionRegistry,
    ParamsetDescriptionRegistry,
    SessionRecorder,
    cleanup_files,
    device as device_module,
    get_file_name,
    get_file_path,
    paramset as paramset_module,
)


class _LoopTurnProbe:
    """
    Record how far the event loop advanced each time a normalizer runs.

    A ticker task counts loop turns while load() runs; the wrapped normalizer
    records the count on every call and takes 20 ms. A growing count between
    calls proves the loop kept running while the cache was normalized.
    """

    def __init__(self) -> None:
        self.turns = 0
        self.seen: list[int] = []

    async def run(self, *, coro: Any) -> None:
        """Await coro while counting event loop turns."""

        async def ticker() -> None:
            while True:
                self.turns += 1
                await asyncio.sleep(0)

        task = asyncio.create_task(ticker())
        try:
            await coro
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    def wrap(self, *, real: Any) -> Any:
        """Return real wrapped so that each call records the loop turn count."""

        def wrapper(**kwargs: Any) -> Any:
            self.seen.append(self.turns)
            time.sleep(0.02)
            return real(**kwargs)

        return wrapper


class _Cfg:
    """Simple central config stub used by tests."""

    def __init__(self, storage_directory: str, use_caches: bool = True) -> None:
        self.storage_directory = storage_directory
        self.use_caches = use_caches
        # Session recorder related defaults used by Central but not here
        self.session_recorder_start = False
        self.session_recorder_start_for_seconds = 0
        self.session_recorder_randomize_output = False
        self.default_callback_port_xml_rpc = 0


class _DeviceObj:
    """Simple object with an address attribute to test randomization."""

    def __init__(self, address: str) -> None:
        self.address = address


class _CentralStub:
    """Minimal Central stub exposing the attributes used by persistent caches."""

    def __init__(self, name: str, storage_directory: str, use_caches: bool = True) -> None:
        from types import SimpleNamespace

        self.name = name
        self.config = _Cfg(storage_directory=storage_directory, use_caches=use_caches)
        self.looper = Looper()
        # Used by BasePersistentFile._manipulate_content when randomizing
        self.device_registry = SimpleNamespace(devices=[])
        # Storage factory for the new Storage-based caches
        self.storage_factory = LocalStorageFactory(
            base_directory=storage_directory,
            central_name=name,
            task_scheduler=self.looper,
        )

    @property
    def devices(self) -> list[_DeviceObj]:
        """Return devices from device_registry."""
        return self.device_registry.devices

    def create_device_storage(self) -> StorageProtocol:
        """Create storage for device descriptions."""
        return self.storage_factory.create_storage(
            key=FILE_DEVICES,
            sub_directory=SUB_DIRECTORY_CACHE,
        )

    def create_paramset_storage(self) -> StorageProtocol:
        """Create storage for paramset descriptions."""
        return self.storage_factory.create_storage(
            key=FILE_PARAMSETS,
            sub_directory=SUB_DIRECTORY_CACHE,
        )


class TestHelperFunctions:
    """Test helper functions for freezing/unfreezing params and file path generation."""

    @pytest.mark.parametrize(
        "value",
        [
            # Dict/list/tuple roundtrip
            {"a": [1, 2, (3, 4)], "b": {"c": 5}},
            # Sets become tagged and still roundtrip
            {"set": {1, 2, 3}},
            # Datetime tagged roundtrip
            {"dt": datetime(2024, 1, 2, 3, 4, 5, tzinfo=UTC)},
            # Nested mixture
            ({"x": {"y": [1, {"z": {1, 2}}]}}),
        ],
    )
    def test_freeze_unfreeze_roundtrip(self, value) -> None:
        """Test that freeze/unfreeze is idempotent for various data types."""
        frozen = freeze_params(params=value)
        unfrozen = unfreeze_params(frozen_params=frozen)
        # Idempotency check
        assert freeze_params(params=unfrozen) == frozen

    def testfreeze_params_datetime(self) -> None:
        """Test freezing datetime objects."""
        dt = datetime(2024, 1, 2, 3, 4, 5, tzinfo=UTC)
        frozen = freeze_params(params=dt)
        assert "__datetime__" in frozen
        unfrozen = unfreeze_params(frozen_params=frozen)
        assert unfrozen == dt

    def testfreeze_params_primitives(self) -> None:
        """Test freezing primitive types."""
        assert freeze_params(params="string") == "string"
        assert freeze_params(params=123) == "123"
        assert freeze_params(params=True) == "True"
        assert freeze_params(params=None) == "None"

    def testfreeze_params_set(self) -> None:
        """Test freezing set objects."""
        s = {1, 2, 3}
        frozen = freeze_params(params=s)
        assert "__set__" in frozen
        unfrozen = unfreeze_params(frozen_params=frozen)
        # Note: primitives get stringified, so check idempotency instead
        assert freeze_params(params=unfrozen) == frozen

    def testget_file_name_plain(self) -> None:
        """Test file name generation without timestamp."""
        fn_plain = get_file_name(central_name="My Central", file_name="devices")
        assert fn_plain.endswith("devices.json")
        assert "my-central" in fn_plain

    def testget_file_name_with_timestamp(self) -> None:
        """Test file name generation with timestamp."""
        ts = datetime(2023, 2, 3, 4, 5, 6)
        fn_ts = get_file_name(central_name="X", file_name="rec", ts=ts)
        assert "20230203_040506" in fn_ts
        assert fn_ts.endswith(".json")

    def testget_file_path(self, tmp_path) -> None:
        """Test file path generation."""
        base = str(tmp_path)
        path_cache = get_file_path(storage_directory=base, sub_directory=SUB_DIRECTORY_CACHE)
        assert path_cache.endswith(SUB_DIRECTORY_CACHE)

    def testunfreeze_params_invalid_string(self) -> None:
        """Test unfreezing invalid string returns original."""
        invalid = "not a valid frozen param"
        unfrozen = unfreeze_params(frozen_params=invalid)
        assert unfrozen == invalid


class TestDeviceDescriptionRegistry:
    """Test DeviceDescriptionRegistry functionality."""

    @pytest.mark.asyncio
    async def test_add_device_updates_existing(self, tmp_path) -> None:
        """Test adding device with existing address updates description."""
        central = _CentralStub("Test Central", str(tmp_path))
        ddr = DeviceDescriptionRegistry(
            storage=central.create_device_storage(),
            config_provider=central,
        )

        iface = "if1"
        dev_addr = "DEV1"

        # Add device first time
        ddr.add_device(
            interface_id=iface,
            device_description={"ADDRESS": dev_addr, "CHILDREN": [], "TYPE": "TYPE1"},
        )

        # Add same device with different type (update)
        ddr.add_device(
            interface_id=iface,
            device_description={"ADDRESS": dev_addr, "CHILDREN": [], "TYPE": "TYPE2"},
        )

        # Should have updated type
        assert ddr.get_model(device_address=dev_addr) == "TYPE2"

    @pytest.mark.asyncio
    async def test_find_device_description(self, tmp_path) -> None:
        """Test finding a specific device description."""
        central = _CentralStub("Test Central", str(tmp_path))
        ddr = DeviceDescriptionRegistry(
            storage=central.create_device_storage(),
            config_provider=central,
        )

        iface = "if1"
        ddr.add_device(interface_id=iface, device_description={"ADDRESS": "DEV1", "CHILDREN": [], "TYPE": "T1"})

        desc = ddr.find_device_description(interface_id=iface, device_address="DEV1")
        assert desc is not None
        assert desc["TYPE"] == "T1"

        not_found = ddr.find_device_description(interface_id=iface, device_address="NONEXISTENT")
        assert not_found is None

    @pytest.mark.asyncio
    async def test_get_addresses_all_interfaces(self, tmp_path) -> None:
        """Test getting addresses across all interfaces."""
        central = _CentralStub("Test Central", str(tmp_path))
        ddr = DeviceDescriptionRegistry(
            storage=central.create_device_storage(),
            config_provider=central,
        )

        ddr.add_device(interface_id="if1", device_description={"ADDRESS": "DEV1", "CHILDREN": [], "TYPE": "T1"})
        ddr.add_device(interface_id="if2", device_description={"ADDRESS": "DEV2", "CHILDREN": [], "TYPE": "T2"})

        all_addresses = ddr.get_addresses()
        assert "DEV1" in all_addresses
        assert "DEV2" in all_addresses

    @pytest.mark.asyncio
    async def test_get_device_descriptions(self, tmp_path) -> None:
        """Test getting all device descriptions for an interface."""
        central = _CentralStub("Test Central", str(tmp_path))
        ddr = DeviceDescriptionRegistry(
            storage=central.create_device_storage(),
            config_provider=central,
        )

        iface = "if1"
        ddr.add_device(interface_id=iface, device_description={"ADDRESS": "DEV1", "CHILDREN": [], "TYPE": "T1"})
        ddr.add_device(interface_id=iface, device_description={"ADDRESS": "DEV2", "CHILDREN": [], "TYPE": "T2"})

        descs = ddr.get_device_descriptions(interface_id=iface)
        assert len(descs) == 2
        assert "DEV1" in descs
        assert "DEV2" in descs

    @pytest.mark.asyncio
    async def test_get_device_with_channels_skips_empty_child_entry(self, tmp_path) -> None:
        """Empty CHILDREN entries (observed on HmIP-RCV-50 / OpenCCU) must not raise."""
        central = _CentralStub("Test Central", str(tmp_path))
        ddr = DeviceDescriptionRegistry(
            storage=central.create_device_storage(),
            config_provider=central,
        )

        iface = "if1"
        dev_addr = "HmIP-RCV-1"
        ch_addr = f"{dev_addr}{ADDRESS_SEPARATOR}1"

        ddr.add_device(
            interface_id=iface,
            device_description={
                "ADDRESS": dev_addr,
                "CHILDREN": [ch_addr, ""],  # empty entry from CCU
                "TYPE": "HmIP-RCV-50",
            },
        )
        ddr.add_device(
            interface_id=iface,
            device_description={"ADDRESS": ch_addr, "CHILDREN": [], "TYPE": "KEY_TRANSCEIVER"},
        )

        dev_map = ddr.get_device_with_channels(interface_id=iface, device_address=dev_addr)
        assert set(dev_map.keys()) == {dev_addr, ch_addr}

    @pytest.mark.asyncio
    async def test_get_raw_device_descriptions(self, tmp_path) -> None:
        """Test getting raw device descriptions list."""
        central = _CentralStub("Test Central", str(tmp_path))
        ddr = DeviceDescriptionRegistry(
            storage=central.create_device_storage(),
            config_provider=central,
        )

        iface = "if1"
        ddr.add_device(interface_id=iface, device_description={"ADDRESS": "DEV1", "CHILDREN": [], "TYPE": "T1"})

        raw_descs = ddr.get_raw_device_descriptions(interface_id=iface)
        assert len(raw_descs) == 1
        assert raw_descs[0]["ADDRESS"] == "DEV1"

    @pytest.mark.asyncio
    async def test_has_device_descriptions(self, tmp_path) -> None:
        """Test checking if interface has device descriptions."""
        central = _CentralStub("Test Central", str(tmp_path))
        ddr = DeviceDescriptionRegistry(
            storage=central.create_device_storage(),
            config_provider=central,
        )

        ddr.add_device(interface_id="if1", device_description={"ADDRESS": "DEV1", "CHILDREN": [], "TYPE": "T1"})

        assert ddr.has_device_descriptions(interface_id="if1") is True
        assert ddr.has_device_descriptions(interface_id="if2") is False

    @pytest.mark.asyncio
    async def test_load_from_zip(self, tmp_path) -> None:
        """Test loading from ZIP file via Storage abstraction."""
        central = _CentralStub("Test Central", str(tmp_path))
        iface = "if1"
        dev_addr = "DEV123"
        ch_addr = f"{dev_addr}{ADDRESS_SEPARATOR}1"

        # Create cache directory and ZIP file at storage location
        cache_dir = tmp_path / SUB_DIRECTORY_CACHE
        cache_dir.mkdir(parents=True, exist_ok=True)

        # Create plain JSON content with current schema version
        plain_json = cache_dir / "plain.json"
        with open(plain_json, "w", encoding="utf-8") as fp:
            json.dump(
                {
                    "_schema_version": DeviceDescriptionRegistry.SCHEMA_VERSION,
                    iface: [
                        {"ADDRESS": dev_addr, "CHILDREN": [ch_addr], "TYPE": "HM-TEST"},
                        {"ADDRESS": ch_addr, "CHILDREN": [], "TYPE": "HM-TEST-CH"},
                    ],
                },
                fp,
            )

        # Create ZIP at expected storage path (uses FILE_DEVICES = "homematic_devices")
        zip_path = cache_dir / "test-central_homematic_devices.json.zip"
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.write(plain_json, arcname="data.json")

        ddr = DeviceDescriptionRegistry(
            storage=central.create_device_storage(),
            config_provider=central,
        )
        # Storage abstracts the file loading - just call load()
        load_result = await ddr.load()
        assert load_result == DataOperationResult.LOAD_SUCCESS

        # Verify data loaded correctly
        assert iface in ddr.get_interface_ids()
        assert dev_addr in ddr.get_addresses(interface_id=iface)
        assert ddr.get_model(device_address=dev_addr) == "HM-TEST"

        dev_map = ddr.get_device_with_channels(interface_id=iface, device_address=dev_addr)
        assert set(dev_map.keys()) == {dev_addr, ch_addr}

    @pytest.mark.asyncio
    async def test_load_keeps_event_loop_running_while_normalizing(
        self, tmp_path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """load() normalizes off the event loop."""
        central = _CentralStub("C", str(tmp_path))
        ddr = DeviceDescriptionRegistry(storage=central.create_device_storage(), config_provider=central)
        for no in range(3):
            ddr.add_device(interface_id="if1", device_description={"ADDRESS": f"DEV{no}", "CHILDREN": [], "TYPE": "T"})
        await ddr.save()

        probe = _LoopTurnProbe()
        monkeypatch.setattr(
            device_module,
            "normalize_device_description",
            probe.wrap(real=device_module.normalize_device_description),
        )
        ddr2 = DeviceDescriptionRegistry(storage=central.create_device_storage(), config_provider=central)
        await probe.run(coro=ddr2.load())

        assert len(probe.seen) == 3
        assert probe.seen[-1] > probe.seen[0], "event loop did not run while device descriptions were normalized"
        assert ddr2.get_model(device_address="DEV2") == "T"

    @pytest.mark.asyncio
    async def test_load_missing_file(self, tmp_path) -> None:
        """Test that loading missing file returns NO_LOAD."""
        central = _CentralStub("Test Central", str(tmp_path))
        ddr = DeviceDescriptionRegistry(
            storage=central.create_device_storage(),
            config_provider=central,
        )
        # Storage returns None for missing file, cache returns NO_LOAD
        assert await ddr.load() == DataOperationResult.NO_LOAD

    @pytest.mark.asyncio
    async def test_load_version_mismatch(self, tmp_path) -> None:
        """Test that load returns VERSION_MISMATCH when schema version is outdated."""
        central = _CentralStub("Test Central", str(tmp_path))
        iface = "if1"
        dev_addr = "DEV123"
        ch_addr = f"{dev_addr}{ADDRESS_SEPARATOR}1"

        # Create cache directory and ZIP file with OLD schema version
        cache_dir = tmp_path / SUB_DIRECTORY_CACHE
        cache_dir.mkdir(parents=True, exist_ok=True)

        # Create plain JSON content with old schema version (1 instead of current)
        plain_json = cache_dir / "plain.json"
        with open(plain_json, "w", encoding="utf-8") as fp:
            json.dump(
                {
                    "_schema_version": 1,  # Old version
                    iface: [
                        {"ADDRESS": dev_addr, "CHILDREN": [ch_addr], "TYPE": "HM-TEST"},
                        {"ADDRESS": ch_addr, "CHILDREN": [], "TYPE": "HM-TEST-CH"},
                    ],
                },
                fp,
            )

        # Create ZIP at expected storage path
        zip_path = cache_dir / "test-central_homematic_devices.json.zip"
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.write(plain_json, arcname="data.json")

        ddr = DeviceDescriptionRegistry(
            storage=central.create_device_storage(),
            config_provider=central,
        )
        load_result = await ddr.load()
        # Should return VERSION_MISMATCH, not load data with old schema
        assert load_result == DataOperationResult.VERSION_MISMATCH

        # Registry should be empty since data wasn't loaded
        assert iface not in ddr.get_interface_ids()

    @pytest.mark.asyncio
    async def test_load_with_caches_disabled(self, tmp_path) -> None:
        """Test that load returns NO_LOAD when caches are disabled."""
        central = _CentralStub("Test Central", str(tmp_path), use_caches=False)
        ddr = DeviceDescriptionRegistry(
            storage=central.create_device_storage(),
            config_provider=central,
        )

        result = await ddr.load()
        assert result == DataOperationResult.NO_LOAD

    @pytest.mark.asyncio
    async def test_remove_device(self, tmp_path) -> None:
        """Test removing a device updates internal maps."""
        central = _CentralStub("Test Central", str(tmp_path))
        ddr = DeviceDescriptionRegistry(
            storage=central.create_device_storage(),
            config_provider=central,
        )

        iface = "if1"
        dev_addr = "ADDR"
        ch_addr = f"{dev_addr}{ADDRESS_SEPARATOR}1"
        ddr.add_device(interface_id=iface, device_description={"ADDRESS": dev_addr, "CHILDREN": [ch_addr], "TYPE": "X"})
        ddr.add_device(interface_id=iface, device_description={"ADDRESS": ch_addr, "CHILDREN": [], "TYPE": "XCH"})

        class _Dev:
            def __init__(self):
                self.interface_id = iface
                self.address = dev_addr
                self.channels = {ch_addr: object()}

        ddr.remove_device(device=_Dev())
        assert dev_addr not in ddr.get_addresses(interface_id=iface)

    @pytest.mark.asyncio
    async def test_save_and_load_roundtrip(self, tmp_path) -> None:
        """Test save/load roundtrip via Storage abstraction."""
        central = _CentralStub("Test Central", str(tmp_path))
        ddr = DeviceDescriptionRegistry(
            storage=central.create_device_storage(),
            config_provider=central,
        )

        # Add device descriptions
        iface = "if1"
        dev_addr = "ABC1234"
        ch_addr = f"{dev_addr}{ADDRESS_SEPARATOR}1"
        ddr.add_device(
            interface_id=iface,
            device_description={
                "ADDRESS": dev_addr,
                "CHILDREN": [ch_addr],
                "TYPE": "HM-TEST",
            },
        )
        ddr.add_device(
            interface_id=iface,
            device_description={
                "ADDRESS": ch_addr,
                "CHILDREN": [],
                "TYPE": "HM-TEST-CH",
            },
        )

        # Save via Storage abstraction
        result = await ddr.save()
        assert result == DataOperationResult.SAVE_SUCCESS

        # Verify file exists
        files = list((tmp_path / SUB_DIRECTORY_CACHE).glob("*.json"))
        assert files, "Expected a persistent file to be created"

        # Create new cache and load
        ddc2 = DeviceDescriptionRegistry(
            storage=central.create_device_storage(),
            config_provider=central,
        )
        load_result = await ddc2.load()
        assert load_result == DataOperationResult.LOAD_SUCCESS

        # Verify data loaded correctly
        assert ddc2.get_model(device_address=dev_addr) == "HM-TEST"
        assert dev_addr in ddc2.get_addresses(interface_id=iface)

    @pytest.mark.asyncio
    async def test_save_no_changes(self, tmp_path) -> None:
        """Test that save returns NO_SAVE when content hasn't changed."""
        central = _CentralStub("Test Central", str(tmp_path))
        ddr = DeviceDescriptionRegistry(
            storage=central.create_device_storage(),
            config_provider=central,
        )

        # Add some data and save
        ddr.add_device(interface_id="if1", device_description={"ADDRESS": "D1", "CHILDREN": [], "TYPE": "T1"})
        assert await ddr.save() == DataOperationResult.SAVE_SUCCESS

        # Second save without changes -> NO_SAVE
        assert await ddr.save() == DataOperationResult.NO_SAVE


class TestParamsetDescriptionRegistry:
    """Test ParamsetDescriptionRegistry functionality."""

    @pytest.mark.asyncio
    async def test_add_and_query_paramsets(self, tmp_path) -> None:
        """Test adding paramset descriptions and querying them."""
        central = _CentralStub("C", str(tmp_path))
        pdr = ParamsetDescriptionRegistry(
            storage=central.create_paramset_storage(),
            config_provider=central,
        )

        iface = "if1"
        dev_addr = "D1"
        ch1 = f"{dev_addr}:1"
        ch2 = f"{dev_addr}:2"

        # Add two channels with VALUES paramsets
        pdr.add(
            interface_id=iface,
            channel_address=ch1,
            paramset_key=ParamsetKey.VALUES,
            paramset_description={"LEVEL": {"TYPE": "FLOAT"}},
            device_type="TEST",
        )
        pdr.add(
            interface_id=iface,
            channel_address=ch2,
            paramset_key=ParamsetKey.VALUES,
            paramset_description={"LEVEL": {"TYPE": "FLOAT"}},
            device_type="TEST",
        )
        pdr.add(
            interface_id=iface,
            channel_address=ch1,
            paramset_key=ParamsetKey.MASTER,
            paramset_description={"NORM": {"TYPE": "INTEGER"}},
            device_type="TEST",
        )

        assert pdr.has_interface_id(interface_id=iface)
        assert set(pdr.get_paramset_keys(interface_id=iface, channel_address=ch1)) == {
            ParamsetKey.VALUES,
            ParamsetKey.MASTER,
        }

        # LEVEL parameter appears in multiple channels
        assert pdr.is_in_multiple_channels(channel_address=ch1, parameter="LEVEL") is True

        # get_channel_addresses_by_paramset_key groups by device address
        by_key = pdr.get_channel_addresses_by_paramset_key(interface_id=iface, device_address=dev_addr)
        assert set(by_key.keys()) == {ParamsetKey.VALUES, ParamsetKey.MASTER}
        assert set(by_key[ParamsetKey.VALUES]) == {ch1, ch2}

    @pytest.mark.asyncio
    async def test_add_new_device_after_load(self, tmp_path) -> None:
        """
        Test that new devices can be added after loading from cache.

        This tests the fix for a bug where adding new devices during runtime
        would fail with KeyError because the nested defaultdict structure
        was lost after loading from JSON.
        """
        central = _CentralStub("C", str(tmp_path))
        pdr = ParamsetDescriptionRegistry(
            storage=central.create_paramset_storage(),
            config_provider=central,
        )

        # Add initial device and save
        iface = "if1"
        ch1 = "OLD_DEVICE:1"
        pdr.add(
            interface_id=iface,
            channel_address=ch1,
            paramset_key=ParamsetKey.VALUES,
            paramset_description={"STATE": {"TYPE": "BOOL"}},
            device_type="TEST",
        )
        await pdr.save()

        # Create new instance and load from cache
        pdr2 = ParamsetDescriptionRegistry(
            storage=central.create_paramset_storage(),
            config_provider=central,
        )
        await pdr2.load()

        # Verify old device is present
        assert pdr2.has_parameter(
            interface_id=iface,
            channel_address=ch1,
            paramset_key=ParamsetKey.VALUES,
            parameter="STATE",
        )

        # Now add a NEW device - this should NOT raise KeyError
        # (Previously this would fail because the nested dicts were regular dicts, not defaultdicts)
        new_ch = "NEW_DEVICE:1"
        pdr2.add(
            interface_id=iface,
            channel_address=new_ch,
            paramset_key=ParamsetKey.VALUES,
            paramset_description={"LEVEL": {"TYPE": "FLOAT"}},
            device_type="TEST",
        )

        # Verify new device is accessible
        assert pdr2.has_parameter(
            interface_id=iface,
            channel_address=new_ch,
            paramset_key=ParamsetKey.VALUES,
            parameter="LEVEL",
        )

        # Also test adding to a completely new interface
        new_iface = "if2"
        new_ch2 = "ANOTHER_DEVICE:0"
        pdr2.add(
            interface_id=new_iface,
            channel_address=new_ch2,
            paramset_key=ParamsetKey.MASTER,
            paramset_description={"CONFIG_PARAM": {"TYPE": "INTEGER"}},
            device_type="TEST",
        )

        assert pdr2.has_parameter(
            interface_id=new_iface,
            channel_address=new_ch2,
            paramset_key=ParamsetKey.MASTER,
            parameter="CONFIG_PARAM",
        )

    @pytest.mark.asyncio
    async def test_get_channel_nos_for_parameter(self, tmp_path) -> None:
        """Test the channel number lookup for a parameter."""
        central = _CentralStub("C", str(tmp_path))
        pdr = ParamsetDescriptionRegistry(
            storage=central.create_paramset_storage(),
            config_provider=central,
        )

        iface = "if1"
        for ch_no in (1, 2):
            pdr.add(
                interface_id=iface,
                channel_address=f"D1:{ch_no}",
                paramset_key=ParamsetKey.VALUES,
                paramset_description={"LEVEL": {"TYPE": "FLOAT"}},
                device_type="TEST",
            )

        assert pdr.get_channel_nos_for_parameter(channel_address="D1:1", parameter="LEVEL") == frozenset({1, 2})
        assert pdr.get_channel_nos_for_parameter(channel_address="D1:1", parameter="UNKNOWN") == frozenset()
        assert pdr.get_channel_nos_for_parameter(channel_address="INVALID", parameter="LEVEL") == frozenset()

    @pytest.mark.asyncio
    async def test_get_channel_paramset_descriptions(self, tmp_path) -> None:
        """Test getting all paramsets for a channel."""
        central = _CentralStub("C", str(tmp_path))
        pdr = ParamsetDescriptionRegistry(
            storage=central.create_paramset_storage(),
            config_provider=central,
        )

        iface = "if1"
        ch = "D1:1"
        pdr.add(
            interface_id=iface,
            channel_address=ch,
            paramset_key=ParamsetKey.VALUES,
            paramset_description={"LEVEL": {"TYPE": "FLOAT"}},
            device_type="TEST",
        )
        pdr.add(
            interface_id=iface,
            channel_address=ch,
            paramset_key=ParamsetKey.MASTER,
            paramset_description={"NORM": {"TYPE": "INTEGER"}},
            device_type="TEST",
        )

        all_paramsets = pdr.get_channel_paramset_descriptions(interface_id=iface, channel_address=ch)
        assert len(all_paramsets) == 2
        assert ParamsetKey.VALUES in all_paramsets
        assert ParamsetKey.MASTER in all_paramsets

    @pytest.mark.asyncio
    async def test_get_parameter_data(self, tmp_path) -> None:
        """Test getting specific parameter data."""
        central = _CentralStub("C", str(tmp_path))
        pdr = ParamsetDescriptionRegistry(
            storage=central.create_paramset_storage(),
            config_provider=central,
        )

        iface = "if1"
        ch = "D1:1"
        pdr.add(
            interface_id=iface,
            channel_address=ch,
            paramset_key=ParamsetKey.VALUES,
            paramset_description={"LEVEL": {"TYPE": "FLOAT", "MIN": 0.0, "MAX": 1.0}},
            device_type="TEST",
        )

        param_data = pdr.get_parameter_data(
            interface_id=iface, channel_address=ch, paramset_key=ParamsetKey.VALUES, parameter="LEVEL"
        )
        assert param_data is not None
        assert param_data["TYPE"] == "FLOAT"

        # Test non-existent parameter
        not_found = pdr.get_parameter_data(
            interface_id=iface, channel_address=ch, paramset_key=ParamsetKey.VALUES, parameter="NONEXISTENT"
        )
        assert not_found is None

    @pytest.mark.asyncio
    async def test_get_paramset_descriptions(self, tmp_path) -> None:
        """Test getting all paramset descriptions for a channel."""
        central = _CentralStub("C", str(tmp_path))
        pdr = ParamsetDescriptionRegistry(
            storage=central.create_paramset_storage(),
            config_provider=central,
        )

        iface = "if1"
        ch = "D1:1"
        pdr.add(
            interface_id=iface,
            channel_address=ch,
            paramset_key=ParamsetKey.VALUES,
            paramset_description={"LEVEL": {"TYPE": "FLOAT"}, "STATE": {"TYPE": "BOOL"}},
            device_type="TEST",
        )

        descs = pdr.get_paramset_descriptions(interface_id=iface, channel_address=ch, paramset_key=ParamsetKey.VALUES)
        assert len(descs) == 2
        assert "LEVEL" in descs
        assert "STATE" in descs

    @pytest.mark.asyncio
    async def test_is_in_multiple_channels_no_separator(self, tmp_path) -> None:
        """Test that channels without ADDRESS_SEPARATOR return False."""
        central = _CentralStub("C", str(tmp_path))
        pdr = ParamsetDescriptionRegistry(
            storage=central.create_paramset_storage(),
            config_provider=central,
        )

        # Channel without separator should return False
        assert pdr.is_in_multiple_channels(channel_address="INVALID", parameter="PARAM") is False

    @pytest.mark.asyncio
    async def test_is_in_multiple_channels_single_channel(self, tmp_path) -> None:
        """Test parameter that exists in only one channel."""
        central = _CentralStub("C", str(tmp_path))
        pdr = ParamsetDescriptionRegistry(
            storage=central.create_paramset_storage(),
            config_provider=central,
        )

        iface = "if1"
        ch = "D1:1"
        pdr.add(
            interface_id=iface,
            channel_address=ch,
            paramset_key=ParamsetKey.VALUES,
            paramset_description={"UNIQUE_PARAM": {"TYPE": "STRING"}},
            device_type="TEST",
        )

        assert pdr.is_in_multiple_channels(channel_address=ch, parameter="UNIQUE_PARAM") is False

    @pytest.mark.asyncio
    async def test_load_keeps_event_loop_running_while_normalizing(
        self, tmp_path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """load() normalizes off the event loop."""
        central = _CentralStub("C", str(tmp_path))
        pdr = ParamsetDescriptionRegistry(storage=central.create_paramset_storage(), config_provider=central)
        for no in range(3):
            pdr.add(
                interface_id="if1",
                channel_address=f"DEV:{no}",
                paramset_key=ParamsetKey.VALUES,
                paramset_description={"STATE": {"TYPE": "BOOL"}},
                device_type="TEST",
            )
        await pdr.save()

        probe = _LoopTurnProbe()
        monkeypatch.setattr(
            paramset_module,
            "normalize_paramset_description",
            probe.wrap(real=paramset_module.normalize_paramset_description),
        )
        pdr2 = ParamsetDescriptionRegistry(storage=central.create_paramset_storage(), config_provider=central)
        await probe.run(coro=pdr2.load())

        assert len(probe.seen) == 3
        assert probe.seen[-1] > probe.seen[0], "event loop did not run while paramset descriptions were normalized"
        assert pdr2.has_parameter(
            interface_id="if1", channel_address="DEV:2", paramset_key=ParamsetKey.VALUES, parameter="STATE"
        )

    @pytest.mark.asyncio
    async def test_load_with_caches_disabled(self, tmp_path) -> None:
        """Test that load returns NO_LOAD when caches are disabled."""
        central = _CentralStub("C", str(tmp_path), use_caches=False)
        pdr = ParamsetDescriptionRegistry(
            storage=central.create_paramset_storage(),
            config_provider=central,
        )

        result = await pdr.load()
        assert result == DataOperationResult.NO_LOAD

    @pytest.mark.asyncio
    async def test_remove_device(self, tmp_path) -> None:
        """Test removing device paramset descriptions."""
        central = _CentralStub("C", str(tmp_path))
        pdr = ParamsetDescriptionRegistry(
            storage=central.create_paramset_storage(),
            config_provider=central,
        )

        iface = "if1"
        dev_addr = "D1"
        ch1 = f"{dev_addr}:1"
        ch2 = f"{dev_addr}:2"

        pdr.add(
            interface_id=iface,
            channel_address=ch1,
            paramset_key=ParamsetKey.VALUES,
            paramset_description={"LEVEL": {"TYPE": "FLOAT"}},
            device_type="TEST",
        )
        pdr.add(
            interface_id=iface,
            channel_address=ch2,
            paramset_key=ParamsetKey.VALUES,
            paramset_description={"STATE": {"TYPE": "BOOL"}},
            device_type="TEST",
        )

        class _Dev:
            def __init__(self):
                self.interface_id = iface
                self.address = dev_addr
                self.channels = {ch1: object(), ch2: object()}

        pdr.remove_device(device=_Dev())

        # Channels should be removed
        assert pdr.get_channel_paramset_descriptions(interface_id=iface, channel_address=ch1) == {}
        assert pdr.get_channel_paramset_descriptions(interface_id=iface, channel_address=ch2) == {}

    @pytest.mark.asyncio
    async def test_save_and_load(self, tmp_path) -> None:
        """Test save/load triggers parameter list initialization."""
        central = _CentralStub("C", str(tmp_path))
        pdr = ParamsetDescriptionRegistry(
            storage=central.create_paramset_storage(),
            config_provider=central,
        )

        iface = "if1"
        ch1 = "D1:1"
        pdr.add(
            interface_id=iface,
            channel_address=ch1,
            paramset_key=ParamsetKey.VALUES,
            paramset_description={"LEVEL": {"TYPE": "FLOAT"}},
            device_type="TEST",
        )

        # Save and reload
        assert await pdr.save() in (DataOperationResult.SAVE_SUCCESS, DataOperationResult.NO_SAVE)
        pdc2 = ParamsetDescriptionRegistry(
            storage=central.create_paramset_storage(),
            config_provider=central,
        )
        assert await pdc2.load() in (DataOperationResult.LOAD_SUCCESS, DataOperationResult.NO_LOAD)


class TestSessionRecorder:
    """Test SessionRecorder functionality."""

    @pytest.mark.asyncio
    async def test_activate_deactivate(self, tmp_path) -> None:
        """Test activate/deactivate lifecycle."""
        central = _CentralStub("C", str(tmp_path))
        rec = SessionRecorder(
            central_info=central,
            config_provider=central,
            device_provider=central,
            task_scheduler=central.looper,
            storage_factory=central.storage_factory,
            active=False,
            ttl_seconds=0,
            refresh_on_get=False,
        )

        # Activate
        ok = await rec.activate(on_time=0, auto_save=False, randomize_output=False, use_ts_in_file_name=False)
        assert ok is True
        assert rec.active is True

        # Deactivate
        ok = await rec.deactivate(delay=0, auto_save=False, randomize_output=False, use_ts_in_file_name=False)
        assert ok is True
        assert rec.active is False

    @pytest.mark.asyncio
    async def test_activate_with_delay(self, tmp_path) -> None:
        """Test activate with auto-deactivate delay."""
        central = _CentralStub("C", str(tmp_path))
        rec = SessionRecorder(
            central_info=central,
            config_provider=central,
            device_provider=central,
            task_scheduler=central.looper,
            storage_factory=central.storage_factory,
            active=False,
            ttl_seconds=0,
            refresh_on_get=False,
        )

        # Activate with 1 second delay
        ok = await rec.activate(on_time=1, auto_save=False, randomize_output=False, use_ts_in_file_name=False)
        assert ok is True

        # Should be active
        assert rec.active is True

        # Wait for auto-deactivate
        await asyncio.sleep(1.5)

        # Should be deactivated
        assert rec.active is False

    @pytest.mark.asyncio
    async def test_add_json_rpc_session(self, tmp_path) -> None:
        """Test adding JSON-RPC session data."""
        central = _CentralStub("C", str(tmp_path))
        rec = SessionRecorder(
            central_info=central,
            config_provider=central,
            device_provider=central,
            task_scheduler=central.looper,
            storage_factory=central.storage_factory,
            active=True,
            ttl_seconds=0,
            refresh_on_get=False,
        )

        method = "test.method"
        params = {"x": 1}
        response = {"result": "ok"}

        rec.add_json_rpc_session(method=method, params=params, response=response)

        # Should be retrievable
        result = rec.get(rpc_type=str(RPCType.JSON_RPC), method=method, params=params)
        assert result == response

    @pytest.mark.asyncio
    async def test_add_json_rpc_session_with_exception(self, tmp_path) -> None:
        """Test adding JSON-RPC session with exception."""
        central = _CentralStub("C", str(tmp_path))
        rec = SessionRecorder(
            central_info=central,
            config_provider=central,
            device_provider=central,
            task_scheduler=central.looper,
            storage_factory=central.storage_factory,
            active=True,
            ttl_seconds=0,
            refresh_on_get=False,
        )

        method = "test.method"
        params = {"x": 1}
        exc = ValueError("test error")

        rec.add_json_rpc_session(method=method, params=params, session_exc=exc)

        # Should be stored
        result = rec.get(rpc_type=str(RPCType.JSON_RPC), method=method, params=params)
        assert result is not None

    @pytest.mark.asyncio
    async def test_add_xml_rpc_session(self, tmp_path) -> None:
        """Test adding XML-RPC session data."""
        central = _CentralStub("C", str(tmp_path))
        rec = SessionRecorder(
            central_info=central,
            config_provider=central,
            device_provider=central,
            task_scheduler=central.looper,
            storage_factory=central.storage_factory,
            active=True,
            ttl_seconds=0,
            refresh_on_get=False,
        )

        method = "test.method"
        params = (1, 2, 3)
        response = "ok"

        rec.add_xml_rpc_session(method=method, params=params, response=response)

        # Should be retrievable
        result = rec.get(rpc_type=str(RPCType.XML_RPC), method=method, params=params)
        assert result == response

        # Calls with the id of the registration are not recorded
        for method_with_id in ("clientServerInitialized", "init", "ping"):
            rec.add_xml_rpc_session(method=method_with_id, params=params, response=response)
            assert rec.get(rpc_type=str(RPCType.XML_RPC), method=method_with_id, params=params) is None

    @pytest.mark.asyncio
    async def test_add_xml_rpc_session_with_exception(self, tmp_path) -> None:
        """Test adding XML-RPC session with exception."""
        central = _CentralStub("C", str(tmp_path))
        rec = SessionRecorder(
            central_info=central,
            config_provider=central,
            device_provider=central,
            task_scheduler=central.looper,
            storage_factory=central.storage_factory,
            active=True,
            ttl_seconds=0,
            refresh_on_get=False,
        )

        method = "test.method"
        params = (1, 2)
        exc = RuntimeError("test error")

        rec.add_xml_rpc_session(method=method, params=params, session_exc=exc)

        # Should be stored
        result = rec.get(rpc_type=str(RPCType.XML_RPC), method=method, params=params)
        assert result is not None

    @pytest.mark.asyncio
    async def test_cleanup(self, tmp_path) -> None:
        """Test cleanup removes expired entries."""
        central = _CentralStub("C", str(tmp_path))
        rec = SessionRecorder(
            central_info=central,
            config_provider=central,
            device_provider=central,
            task_scheduler=central.looper,
            storage_factory=central.storage_factory,
            active=True,
            ttl_seconds=0.5,
            refresh_on_get=False,
        )

        rpc_type = str(RPCType.JSON_RPC)
        method = "test.method"

        # Add entries
        rec.set(rpc_type=rpc_type, method=method, params={"x": 1}, response={"v": 1})

        # Wait for expiration
        await asyncio.sleep(1.2)

        # Cleanup should remove expired
        rec.cleanup()

        # Should be empty
        assert rec.get_latest_response_by_method(rpc_type=rpc_type, method=method) == []

    @pytest.mark.asyncio
    async def test_delete_entry(self, tmp_path) -> None:
        """Test deleting specific entry."""
        central = _CentralStub("C", str(tmp_path))
        rec = SessionRecorder(
            central_info=central,
            config_provider=central,
            device_provider=central,
            task_scheduler=central.looper,
            storage_factory=central.storage_factory,
            active=True,
            ttl_seconds=0,
            refresh_on_get=False,
        )

        rpc_type = str(RPCType.JSON_RPC)
        method = "test.method"
        params = {"x": 1}

        # Add entry
        rec.set(rpc_type=rpc_type, method=method, params=params, response={"ok": True})

        # Delete should return True
        assert rec.delete(rpc_type=rpc_type, method=method, params=params) is True

        # Entry should be gone
        assert rec.get(rpc_type=rpc_type, method=method, params=params) is None

        # Deleting again should return False
        assert rec.delete(rpc_type=rpc_type, method=method, params=params) is False

    @pytest.mark.asyncio
    async def test_get_latest_response_by_method(self, tmp_path) -> None:
        """Test getting latest responses by method."""
        central = _CentralStub("C", str(tmp_path))
        rec = SessionRecorder(
            central_info=central,
            config_provider=central,
            device_provider=central,
            task_scheduler=central.looper,
            storage_factory=central.storage_factory,
            active=True,
            ttl_seconds=0,
            refresh_on_get=False,
        )

        rpc_type = str(RPCType.JSON_RPC)
        method = "test.method"

        rec.set(rpc_type=rpc_type, method=method, params={"x": 1}, response={"result": 1})
        rec.set(rpc_type=rpc_type, method=method, params={"x": 2}, response={"result": 2})

        latest = rec.get_latest_response_by_method(rpc_type=rpc_type, method=method)
        assert len(latest) == 2
        # Extract responses
        responses = [r[1] for r in latest]
        assert {"result": 1} in responses
        assert {"result": 2} in responses

    @pytest.mark.asyncio
    async def test_get_latest_response_by_params(self, tmp_path) -> None:
        """Test getting latest response for specific params."""
        central = _CentralStub("C", str(tmp_path))
        rec = SessionRecorder(
            central_info=central,
            config_provider=central,
            device_provider=central,
            task_scheduler=central.looper,
            storage_factory=central.storage_factory,
            active=True,
            ttl_seconds=0,
            refresh_on_get=False,
        )

        rpc_type = str(RPCType.JSON_RPC)
        method = "test.method"
        params = {"x": 1}

        rec.set(rpc_type=rpc_type, method=method, params=params, response={"v": 1})
        rec.set(rpc_type=rpc_type, method=method, params=params, response={"v": 2})

        latest = rec.get_latest_response_by_params(rpc_type=rpc_type, method=method, params=params)
        assert latest == {"v": 2}

    @pytest.mark.asyncio
    async def test_negative_ttl_raises_error(self, tmp_path) -> None:
        """Test that negative TTL raises ValueError."""
        central = _CentralStub("C", str(tmp_path))

        with pytest.raises(ValueError):
            SessionRecorder(
                central_info=central,
                config_provider=central,
                device_provider=central,
                task_scheduler=central.looper,
                storage_factory=central.storage_factory,
                active=False,
                ttl_seconds=-1,
                refresh_on_get=False,
            )

    @pytest.mark.asyncio
    async def test_peek_ts(self, tmp_path) -> None:
        """Test peeking at timestamp without modifying entry."""
        central = _CentralStub("C", str(tmp_path))
        rec = SessionRecorder(
            central_info=central,
            config_provider=central,
            device_provider=central,
            task_scheduler=central.looper,
            storage_factory=central.storage_factory,
            active=True,
            ttl_seconds=0,
            refresh_on_get=False,
        )

        rpc_type = str(RPCType.JSON_RPC)
        method = "test.method"
        params = {"x": 1}

        # No entry yet
        assert rec.peek_ts(rpc_type=rpc_type, method=method, params=params) is None

        # Add entry
        now = datetime.now(tz=UTC)
        rec.set(rpc_type=rpc_type, method=method, params=params, response={"ok": True}, ts=now)

        # Should be able to peek at timestamp
        ts = rec.peek_ts(rpc_type=rpc_type, method=method, params=params)
        assert ts is not None
        assert isinstance(ts, datetime)

    @pytest.mark.asyncio
    async def test_refresh_on_get(self, tmp_path) -> None:
        """Test that refresh_on_get extends TTL."""
        central = _CentralStub("C", str(tmp_path))
        rec = SessionRecorder(
            central_info=central,
            config_provider=central,
            device_provider=central,
            task_scheduler=central.looper,
            storage_factory=central.storage_factory,
            active=True,
            ttl_seconds=10,
            refresh_on_get=True,
        )

        rpc_type = str(RPCType.JSON_RPC)
        method = "test.method"
        params = {"x": 1}

        rec.set(rpc_type=rpc_type, method=method, params=params, response={"ok": True})

        # Get should refresh the entry
        first_get = rec.get(rpc_type=rpc_type, method=method, params=params)
        assert first_get == {"ok": True}

        # Get again should still work (refreshed)
        second_get = rec.get(rpc_type=rpc_type, method=method, params=params)
        assert second_get == {"ok": True}

    @pytest.mark.asyncio
    async def test_repr(self, tmp_path) -> None:
        """Test string representation."""
        central = _CentralStub("C", str(tmp_path))
        rec = SessionRecorder(
            central_info=central,
            config_provider=central,
            device_provider=central,
            task_scheduler=central.looper,
            storage_factory=central.storage_factory,
            active=True,
            ttl_seconds=0,
            refresh_on_get=False,
        )

        repr_str = repr(rec)
        assert "SessionRecorder" in repr_str

    @pytest.mark.asyncio
    async def test_save_and_clear(self, tmp_path) -> None:
        """Test saving to disk and clearing in-memory store."""
        central = _CentralStub("C", str(tmp_path))
        rec = SessionRecorder(
            central_info=central,
            config_provider=central,
            device_provider=central,
            task_scheduler=central.looper,
            storage_factory=central.storage_factory,
            active=True,
            ttl_seconds=0,
            refresh_on_get=False,
        )

        rec.set(rpc_type=str(RPCType.XML_RPC), method="m", params=(1, 2), response=123)

        # Verify data is in store
        assert rec.get(rpc_type=str(RPCType.XML_RPC), method="m", params=(1, 2)) == 123

        # Save
        await rec.save(randomize_output=False, use_ts_in_file_name=True)

        # Files should exist
        session_dir = tmp_path / SUB_DIRECTORY_SESSION
        files = list(session_dir.glob("*.zip"))
        assert files, "Should have saved file"

        # Clear in-memory store (files remain for potential later use)
        await rec.clear()

        # In-memory store should be empty
        assert rec.get(rpc_type=str(RPCType.XML_RPC), method="m", params=(1, 2)) is None

        # File cleanup is done via StorageFactory.cleanup_files(), not clear()
        # Files remain on disk until explicit cleanup
        assert len(list(session_dir.glob("*.zip"))) > 0

    @pytest.mark.asyncio
    async def test_set_and_get_basic(self, tmp_path) -> None:
        """Test basic set and get operations."""
        central = _CentralStub("C", str(tmp_path))
        rec = SessionRecorder(
            central_info=central,
            config_provider=central,
            device_provider=central,
            task_scheduler=central.looper,
            storage_factory=central.storage_factory,
            active=True,
            ttl_seconds=0,
            refresh_on_get=False,
        )

        rpc_type = str(RPCType.JSON_RPC)
        method = "test.method"
        params = {"x": 1}
        response = {"ok": True}

        # No data yet
        assert rec.get(rpc_type=rpc_type, method=method, params=params) is None

        # Set and retrieve
        rec.set(rpc_type=rpc_type, method=method, params=params, response=response)
        assert rec.get(rpc_type=rpc_type, method=method, params=params) == response

    @pytest.mark.asyncio
    async def test_ttl_expiration(self, tmp_path) -> None:
        """Test that entries expire after TTL."""
        central = _CentralStub("C", str(tmp_path))
        rec = SessionRecorder(
            central_info=central,
            config_provider=central,
            device_provider=central,
            task_scheduler=central.looper,
            storage_factory=central.storage_factory,
            active=True,
            ttl_seconds=0.5,
            refresh_on_get=False,
        )

        rpc_type = str(RPCType.JSON_RPC)
        method = "test.method"
        params = {"x": 1}

        # Set with explicit timestamp
        now_dt = datetime.now(tz=UTC)
        rec.set(rpc_type=rpc_type, method=method, params=params, response={"ok": True}, ts=now_dt)

        # Should be retrievable immediately
        assert rec.get(rpc_type=rpc_type, method=method, params=params) == {"ok": True}

        # After TTL, should be gone
        await asyncio.sleep(1.2)
        assert rec.get(rpc_type=rpc_type, method=method, params=params) is None


class TestCleanupFiles:
    """Test cleanup_files functionality."""

    @pytest.mark.asyncio
    async def test_cleanup_files_schedules_deletion(self, tmp_path) -> None:
        """Test that cleanup_files schedules file deletion."""
        central_name = "Test Central"

        # Create dummy files
        cache_dir = tmp_path / SUB_DIRECTORY_CACHE
        session_dir = tmp_path / SUB_DIRECTORY_SESSION
        cache_dir.mkdir(parents=True, exist_ok=True)
        session_dir.mkdir(parents=True, exist_ok=True)
        (cache_dir / f"{central_name.lower().replace(' ', '-')}_devices.json").write_text("{}", encoding="utf-8")
        (session_dir / f"{central_name.lower().replace(' ', '-')}_rec.json").write_text("{}", encoding="utf-8")

        cleanup_files(central_name=central_name, storage_directory=str(tmp_path))
        await asyncio.sleep(0.1)  # Give executor time to run

        # Directories should still exist
        assert cache_dir.exists()
        assert session_dir.exists()
