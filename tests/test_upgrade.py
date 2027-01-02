# SPDX-License-Identifier: MIT
# Copyright (c) 2021-2026
"""An update of the library on the files of a former release: nothing the user had may get lost."""

from __future__ import annotations

import asyncio
from collections.abc import Generator
import hashlib
import json
from pathlib import Path
import time
from typing import Final
import zipfile

import pytest

from aiohomematic.central import CentralConfig, CentralUnit
from aiohomematic.client import InterfaceConfig
from aiohomematic.const import DeviceTriggerEventType, Interface
from aiohomematic.store import PARAMSET_PATCHES
from aiohomematic.store.persistent import ParamsetDescriptionRegistry
from aiohomematic_test_support import const

from tests.helpers.godevccu_process import GodevccuProcess, find_godevccu_binary

_FIXTURES: Final = Path(__file__).parent / "fixtures" / "upgrade"
# As the former release was configured, see README.md of the fixtures
_CENTRAL_NAME: Final = "CCU Upgrade"
_CENTRAL_ID: Final = "entry-0001"
_DEVICES: Final = "HmIP-BWTH,HmIP-eTRV-2,HM-Sec-SC-2,HmIP-BSM,HM-LC-Bl1PBU-FM,HmIP-WRC2"

# Schema version of the stored paramset descriptions -> digest of the patches applied before storing
_PATCHES_OF_SCHEMA_VERSION: Final = {4: "14303afbe2f0f3f0"}


@pytest.fixture(scope="module")
def ccu(tmp_path_factory: pytest.TempPathFactory) -> Generator[GodevccuProcess]:
    """Run a godevccu with the devices of the fixtures."""
    process = GodevccuProcess(
        binary=find_godevccu_binary(),
        args=[
            *("-mode", "openccu", "-host", const.CCU_HOST, "-xml-rpc-port", "0", "-json-rpc-port", "0"),
            *("-username", const.CCU_USERNAME, "-password", const.CCU_PASSWORD, "-auth=true", "-defaults"),
            *("-devices", _DEVICES),
        ],
        work_dir=tmp_path_factory.mktemp("godevccu_upgrade"),
    )
    process.start()
    try:
        yield process
    finally:
        process.stop()


def _patches_digest() -> str:
    """Return a digest of everything the patches change."""
    changes = sorted(
        repr((patch.device_type, patch.channel_no, patch.paramset_key, patch.parameter, sorted(patch.patches.items())))
        for patch in PARAMSET_PATCHES
    )
    return hashlib.sha256("\n".join(changes).encode()).hexdigest()[:16]


def _unique_ids(*, central: CentralUnit) -> set[str]:
    """Return the unique ids of everything that belongs to devices, as they were collected from the former release."""
    unique_ids = {
        group.unique_id for group in central.query_facade.get_event_groups(event_type=DeviceTriggerEventType.KEYPRESS)
    }
    for device in central.device_registry.devices:
        unique_ids |= {data_point.unique_id for data_point in device.get_data_points(exclude_no_create=False)}
        for channel in device.channels.values():
            unique_ids.add(channel.unique_id)
            unique_ids |= {event.unique_id for event in channel.generic_events}
    return unique_ids


@pytest.mark.asyncio
@pytest.mark.parametrize("version", sorted(path.stem for path in _FIXTURES.glob("*.zip")))
async def test_entities_survive_an_upgrade(ccu: GodevccuProcess, tmp_path: Path, version: str) -> None:
    """All data points of the former release are there with their unique ids."""
    with zipfile.ZipFile(_FIXTURES / f"{version}.zip") as archive:
        archive.extractall(tmp_path)
    former_ids = set(json.loads((tmp_path / "unique_ids.json").read_text()))

    central = await CentralConfig(
        name=_CENTRAL_NAME,
        host=const.CCU_HOST,
        username=const.CCU_USERNAME,
        password=const.CCU_PASSWORD,
        central_id=_CENTRAL_ID,
        interface_configs={
            InterfaceConfig(central_name=_CENTRAL_NAME, interface=Interface.BIDCOS_RF, port=ccu.ports["xmlrpc"])
        },
        json_port=ccu.ports["jsonrpc"],
        storage_directory=str(tmp_path),
    ).create_central()
    await central.start()
    try:
        deadline = time.monotonic() + 20
        while len(central.device_registry.devices) < len(_DEVICES.split(",")):
            assert time.monotonic() < deadline, "no devices"
            await asyncio.sleep(0.05)
        unique_ids = _unique_ids(central=central)
        assert former_ids - unique_ids == set()
    finally:
        await central.stop()


def test_changed_patches_raise_the_schema_version() -> None:
    """
    Patches are applied before the descriptions are stored.

    A changed patch without a new schema version only reaches new installations: the others keep the
    descriptions they have stored. Raise ParamsetDescriptionRegistry.SCHEMA_VERSION, then add the digest here.
    """
    assert _PATCHES_OF_SCHEMA_VERSION.get(ParamsetDescriptionRegistry.SCHEMA_VERSION) == _patches_digest()
