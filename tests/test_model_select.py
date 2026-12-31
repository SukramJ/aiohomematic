# SPDX-License-Identifier: MIT
# Copyright (c) 2021-2026
"""Tests for select data points of aiohomematic."""

from typing import cast
from unittest.mock import call

import pytest

from aiohomematic.client import CommandPriority
from aiohomematic.const import DataPointUsage, ParamsetKey
from aiohomematic.exceptions import ValidationException
from aiohomematic.model.generic import DpSelect
from aiohomematic.model.hub import SysvarDpSelect
from aiohomematic_test_support import const

TEST_DEVICES: set[str] = {"VCU6354483"}

# pylint: disable=protected-access


class TestGenericSelect:
    """Tests for generic select data points."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        (
            "address_device_translation",
            "do_mock_client",
            "ignore_devices_on_create",
            "un_ignore_list",
        ),
        [
            (TEST_DEVICES, True, None, None),
        ],
    )
    async def test_hmselect_basic_operations(self, central_client_factory_with_homegear_client) -> None:
        """Test basic HmSelect operations."""
        central, _mock_client, _ = central_client_factory_with_homegear_client
        select: DpSelect = cast(
            DpSelect,
            central.query_facade.get_generic_data_point(channel_address="VCU6354483:1", parameter="WINDOW_STATE"),
        )
        assert select.usage == DataPointUsage.NO_CREATE
        assert select.unit is None
        assert select.min == "CLOSED"
        assert select.max == "OPEN"
        assert select.values == ("CLOSED", "OPEN")
        assert select.value == "CLOSED"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        (
            "address_device_translation",
            "do_mock_client",
            "ignore_devices_on_create",
            "un_ignore_list",
        ),
        [
            (TEST_DEVICES, True, None, None),
        ],
    )
    @pytest.mark.parametrize(
        ("raw_min", "raw_max", "expected_value"),
        [
            (0, 1, 1),
            ("0", "1", 1),
            ("CLOSED", "OPEN", "OPEN"),
        ],
    )
    async def test_hmselect_enum_index_by_bounds(
        self,
        central_client_factory_with_homegear_client,
        raw_min: int | str,
        raw_max: int | str,
        expected_value: int | str,
    ) -> None:
        """Send an ENUM as index when MIN is an index, also when the CCU returns it as a string."""
        central, mock_client, _ = central_client_factory_with_homegear_client
        select: DpSelect = cast(
            DpSelect,
            central.query_facade.get_generic_data_point(channel_address="VCU6354483:1", parameter="WINDOW_STATE"),
        )
        select._assign_parameter_data(
            parameter_data={
                "TYPE": "ENUM",
                "VALUE_LIST": ["CLOSED", "OPEN"],
                "MIN": raw_min,
                "MAX": raw_max,
                "DEFAULT": raw_min,
                "FLAGS": 1,
                "OPERATIONS": 7,
            }
        )

        await select.send_value(value="OPEN")
        assert mock_client.method_calls[-1] == call.set_value(
            channel_address="VCU6354483:1",
            paramset_key=ParamsetKey.VALUES,
            parameter="WINDOW_STATE",
            value=expected_value,
            priority=CommandPriority.HIGH,
            retry=True,
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        (
            "address_device_translation",
            "do_mock_client",
            "ignore_devices_on_create",
            "un_ignore_list",
        ),
        [
            (TEST_DEVICES, True, None, None),
        ],
    )
    async def test_hmselect_invalid_value(self, central_client_factory_with_homegear_client) -> None:
        """Test sending invalid value."""
        central, _mock_client, _ = central_client_factory_with_homegear_client
        select: DpSelect = cast(
            DpSelect,
            central.query_facade.get_generic_data_point(channel_address="VCU6354483:1", parameter="WINDOW_STATE"),
        )

        # do not write. value above max
        with pytest.raises(ValidationException):
            await select.send_value(value=3)
        assert select.value == "CLOSED"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        (
            "address_device_translation",
            "do_mock_client",
            "ignore_devices_on_create",
            "un_ignore_list",
        ),
        [
            (TEST_DEVICES, True, None, None),
        ],
    )
    async def test_hmselect_no_update_when_same_value(self, central_client_factory_with_homegear_client) -> None:
        """Test that no update is sent when value is same."""
        central, mock_client, _ = central_client_factory_with_homegear_client
        select: DpSelect = cast(
            DpSelect,
            central.query_facade.get_generic_data_point(channel_address="VCU6354483:1", parameter="WINDOW_STATE"),
        )

        await select.send_value(value=1)
        call_count = len(mock_client.method_calls)
        await select.send_value(value=1)
        assert call_count == len(mock_client.method_calls)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        (
            "address_device_translation",
            "do_mock_client",
            "ignore_devices_on_create",
            "un_ignore_list",
        ),
        [
            (TEST_DEVICES, True, None, None),
        ],
    )
    async def test_hmselect_send_value_by_int(self, central_client_factory_with_homegear_client) -> None:
        """Test sending value by integer index."""
        central, mock_client, _ = central_client_factory_with_homegear_client
        select: DpSelect = cast(
            DpSelect,
            central.query_facade.get_generic_data_point(channel_address="VCU6354483:1", parameter="WINDOW_STATE"),
        )

        await select.send_value(value=1)
        assert mock_client.method_calls[-1] == call.set_value(
            channel_address="VCU6354483:1",
            paramset_key=ParamsetKey.VALUES,
            parameter="WINDOW_STATE",
            value=1,
            priority=CommandPriority.HIGH,
            retry=True,
        )
        assert select.value == "OPEN"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        (
            "address_device_translation",
            "do_mock_client",
            "ignore_devices_on_create",
            "un_ignore_list",
        ),
        [
            (TEST_DEVICES, True, None, None),
        ],
    )
    async def test_hmselect_send_value_by_string(self, central_client_factory_with_homegear_client) -> None:
        """Test sending value by string."""
        central, mock_client, _ = central_client_factory_with_homegear_client
        select: DpSelect = cast(
            DpSelect,
            central.query_facade.get_generic_data_point(channel_address="VCU6354483:1", parameter="WINDOW_STATE"),
        )

        await select.send_value(value="OPEN")
        assert mock_client.method_calls[-1] == call.set_value(
            channel_address="VCU6354483:1",
            paramset_key=ParamsetKey.VALUES,
            parameter="WINDOW_STATE",
            value="OPEN",
            priority=CommandPriority.HIGH,
            retry=True,
        )
        assert select.value == "OPEN"

        await central.event_coordinator.data_point_event(
            interface_id=const.INTERFACE_ID, channel_address="VCU6354483:1", parameter="WINDOW_STATE", value=0
        )
        assert select.value == "CLOSED"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        (
            "address_device_translation",
            "do_mock_client",
            "ignore_devices_on_create",
            "un_ignore_list",
        ),
        [
            (TEST_DEVICES, True, None, ["WINDOW_STATE"]),
        ],
    )
    async def test_hmselect_un_ignore_creates_data_point(self, central_client_factory_with_homegear_client) -> None:
        """Test that un_ignore makes WINDOW_STATE data point usage DATA_POINT."""
        central, _mock_client, _ = central_client_factory_with_homegear_client
        select: DpSelect = cast(
            DpSelect,
            central.query_facade.get_generic_data_point(channel_address="VCU6354483:1", parameter="WINDOW_STATE"),
        )
        # When WINDOW_STATE is un-ignored, usage should be DATA_POINT
        assert select.is_un_ignored is True
        assert select.usage == DataPointUsage.DATA_POINT


class TestSysvarSelect:
    """Tests for sysvar select data points."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        (
            "address_device_translation",
            "do_mock_client",
            "ignore_devices_on_create",
            "un_ignore_list",
        ),
        [
            (TEST_DEVICES, True, None, None),
        ],
    )
    async def test_hmsysvarselect_basic_operations(self, central_client_factory_with_ccu_client) -> None:
        """Test basic HmSysvarSelect operations."""
        central, _mock_client, _ = central_client_factory_with_ccu_client
        select: SysvarDpSelect = cast(
            SysvarDpSelect, central.hub_coordinator.get_sysvar_data_point(legacy_name="list_ext")
        )
        assert select.usage == DataPointUsage.DATA_POINT
        assert select.unit is None
        assert select.min is None
        assert select.max is None
        assert select.values == ("v1", "v2", "v3")
        assert select.value == "v1"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        (
            "address_device_translation",
            "do_mock_client",
            "ignore_devices_on_create",
            "un_ignore_list",
        ),
        [
            (TEST_DEVICES, True, None, None),
        ],
    )
    async def test_hmsysvarselect_invalid_int_value(self, central_client_factory_with_ccu_client) -> None:
        """Test sending invalid int value (out of range)."""
        central, _mock_client, _ = central_client_factory_with_ccu_client
        select: SysvarDpSelect = cast(
            SysvarDpSelect, central.hub_coordinator.get_sysvar_data_point(legacy_name="list_ext")
        )

        # Send invalid int (out of range)
        await select.send_variable(value=10)
        # Should not update
        assert select.value == "v1"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        (
            "address_device_translation",
            "do_mock_client",
            "ignore_devices_on_create",
            "un_ignore_list",
        ),
        [
            (TEST_DEVICES, True, None, None),
        ],
    )
    async def test_hmsysvarselect_invalid_string_value(self, central_client_factory_with_ccu_client) -> None:
        """Test sending invalid string value (not in values list)."""
        central, _mock_client, _ = central_client_factory_with_ccu_client
        select: SysvarDpSelect = cast(
            SysvarDpSelect, central.hub_coordinator.get_sysvar_data_point(legacy_name="list_ext")
        )

        # Send invalid string (not in values)
        await select.send_variable(value="invalid_value")
        # Should log error but not update
        assert select.value == "v1"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        (
            "address_device_translation",
            "do_mock_client",
            "ignore_devices_on_create",
            "un_ignore_list",
        ),
        [
            (TEST_DEVICES, True, None, None),
        ],
    )
    async def test_hmsysvarselect_send_invalid_value(self, central_client_factory_with_ccu_client) -> None:
        """Test sending invalid variable value triggers error logging."""
        central, mock_client, _ = central_client_factory_with_ccu_client
        select: SysvarDpSelect = cast(
            SysvarDpSelect, central.hub_coordinator.get_sysvar_data_point(legacy_name="list_ext")
        )

        initial_value = select.value
        call_count_before = len(mock_client.method_calls)

        # Try to send an invalid string value (not in value list)
        await select.send_variable(value="invalid_value_not_in_list")

        # Should not have made any calls to the backend
        assert len(mock_client.method_calls) == call_count_before
        # Value should remain unchanged
        assert select.value == initial_value

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        (
            "address_device_translation",
            "do_mock_client",
            "ignore_devices_on_create",
            "un_ignore_list",
        ),
        [
            (TEST_DEVICES, True, None, None),
        ],
    )
    async def test_hmsysvarselect_send_variable_by_int(self, central_client_factory_with_ccu_client) -> None:
        """Test sending variable by integer index."""
        central, mock_client, _ = central_client_factory_with_ccu_client
        select: SysvarDpSelect = cast(
            SysvarDpSelect, central.hub_coordinator.get_sysvar_data_point(legacy_name="list_ext")
        )

        # Send by valid int index
        await select.send_variable(value=1)
        assert mock_client.method_calls[-1] == call.set_system_variable(legacy_name="list_ext", value=1)
        assert select.value == "v2"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        (
            "address_device_translation",
            "do_mock_client",
            "ignore_devices_on_create",
            "un_ignore_list",
        ),
        [
            (TEST_DEVICES, True, None, None),
        ],
    )
    async def test_hmsysvarselect_send_variable_by_string(self, central_client_factory_with_ccu_client) -> None:
        """Test sending variable by string value."""
        central, mock_client, _ = central_client_factory_with_ccu_client
        select: SysvarDpSelect = cast(
            SysvarDpSelect, central.hub_coordinator.get_sysvar_data_point(legacy_name="list_ext")
        )

        await select.send_variable(value="v2")
        assert mock_client.method_calls[-1] == call.set_system_variable(legacy_name="list_ext", value=1)
        assert select.value == "v2"
