# SPDX-License-Identifier: MIT
# Copyright (c) 2021-2026
"""Start, stop and removal against godevccu: nothing of a stopped central or a removed device may stay."""

from __future__ import annotations

import asyncio
from collections.abc import Generator
import gc
import json
from pathlib import Path
import time
from typing import Any
from unittest.mock import AsyncMock, patch
import weakref

import pytest

from aiohomematic.central import CentralConfig, CentralUnit
from aiohomematic.central.coordinators import device as device_coordinator
from aiohomematic.client import InterfaceConfig
from aiohomematic.client.backends.ccu import CcuBackend
from aiohomematic.const import FILE_DEVICES, FILE_PARAMSETS, SUB_DIRECTORY_CACHE, Interface, ParamsetKey
from aiohomematic.exceptions import NoConnectionException
from aiohomematic.model.device import Device
from aiohomematic_test_support import const

from tests.helpers.godevccu_process import GodevccuProcess, find_godevccu_binary

_CENTRAL_NAME = "test-lifecycle"
_DEVICES = "HmIP-BWTH,HmIP-eTRV-2,HmIP-BSM"


@pytest.fixture(scope="module")
def godevccu_lifecycle(tmp_path_factory: pytest.TempPathFactory) -> Generator[GodevccuProcess]:
    """Run an own godevccu (openccu mode, ephemeral ports) with a few devices."""
    process = GodevccuProcess(
        binary=find_godevccu_binary(),
        args=[
            "-mode",
            "openccu",
            "-host",
            const.CCU_HOST,
            "-xml-rpc-port",
            "0",
            "-json-rpc-port",
            "0",
            "-username",
            const.CCU_USERNAME,
            "-password",
            const.CCU_PASSWORD,
            "-auth=true",
            "-defaults",
            "-devices",
            _DEVICES,
        ],
        work_dir=tmp_path_factory.mktemp("godevccu_lifecycle"),
    )
    process.start()
    try:
        yield process
    finally:
        process.stop()


async def _start_central(
    *, process: GodevccuProcess, storage_directory: Path, min_devices: int = len(_DEVICES.split(","))
) -> CentralUnit:
    """Start a central and wait for its devices."""
    storage_directory.mkdir(exist_ok=True)
    central = await CentralConfig(
        name=_CENTRAL_NAME,
        host=const.CCU_HOST,
        username=const.CCU_USERNAME,
        password=const.CCU_PASSWORD,
        central_id="test-lifecycle-123",
        interface_configs={
            InterfaceConfig(central_name=_CENTRAL_NAME, interface=Interface.BIDCOS_RF, port=process.ports["xmlrpc"]),
        },
        json_port=process.ports["jsonrpc"],
        program_markers=(),
        sysvar_markers=(),
        storage_directory=str(storage_directory),
    ).create_central()
    await central.start()
    deadline = time.monotonic() + 20
    while len(central.device_registry.devices) < min_devices:
        assert time.monotonic() < deadline, "no devices"
        await asyncio.sleep(0.05)
    return central


async def _start_and_stop(*, process: GodevccuProcess, storage_directory: Path) -> CentralUnit:
    """Return a central that wrote its caches."""
    central = await _start_central(process=process, storage_directory=storage_directory)
    await central.stop()
    return central


def _unique_ids(central: CentralUnit) -> dict[str, set[str]]:  # kwonly: disable
    """Return the unique ids of the data points per device."""
    return {
        device.address: {data_point.unique_id for data_point in device.get_data_points()}
        for device in central.device_registry.devices
    }


def _count_devices() -> int:
    """Return the number of devices in memory. A device has slots and takes no weak reference."""
    return sum(type(obj) is Device for obj in gc.get_objects())


async def _is_collected(ref: weakref.ref[object]) -> bool:
    """Return if the object is gone after a garbage collection."""
    for _ in range(20):
        gc.collect()
        if ref() is None:
            return True
        await asyncio.sleep(0.05)
    return False


class TestLifecycle:
    """Test what remains after a stop and after a removal."""

    @pytest.mark.asyncio
    async def test_removed_device_is_released(self, godevccu_lifecycle: GodevccuProcess, tmp_path: Path) -> None:
        """A removed device is garbage while the central goes on."""
        gc.collect()
        before = _count_devices()
        central = await _start_central(process=godevccu_lifecycle, storage_directory=tmp_path)
        try:
            for address in [device.address for device in central.device_registry.devices]:
                device = central.device_coordinator.get_device(address=address)
                assert device is not None
                await central.device_coordinator.remove_device(device=device)
                del device
            # the callback that created the devices may still read their values
            for _ in range(200):
                gc.collect()
                if (left := _count_devices() - before) <= 0:
                    break
                await asyncio.sleep(0.05)
            assert left <= 0, f"{left} removed device(s) still referenced"
        finally:
            await central.stop()

    @pytest.mark.asyncio
    async def test_stop_right_after_start_ends_the_scheduler(
        self, godevccu_lifecycle: GodevccuProcess, tmp_path: Path
    ) -> None:
        """No task of the central runs on, even if the stop follows the start at once."""
        before = asyncio.all_tasks()
        # the second start finds the devices in the cache and is complete when start() returns
        for _ in range(2):
            central = await _start_central(process=godevccu_lifecycle, storage_directory=tmp_path)
            await central.stop()
        await asyncio.sleep(0.1)
        assert {
            coro.__qualname__ for task in asyncio.all_tasks() - before if (coro := task.get_coro()) is not None
        } <= {"RequestHandler.start"}

    @pytest.mark.asyncio
    async def test_stopped_central_is_released(self, godevccu_lifecycle: GodevccuProcess, tmp_path: Path) -> None:
        """Each start and stop leaves no central behind."""
        for _ in range(3):
            central = await _start_central(process=godevccu_lifecycle, storage_directory=tmp_path)
            await asyncio.sleep(0.2)
            await central.stop()
            ref = weakref.ref(central)
            del central
            assert await _is_collected(ref), "the stopped central is still referenced"


