# SPDX-License-Identifier: MIT
# Copyright (c) 2021-2026
"""Tests for model/generic binary_sensor data points of aiohomematic."""

from datetime import datetime
from typing import cast

import pytest

from aiohomematic.const import DataPointUsage
from aiohomematic.exceptions import ValidationException
from aiohomematic.model.generic import DpBinarySensor
from aiohomematic.model.hub import SysvarDpBinarySensor
from aiohomematic_test_support import const

TEST_DEVICES: set[str] = {"VCU5864966"}

# pylint: disable=protected-access


class TestGenericBinarySensor:
    """Tests for DpBinarySensor data points."""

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
    async def test_binary_sensor_value_handling(
        self,
        central_client_factory_with_homegear_client,
    ) -> None:
        """Test DpBinarySensor value handling and data point events."""
        central, mock_client, _ = central_client_factory_with_homegear_client
        binary_sensor: DpBinarySensor = cast(
            DpBinarySensor,
            central.query_facade.get_generic_data_point(channel_address="VCU5864966:1", parameter="STATE"),
        )
        assert binary_sensor.usage == DataPointUsage.DATA_POINT
        assert binary_sensor.value is None
        assert binary_sensor.is_writable is False
        assert binary_sensor.visible is True
        await central.event_coordinator.data_point_event(
            interface_id=const.INTERFACE_ID, channel_address="VCU5864966:1", parameter="STATE", value=1
        )
        assert binary_sensor.value is True
        await central.event_coordinator.data_point_event(
            interface_id=const.INTERFACE_ID, channel_address="VCU5864966:1", parameter="STATE", value=0
        )
        assert binary_sensor.value is False
        await central.event_coordinator.data_point_event(
            interface_id=const.INTERFACE_ID, channel_address="VCU5864966:1", parameter="STATE", value=None
        )
        assert binary_sensor.value is None

        call_count = len(mock_client.method_calls)
        with pytest.raises(ValidationException):
            await binary_sensor.send_value(value=True)
        assert call_count == len(mock_client.method_calls)


class TestSysvarBinarySensor:
    """Tests for SysvarDpBinarySensor data points."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        (
            "address_device_translation",
            "do_mock_client",
            "ignore_devices_on_create",
            "un_ignore_list",
        ),
        [
            ({}, True, None, None),
        ],
    )
    async def test_sysvar_binary_sensor_functionality(
        self,
        central_client_factory_with_ccu_client,
    ) -> None:
        """Test SysvarDpBinarySensor functionality and value handling."""
        central, _, _ = central_client_factory_with_ccu_client
        binary_sensor: SysvarDpBinarySensor = cast(
            SysvarDpBinarySensor,
            central.hub_coordinator.get_sysvar_data_point(legacy_name="logic"),
        )
        assert binary_sensor.name == "logic"
        assert binary_sensor.full_name == "CentralTest logic"
        assert binary_sensor.value is False
        assert binary_sensor.is_extended is False
        assert binary_sensor._data_type == "LOGIC"
        assert binary_sensor.value is False
        binary_sensor.write_value(value=True, write_at=datetime.now())
        assert binary_sensor.value is True
