# SPDX-License-Identifier: MIT
# Copyright (c) 2021-2026
"""
Contract tests for the device callbacks of the backend.

STABILITY GUARANTEE
-------------------
A callback says that something changed. What the devices are is only taken from the
answers of the backend:

1. ``deleteDevices`` removes a device only when the backend no longer lists it.
2. ``updateDevice``, ``readdedDevice`` and ``replaceDevice`` replace a device only with
   new descriptions in hand. Without an answer, device and cache stay as they are.
3. A callback of one interface does not touch the devices of another one.
4. A device that has to be confirmed by the user is one the backend lists.
"""

from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from aiohomematic.central.coordinators import device as device_module
from aiohomematic.central.events import DeviceLifecycleEvent, DeviceLifecycleEventType

from tests.helpers.backend_devices import deleted_at_backend

DEVICE_ADDRESS = "VCU2128127"
OTHER_DEVICE_ADDRESS = "VCU6354483"
TEST_DEVICES: set[str] = {DEVICE_ADDRESS, OTHER_DEVICE_ADDRESS}

pytestmark = [
    pytest.mark.parametrize(
        ("address_device_translation", "do_mock_client", "ignore_devices_on_create", "un_ignore_list"),
        [(TEST_DEVICES, True, None, None)],
    )
]


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ask the backend three times without a pause."""
    monkeypatch.setattr(device_module, "_CONFIRMATION_DELAYS", (0.0, 0.0, 0.0), raising=False)


@pytest.fixture
def setup(central_client_factory_with_homegear_client: Any) -> tuple[Any, Any, str, str]:
    """Return central, client, interface id and the state of the caches."""
    central, client, _ = central_client_factory_with_homegear_client
    interface_id = central.device_coordinator.get_device(address=DEVICE_ADDRESS).interface_id
    return central, client, interface_id, _state(central=central)


def _state(*, central: Any) -> str:
    """Return the known devices and the content of the caches."""
    return repr(
        (
            sorted(device.address for device in central.device_registry.devices),
            central.cache_coordinator.device_descriptions.content_hash,
            central.cache_coordinator.paramset_descriptions.content_hash,
        )
    )


class TestDeleteDevicesContract:
    """deleteDevices is checked against the list of the backend."""

    async def test_deleted_device_disappears(self, setup: tuple[Any, Any, str, str]) -> None:
        """CONTRACT: A device the backend no longer lists is removed, the others stay."""
        central, _, interface_id, _ = setup
        with deleted_at_backend(central=central, interface_id=interface_id, addresses=[DEVICE_ADDRESS]):
            await central.device_coordinator.delete_devices(interface_id=interface_id, addresses=(DEVICE_ADDRESS,))
        assert [device.address for device in central.device_registry.devices] == [OTHER_DEVICE_ADDRESS]

    async def test_deletion_that_shows_later(self, setup: tuple[Any, Any, str, str]) -> None:
        """CONTRACT: The callback may arrive before the backend has carried out the deletion."""
        central, client, interface_id, _ = setup
        everything = await client.list_devices()
        with deleted_at_backend(central=central, interface_id=interface_id, addresses=[DEVICE_ADDRESS]) as mock:
            mock.side_effect = [everything, None, mock.return_value]
            await central.device_coordinator.delete_devices(interface_id=interface_id, addresses=(DEVICE_ADDRESS,))
        assert central.device_coordinator.get_device(address=DEVICE_ADDRESS) is None

    async def test_listed_device_stays(self, setup: tuple[Any, Any, str, str]) -> None:
        """CONTRACT: A device the backend still lists stays, and no removal is announced."""
        central, _, interface_id, state = setup
        events: list[DeviceLifecycleEvent] = []
        central.event_bus.subscribe(event_type=DeviceLifecycleEvent, event_key=None, handler=events.append)
        await central.device_coordinator.delete_devices(interface_id=interface_id, addresses=(DEVICE_ADDRESS,))
        assert _state(central=central) == state
        assert not [event for event in events if event.event_type is DeviceLifecycleEventType.REMOVED]

    async def test_no_answer(self, setup: tuple[Any, Any, str, str]) -> None:
        """CONTRACT: Without an answer of the backend the device stays."""
        central, _, interface_id, state = setup
        with deleted_at_backend(central=central, interface_id=interface_id, addresses=[DEVICE_ADDRESS]) as mock:
            mock.return_value = None
            await central.device_coordinator.delete_devices(interface_id=interface_id, addresses=(DEVICE_ADDRESS,))
        assert mock.await_count == 3
        assert _state(central=central) == state

    async def test_other_interface(self, setup: tuple[Any, Any, str, str]) -> None:
        """CONTRACT: An interface can only delete its own devices."""
        central, _, _, state = setup
        await central.device_coordinator.delete_devices(interface_id="other-interface", addresses=(DEVICE_ADDRESS,))
        assert _state(central=central) == state

    async def test_user_request_does_not_ask(self, setup: tuple[Any, Any, str, str]) -> None:
        """CONTRACT: delete_device() is the decision of the user and removes the device at once."""
        central, _, interface_id, _ = setup
        await central.device_coordinator.delete_device(interface_id=interface_id, device_address=DEVICE_ADDRESS)
        assert central.device_coordinator.get_device(address=DEVICE_ADDRESS) is None


class TestReloadContract:
    """Devices are only replaced with new descriptions in hand."""

    @pytest.mark.parametrize("method", ["update_device", "readd_device", "replace_device"])
    async def test_no_answer(self, setup: tuple[Any, Any, str, str], method: str) -> None:
        """CONTRACT: Without descriptions from the backend device and cache stay."""
        central, client, interface_id, state = setup
        arguments = {
            "update_device": {"device_address": DEVICE_ADDRESS},
            "readd_device": {"device_addresses": (DEVICE_ADDRESS,)},
            "replace_device": {"old_device_address": DEVICE_ADDRESS, "new_device_address": "VCU0000001"},
        }[method]
        with (
            patch.object(client, "get_device_description", new=AsyncMock(return_value=None)),
            patch.object(client, "get_all_device_descriptions", new=AsyncMock(return_value=())),
            patch.object(client, "list_devices", new=AsyncMock(return_value=None)) as list_devices,
        ):
            await getattr(central.device_coordinator, method)(interface_id=interface_id, **arguments)
        assert _state(central=central) == state
        list_devices.assert_not_called()

    async def test_other_interface(self, setup: tuple[Any, Any, str, str]) -> None:
        """CONTRACT: The device of another interface stays the same object."""
        central, client, interface_id, _ = setup
        device = central.device_coordinator.get_device(address=DEVICE_ADDRESS)
        descriptions = await client.get_all_device_descriptions(device_address=DEVICE_ADDRESS)
        assert descriptions
        with patch.object(device, "_interface_id", "other-interface"):
            await central.device_coordinator.update_device(interface_id=interface_id, device_address=DEVICE_ADDRESS)
        assert central.device_coordinator.get_device(address=DEVICE_ADDRESS) is device


class TestDelayedDevicesContract:
    """With delay_new_device_creation the user is only asked about devices of the backend."""

    async def test_repeated_and_unknown_devices(self, setup: tuple[Any, Any, str, str]) -> None:
        """CONTRACT: One entry per address with the description of the backend, unknown ones are dropped."""
        central, client, interface_id, _ = setup
        listed = tuple(
            desc for desc in await client.list_devices() if DEVICE_ADDRESS in (desc["ADDRESS"], desc.get("PARENT"))
        )
        await central.device_coordinator.delete_device(interface_id=interface_id, device_address=DEVICE_ADDRESS)
        reported = (*({**desc, "TYPE": "reported"} for desc in listed), {"ADDRESS": "VCU9999999", "TYPE": "x"})
        with (
            patch.object(central.config, "delay_new_device_creation", True),
            patch.object(client, "list_devices", new=AsyncMock(return_value=listed)),
        ):
            for _ in range(2):
                await central.device_coordinator.add_new_devices(
                    interface_id=interface_id, device_descriptions=reported
                )
        delayed = central.device_coordinator._delayed_device_descriptions[interface_id]
        assert list(delayed) == [DEVICE_ADDRESS]
        entries = list(delayed[DEVICE_ADDRESS].values())
        assert sorted(desc["ADDRESS"] for desc in entries) == sorted(desc["ADDRESS"] for desc in listed)
        assert not [desc for desc in entries if desc["TYPE"] == "reported"]
