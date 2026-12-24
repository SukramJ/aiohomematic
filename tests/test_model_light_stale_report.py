# SPDX-License-Identifier: MIT
# Copyright (c) 2021-2026
"""
Tests for HmIP dimmers whose previous level is reported again after a command.

The recorded sequence of an HmIP-DRG-DALI group channel is: setValue LEVEL=0.8, about 20 ms later
an event with the old LEVEL=0.0, and 0.7 s to 2.6 s later the event with LEVEL=0.8.
"""

from typing import cast
from unittest.mock import AsyncMock

import pytest

from aiohomematic.model.custom import CustomDpDimmer
from aiohomematic_test_support import const
from aiohomematic_test_support.helper import get_prepared_custom_data_point

TEST_DEVICES: set[str] = {"VCU0000098", "VCU1399816", "VCU7338277"}

_DALI = ("VCU7338277", 36)
_HMIP_DIMMER = ("VCU1399816", 4)

# pylint: disable=protected-access

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.parametrize(
        ("address_device_translation", "do_mock_client", "ignore_devices_on_create", "un_ignore_list"),
        [(TEST_DEVICES, True, None, None)],
    ),
]


async def _report_level(central, light: CustomDpDimmer, level: float) -> None:  # kwonly: disable
    """Report a LEVEL of the light's channel."""
    await central.event_coordinator.data_point_event(
        interface_id=const.INTERFACE_ID, channel_address=light.channel.address, parameter="LEVEL", value=level
    )


def _get_light(central, mock_client, address: str, channel_no: int) -> CustomDpDimmer:  # kwonly: disable
    """Return the light; its backend accepts commands without reporting the new value at once."""
    mock_client._backend.set_value = AsyncMock()
    return cast(CustomDpDimmer, get_prepared_custom_data_point(central, address, channel_no))


def _sent_levels(mock_client) -> list[float]:  # kwonly: disable
    """Return the levels sent to the backend."""
    return [
        c.kwargs["value"]
        for c in mock_client.method_calls
        if c[0] == "set_value" and c.kwargs.get("parameter") == "LEVEL"
    ]


@pytest.mark.parametrize(("address", "channel_no"), [_DALI, _HMIP_DIMMER])
class TestStaleReport:
    """Tests for a report of the previous level while a command is unconfirmed."""

    async def test_command_after_stale_report_is_sent(
        self, central_client_factory_with_homegear_client, address: str, channel_no: int
    ) -> None:
        """A turn_off before the confirmation of the turn_on must reach the backend."""
        central, mock_client, _ = central_client_factory_with_homegear_client
        light = _get_light(central, mock_client, address, channel_no)
        await _report_level(central, light, 0.0)

        await light.turn_on(brightness=204)
        await _report_level(central, light, 0.0)
        await light.turn_off()
        assert _sent_levels(mock_client) == [0.8, 0.0]
        assert light.is_on is False

        # The late confirmation of the turn_on is outdated as well.
        await _report_level(central, light, 0.8)
        assert light.is_on is False
        await _report_level(central, light, 0.0)
        assert light.is_on is False
        assert light._dp_level.is_optimistic is False

    async def test_different_level_is_accepted(
        self, central_client_factory_with_homegear_client, address: str, channel_no: int
    ) -> None:
        """A level that is neither the target nor outdated is the state of the device."""
        central, mock_client, _ = central_client_factory_with_homegear_client
        light = _get_light(central, mock_client, address, channel_no)
        await _report_level(central, light, 0.0)

        await light.turn_on(brightness=204)
        await _report_level(central, light, 0.0)
        await _report_level(central, light, 0.5)
        assert light._dp_level.is_optimistic is False
        assert light._dp_level.value == 0.5

    async def test_quick_commands_before_any_report(
        self, central_client_factory_with_homegear_client, address: str, channel_no: int
    ) -> None:
        """Reports of superseded commands must not replace the last target."""
        central, mock_client, _ = central_client_factory_with_homegear_client
        light = _get_light(central, mock_client, address, channel_no)
        await _report_level(central, light, 0.0)

        await light.turn_on(brightness=204)
        await light.turn_off()
        assert _sent_levels(mock_client) == [0.8, 0.0]
        for level in (0.0, 0.8, 0.8):
            await _report_level(central, light, level)
            assert light.is_on is False
        await _report_level(central, light, 0.0)
        assert light.is_on is False
        assert light._dp_level.is_optimistic is False

    async def test_rollback_restores_reported_level(
        self, central_client_factory_with_homegear_client, address: str, channel_no: int
    ) -> None:
        """Without a confirmation the rollback ends with the level reported last."""
        central, mock_client, _ = central_client_factory_with_homegear_client
        light = _get_light(central, mock_client, address, channel_no)
        await _report_level(central, light, 0.0)

        await light.turn_on(brightness=204)
        await _report_level(central, light, 0.0)
        await light.turn_off()
        await _report_level(central, light, 0.8)
        # The timer is still armed and does what its callback does here.
        assert light._dp_level._optimistic._timeout_handle is not None
        light._dp_level.rollback_optimistic_value(reason="timeout")
        assert light._dp_level.value == 0.8
        assert light.is_on is True

    @pytest.mark.parametrize(("start", "target"), [(0.0, 0.8), (0.8, 0.0)])
    async def test_state_does_not_flip_back(
        self,
        central_client_factory_with_homegear_client,
        address: str,
        channel_no: int,
        start: float,
        target: float,
    ) -> None:
        """The commanded state stays until the backend confirms it."""
        central, mock_client, _ = central_client_factory_with_homegear_client
        light = _get_light(central, mock_client, address, channel_no)
        await _report_level(central, light, start)

        if target:
            await light.turn_on(brightness=204)
        else:
            await light.turn_off()
        for level in (start, start, target):
            await _report_level(central, light, level)
            assert light._dp_level.value == target
            assert light.is_on is bool(target)
        assert light._dp_level.is_optimistic is False


class TestOtherDevices:
    """Tests for devices that keep the previous behaviour."""

    async def test_rf_dimmer_accepts_first_report(self, central_client_factory_with_homegear_client) -> None:
        """An RF dimmer takes over the first reported LEVEL, it has its own protection."""
        central, mock_client, _ = central_client_factory_with_homegear_client
        light = _get_light(central, mock_client, "VCU0000098", 1)
        await _report_level(central, light, 0.0)
        await light.turn_on(brightness=204)
        await _report_level(central, light, 0.0)
        assert light._dp_level.is_optimistic is False