class TestIncompleteData:
    """Test what becomes of devices whose data was not complete or not current at the last start."""

    @pytest.mark.asyncio
    async def test_deleted_while_it_is_only_cached(self, godevccu_lifecycle: GodevccuProcess, tmp_path: Path) -> None:
        """The backend reports a deletion before the devices are built from the cache."""
        central = await _start_central(process=godevccu_lifecycle, storage_directory=tmp_path)
        try:
            client = central.client_coordinator.clients[0]
            device = central.device_registry.devices[0]
            await central.device_registry.remove_device(device_address=device.address)
            listed = tuple(
                description
                for description in await client.list_devices() or ()
                if device.address not in (description["ADDRESS"], description.get("PARENT"))
            )
            with patch.object(type(client), "list_devices", AsyncMock(return_value=listed)):
                await central.device_coordinator.delete_devices(
                    interface_id=client.interface_id, addresses=(device.address,)
                )
            assert not central.cache_coordinator.device_descriptions.has_address(
                interface_id=client.interface_id, address=device.address
            )
        finally:
            await central.stop()

    @pytest.mark.asyncio
    async def test_no_answer_while_a_device_is_read(self, godevccu_lifecycle: GodevccuProcess, tmp_path: Path) -> None:
        """A device without an answer is not built without its parameters, but later and complete."""
        reference = _unique_ids(await _start_and_stop(process=godevccu_lifecycle, storage_directory=tmp_path / "a"))
        answers = 0
        get_paramset_description = CcuBackend.get_paramset_description

        async def fail_for_a_while(self: CcuBackend, *, channel_address: str, paramset_key: ParamsetKey) -> Any:
            nonlocal answers
            answers += 1
            if 5 < answers <= 15:
                raise NoConnectionException("no answer")
            return await get_paramset_description(self, channel_address=channel_address, paramset_key=paramset_key)

        with (
            patch.object(device_coordinator, "_INCOMPLETE_DEVICES_RETRY_INTERVAL", 1.0),
            patch.object(CcuBackend, "get_paramset_description", fail_for_a_while),
        ):
            central = await _start_central(
                process=godevccu_lifecycle, storage_directory=tmp_path / "b", min_devices=len(reference) - 1
            )
            try:
                unique_ids = _unique_ids(central)
                assert unique_ids == {address: reference[address] for address in unique_ids}
                deadline = time.monotonic() + 15
                while _unique_ids(central) != reference:
                    assert time.monotonic() < deadline, "the devices were not completed"
                    await asyncio.sleep(0.1)
            finally:
                await central.stop()

    @pytest.mark.asyncio
    async def test_paramsets_missing_in_the_cache(self, godevccu_lifecycle: GodevccuProcess, tmp_path: Path) -> None:
        """A device whose paramset descriptions were never saved gets them at the next start."""
        reference = _unique_ids(await _start_and_stop(process=godevccu_lifecycle, storage_directory=tmp_path))
        path = next((tmp_path / SUB_DIRECTORY_CACHE).glob(f"*{FILE_PARAMSETS}.json"))
        content = json.loads(path.read_text())
        interface = next(value for key, value in content.items() if key != "_schema_version")
        address = next(iter(reference))
        for channel_address in [key for key in interface if key.split(":")[0] == address]:
            del interface[channel_address]
        path.write_text(json.dumps(content))
        assert _unique_ids(await _start_and_stop(process=godevccu_lifecycle, storage_directory=tmp_path)) == reference

    @pytest.mark.asyncio
    async def test_updated_while_nobody_listened(self, godevccu_lifecycle: GodevccuProcess, tmp_path: Path) -> None:
        """A device with another version than the cached one is read again."""
        await _start_and_stop(process=godevccu_lifecycle, storage_directory=tmp_path)
        cache = tmp_path / SUB_DIRECTORY_CACHE
        path = next(cache.glob(f"*{FILE_DEVICES}.json"))
        content = json.loads(path.read_text())
        interface_id, descriptions = next((key, value) for key, value in content.items() if key != "_schema_version")
        device = next(description for description in descriptions if description["CHILDREN"])
        version, device["VERSION"] = device["VERSION"], device["VERSION"] + 1
        path.write_text(json.dumps(content))

        central = await _start_central(process=godevccu_lifecycle, storage_directory=tmp_path)
        try:
            client = central.client_coordinator.clients[0]
            outdated = central.device_registry.get_device(address=device["ADDRESS"])
            # the simulator only reports unknown devices, rfd also those with another version
            await central.device_coordinator.add_new_devices(
                interface_id=interface_id, device_descriptions=await client.list_devices() or ()
            )
            description = central.cache_coordinator.device_descriptions.get_device_description(
                interface_id=interface_id, address=device["ADDRESS"]
            )
            assert description["VERSION"] == version
            reloaded = central.device_registry.get_device(address=device["ADDRESS"])
            assert reloaded is not None
            assert reloaded is not outdated
        finally:
            await central.stop()
