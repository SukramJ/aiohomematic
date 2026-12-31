# SPDX-License-Identifier: MIT
# Copyright (c) 2021-2026
"""Tests for climate data points of aiohomematic."""

from datetime import datetime
from types import SimpleNamespace
from typing import cast
from unittest.mock import call

from freezegun import freeze_time
import pytest

from aiohomematic.client import CommandPriority
from aiohomematic.const import (  # local import to keep test header minimal
    WAIT_FOR_CALLBACK,
    DataPointCategory,
    DataPointUsage,
    DeviceProfile,
    Field,
    Parameter,
    ParamsetKey,
    ScheduleProfile,
    WeekdayStr,
)
from aiohomematic.exceptions import ValidationException
from aiohomematic.model.custom import (
    BaseCustomDpClimate,
    ClimateActivity,
    ClimateMode,
    ClimateProfile,
    CustomDpIpThermostat,
    CustomDpRfThermostat,
    CustomDpSimpleRfThermostat,
    DeviceProfileRegistry,
)
from aiohomematic.model.custom.climate import _ModeHm, _ModeHmIP
from aiohomematic.model.generic import DpDummy, DpFloat
from aiohomematic.model.schedule_models import ClimateSchedulePeriod, ClimateWeekdaySchedule
from aiohomematic.model.week_profile import ClimateWeekProfile, _convert_time_str_to_minutes
from aiohomematic.model.week_profile_data_point import ClimateWeekProfileDataPoint
from aiohomematic.store.visibility.rules import CLIMATE_MASTER_PARAMETERS, RELEVANT_MASTER_PARAMSETS_BY_DEVICE
from aiohomematic_test_support import const
from aiohomematic_test_support.helper import get_prepared_custom_data_point

TEST_DEVICES: set[str] = {
    "INT0000001",
    "VCU0000050",
    "VCU0000054",
    "VCU0000341",
    "VCU1769958",
    "VCU3609622",
    "VCU4105035",
    "VCU5778428",
}

# pylint: disable=protected-access


class TestIpThermostatRegistration:
    """Tests for the registration of IP thermostat models."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        (
            "address_device_translation",
            "do_mock_client",
            "ignore_devices_on_create",
            "un_ignore_list",
        ),
        [
            ({"VCU7336837", "VCU8451105"}, True, None, None),
        ],
    )
    @pytest.mark.parametrize(
        ("address", "model"),
        [
            ("VCU7336837", "HmIPW-SCTHD"),
            ("VCU8451105", "HmIPW-WTH"),
        ],
    )
    async def test_master_parameters_are_data_points(
        self,
        central_client_factory_with_homegear_client,
        address: str,
        model: str,
    ) -> None:
        """Without them, the limits configured on the device are ignored and the default maximum of 30.5 applies."""
        central, _mock_client, _ = central_client_factory_with_homegear_client
        climate: CustomDpIpThermostat = cast(CustomDpIpThermostat, get_prepared_custom_data_point(central, address, 1))
        assert climate.device.model == model
        assert isinstance(climate._dp_temperature_maximum, DpFloat)
        assert isinstance(climate._dp_temperature_minimum, DpFloat)
        assert climate.max_temp == climate._dp_temperature_maximum.value
        assert not isinstance(climate._dp_min_max_value_not_relevant_for_manu_mode, DpDummy)

    @pytest.mark.parametrize("model", ["HmIP-WT", "HmIP-WTH-2", "KW-STATH", "KW-UKETRV", "KW-UKETRV-2"])
    def test_thermostat_loads_climate_master_parameters(self, model: str) -> None:
        """Without a rule, TEMPERATURE_MINIMUM and the other MASTER parameters of the profile are not loaded."""
        rule = next(
            (
                value
                for key, value in RELEVANT_MASTER_PARAMSETS_BY_DEVICE.items()
                if model.lower().startswith(key.lower())
            ),
            None,
        )
        assert rule == (frozenset({1}), CLIMATE_MASTER_PARAMETERS)

    @pytest.mark.parametrize("model", ["HmIP-WT", "HmIP-WTH-2", "KW-STATH", "KW-UKETRV", "KW-UKETRV-2"])
    def test_thermostat_uses_channel_one(self, model: str) -> None:
        """Climate control and schedule are on channel 1, GLOBAL_BUTTON_LOCK is on channel 0."""
        climate = DeviceProfileRegistry.get_configs(model=model, category=DataPointCategory.CLIMATE)
        assert [
            (config.data_point_class, config.profile_type, config.channels, config.schedule_channel_no)
            for config in climate
        ] == [(CustomDpIpThermostat, DeviceProfile.IP_THERMOSTAT, (1,), 1)]

        lock = DeviceProfileRegistry.get_configs(model=model, category=DataPointCategory.LOCK)
        assert [(config.profile_type, config.channels) for config in lock] == [(DeviceProfile.IP_BUTTON_LOCK, (0,))]


class TestWiredGlassThermostatRegistration:
    """Tests for HmIPW-WGT and HmIPW-WGTC, whose climate channel is 4 instead of 8 on HmIP-WGT."""

    @pytest.mark.parametrize("model", ["HmIPW-WGT", "HmIPW-WGT-A", "HmIPW-WGTC", "HmIPW-WGTC-A"])
    def test_loads_climate_master_parameters_of_channel_four(self, model: str) -> None:
        """TEMPERATURE_MINIMUM and the other MASTER parameters of the profile are on channel 4."""
        rule = next(
            (
                value
                for key, value in RELEVANT_MASTER_PARAMSETS_BY_DEVICE.items()
                if model.lower().startswith(key.lower())
            ),
            None,
        )
        assert rule == (frozenset({4}), CLIMATE_MASTER_PARAMETERS)

    @pytest.mark.parametrize("model", ["HmIPW-WGT", "HmIPW-WGT-A", "HmIPW-WGTC", "HmIPW-WGTC-A"])
    def test_uses_documented_channels(self, model: str) -> None:
        """Thermostat and heating schedule on 4, backlight dimmer on 2, GLOBAL_BUTTON_LOCK on 0."""
        climate = DeviceProfileRegistry.get_configs(model=model, category=DataPointCategory.CLIMATE)
        assert [
            (config.data_point_class, config.profile_type, config.channels, config.schedule_channel_no)
            for config in climate
        ] == [(CustomDpIpThermostat, DeviceProfile.IP_THERMOSTAT, (4,), 4)]

        light = DeviceProfileRegistry.get_configs(model=model, category=DataPointCategory.LIGHT)
        assert [(config.profile_type, config.channels) for config in light] == [(DeviceProfile.IP_DIMMER, (2,))]

        lock = DeviceProfileRegistry.get_configs(model=model, category=DataPointCategory.LOCK)
        assert [(config.profile_type, config.channels) for config in lock] == [(DeviceProfile.IP_BUTTON_LOCK, (0,))]

        assert DeviceProfileRegistry.get_configs(model=model, category=DataPointCategory.SWITCH) == ()


class TestCustomDpSimpleRfThermostat:
    """Tests for CustomDpSimpleRfThermostat data points."""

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
    async def test_cesimplerfthermostat(
        self,
        central_client_factory_with_homegear_client,
    ) -> None:
        """Test CustomDpSimpleRfThermostat."""
        central, mock_client, _ = central_client_factory_with_homegear_client
        climate: CustomDpSimpleRfThermostat = cast(
            CustomDpSimpleRfThermostat, get_prepared_custom_data_point(central, "VCU0000054", 1)
        )
        assert climate.usage == DataPointUsage.CDP_PRIMARY

        assert climate.is_valid is False
        assert climate.service_method_names == (
            "disable_away_mode",
            "enable_away_mode_by_calendar",
            "enable_away_mode_by_duration",
            "load_data_point_value",
            "set_mode",
            "set_profile",
            "set_temperature",
        )
        assert climate.state_uncertain is False
        assert climate.temperature_unit == "°C"
        assert climate.min_temp == 6.0
        assert climate.max_temp == 30.0
        assert climate.capabilities.profiles is False
        assert climate.target_temperature_step == 0.5

        assert climate.current_humidity is None
        await central.event_coordinator.data_point_event(
            interface_id=const.INTERFACE_ID, channel_address="VCU0000054:1", parameter="HUMIDITY", value=75
        )
        assert climate.current_humidity == 75

        assert climate.target_temperature is None
        await climate.set_temperature(temperature=12.0)
        last_call = call.set_value(
            channel_address="VCU0000054:2",
            paramset_key=ParamsetKey.VALUES,
            parameter="SETPOINT",
            value=12.0,
            wait_for_callback=WAIT_FOR_CALLBACK,
            priority=CommandPriority.HIGH,
            retry=True,
        )
        assert mock_client.method_calls[-1] == last_call
        assert climate.target_temperature == 12.0

        assert climate.current_temperature is None
        await central.event_coordinator.data_point_event(
            interface_id=const.INTERFACE_ID, channel_address="VCU0000054:1", parameter="TEMPERATURE", value=11.0
        )
        assert climate.current_temperature == 11.0

        assert climate.mode == ClimateMode.HEAT
        assert climate.modes == (ClimateMode.HEAT,)
        assert climate.profile == ClimateProfile.NONE
        assert climate.profiles == (ClimateProfile.NONE,)
        assert climate.activity is None
        await central.event_coordinator.data_point_event(
            interface_id=const.INTERFACE_ID, channel_address="VCU0000054:1", parameter="TEMPERATURE", value=11.0
        )

        # No new method call, because called methods has no implementation
        await climate.set_mode(mode=ClimateMode.HEAT)
        assert mock_client.method_calls[-1] == last_call
        await climate.set_profile(profile=ClimateProfile.NONE)
        assert mock_client.method_calls[-1] == last_call
        await climate.enable_away_mode_by_duration(hours=100, away_temperature=17.0)
        assert mock_client.method_calls[-1] == last_call
        await climate.enable_away_mode_by_calendar(start=datetime.now(), end=datetime.now(), away_temperature=17.0)
        assert mock_client.method_calls[-1] == last_call
        await climate.disable_away_mode()
        assert mock_client.method_calls[-1] == last_call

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
    async def test_cethermostatgroup(
        self,
        central_client_factory_with_homegear_client,
    ) -> None:
        """Test CustomDpSimpleRfThermostat."""
        central, _mock_client, _ = central_client_factory_with_homegear_client
        climate: CustomDpSimpleRfThermostat = cast(
            CustomDpSimpleRfThermostat, get_prepared_custom_data_point(central, "INT0000001", 1)
        )
        assert climate.usage == DataPointUsage.CDP_PRIMARY
        assert climate._dp_setpoint.min == 4.5
        assert climate._dp_setpoint.max == 30.5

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
    async def test_max_temp_falls_back_when_setpoint_max_missing(
        self,
        central_client_factory_with_homegear_client,
    ) -> None:
        """
        Regression #3281: max_temp must stay a float when the SETPOINT paramset has no MAX.

        An incomplete SETPOINT paramset description (e.g. after a failed getParamsetDescription)
        leaves ``_dp_setpoint.max`` as None. max_temp must not return None, otherwise the
        schedule bound checks crash with "'<=' not supported between 'float' and 'NoneType'"
        and the climate entity fails to load.
        """
        central, _, _ = central_client_factory_with_homegear_client
        climate: CustomDpSimpleRfThermostat = cast(
            CustomDpSimpleRfThermostat, get_prepared_custom_data_point(central, "VCU0000054", 1)
        )
        # This device exposes no dedicated TEMPERATURE_MAXIMUM value.
        assert climate._dp_temperature_maximum.value is None
        # Simulate the incomplete SETPOINT paramset description.
        climate._dp_setpoint._max = None
        assert climate._dp_setpoint.max is None
        # Invariant: max_temp is always a float, never None.
        assert climate.max_temp is not None
        assert isinstance(climate.max_temp, float)
        assert climate.max_temp == 30.5  # _DEFAULT_MAX_TEMPERATURE fallback


class TestCustomDpRfThermostat:
    """Tests for CustomDpRfThermostat data points."""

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
    async def test_cerfthermostat(
        self,
        central_client_factory_with_homegear_client,
    ) -> None:
        """Test CustomDpRfThermostat."""
        central, mock_client, _ = central_client_factory_with_homegear_client
        climate: CustomDpRfThermostat = cast(
            CustomDpRfThermostat, get_prepared_custom_data_point(central, "VCU0000050", 4)
        )
        assert climate.usage == DataPointUsage.CDP_PRIMARY
        assert climate.service_method_names == (
            "disable_away_mode",
            "enable_away_mode_by_calendar",
            "enable_away_mode_by_duration",
            "load_data_point_value",
            "set_mode",
            "set_profile",
            "set_temperature",
        )
        assert climate.min_temp == 5.0
        assert climate.max_temp == 30.5
        assert climate.capabilities.profiles is True
        assert climate.target_temperature_step == 0.5
        assert climate.profile == ClimateProfile.NONE
        assert climate.activity is None
        await central.event_coordinator.data_point_event(
            interface_id=const.INTERFACE_ID, channel_address="VCU0000050:4", parameter="VALVE_STATE", value=10
        )
        assert climate.activity == ClimateActivity.HEAT
        await central.event_coordinator.data_point_event(
            interface_id=const.INTERFACE_ID, channel_address="VCU0000050:4", parameter="VALVE_STATE", value=0
        )
        assert climate.activity == ClimateActivity.IDLE
        assert climate.current_humidity is None
        assert climate.target_temperature is None
        await climate.set_temperature(temperature=12.0)
        assert mock_client.method_calls[-1] == call.set_value(
            channel_address="VCU0000050:4",
            paramset_key=ParamsetKey.VALUES,
            parameter="SET_TEMPERATURE",
            value=12.0,
            wait_for_callback=WAIT_FOR_CALLBACK,
            priority=CommandPriority.HIGH,
            retry=True,
        )
        assert climate.target_temperature == 12.0

        assert climate.current_temperature is None
        await central.event_coordinator.data_point_event(
            interface_id=const.INTERFACE_ID, channel_address="VCU0000050:4", parameter="ACTUAL_TEMPERATURE", value=11.0
        )
        assert climate.current_temperature == 11.0

        assert climate.mode == ClimateMode.AUTO
        assert climate.modes == (ClimateMode.AUTO, ClimateMode.HEAT, ClimateMode.OFF)
        await climate.set_mode(mode=ClimateMode.HEAT)
        assert mock_client.method_calls[-1] == call.set_value(
            channel_address="VCU0000050:4",
            paramset_key=ParamsetKey.VALUES,
            parameter="MANU_MODE",
            value=12.0,
            wait_for_callback=WAIT_FOR_CALLBACK,
            priority=CommandPriority.HIGH,
            retry=True,
        )
        await central.event_coordinator.data_point_event(
            interface_id=const.INTERFACE_ID,
            channel_address="VCU0000050:4",
            parameter="CONTROL_MODE",
            value=_ModeHmIP.MANU.value,
        )
        assert climate.mode == ClimateMode.HEAT

        await climate.set_mode(mode=ClimateMode.OFF)
        assert mock_client.method_calls[-1] == call.put_paramset(
            channel_address="VCU0000050:4",
            paramset_key_or_link_address=ParamsetKey.VALUES,
            values={"MANU_MODE": 12.0, "SET_TEMPERATURE": 4.5},
            wait_for_callback=WAIT_FOR_CALLBACK,
            priority=CommandPriority.HIGH,
            retry=True,
        )

        assert climate.mode == ClimateMode.OFF
        assert climate.activity == ClimateActivity.OFF

        await climate.set_mode(mode=ClimateMode.AUTO)
        assert mock_client.method_calls[-1] == call.set_value(
            channel_address="VCU0000050:4",
            paramset_key=ParamsetKey.VALUES,
            parameter="AUTO_MODE",
            value=True,
            wait_for_callback=WAIT_FOR_CALLBACK,
            priority=CommandPriority.HIGH,
            retry=True,
        )
        await central.event_coordinator.data_point_event(
            interface_id=const.INTERFACE_ID, channel_address="VCU0000050:4", parameter="CONTROL_MODE", value=0
        )
        await central.event_coordinator.data_point_event(
            interface_id=const.INTERFACE_ID, channel_address="VCU0000050:4", parameter="SET_TEMPERATURE", value=24.0
        )
        assert climate.mode == ClimateMode.AUTO

        assert climate.profile == ClimateProfile.NONE
        assert climate.profiles == (
            ClimateProfile.BOOST,
            ClimateProfile.COMFORT,
            ClimateProfile.ECO,
            ClimateProfile.NONE,
        )
        await climate.set_profile(profile=ClimateProfile.BOOST)
        assert mock_client.method_calls[-1] == call.set_value(
            channel_address="VCU0000050:4",
            paramset_key=ParamsetKey.VALUES,
            parameter="BOOST_MODE",
            value=True,
            wait_for_callback=WAIT_FOR_CALLBACK,
            priority=CommandPriority.HIGH,
            retry=True,
        )
        await central.event_coordinator.data_point_event(
            interface_id=const.INTERFACE_ID, channel_address="VCU0000050:4", parameter="CONTROL_MODE", value=3
        )
        assert climate.profile == ClimateProfile.BOOST
        await central.event_coordinator.data_point_event(
            interface_id=const.INTERFACE_ID, channel_address="VCU0000050:4", parameter="CONTROL_MODE", value=2
        )
        assert climate.profile == ClimateProfile.AWAY
        await climate.set_profile(profile=ClimateProfile.COMFORT)
        assert mock_client.method_calls[-1] == call.set_value(
            channel_address="VCU0000050:4",
            paramset_key=ParamsetKey.VALUES,
            parameter="COMFORT_MODE",
            value=True,
            wait_for_callback=WAIT_FOR_CALLBACK,
            priority=CommandPriority.HIGH,
            retry=True,
        )
        await climate.set_profile(profile=ClimateProfile.ECO)
        assert mock_client.method_calls[-1] == call.set_value(
            channel_address="VCU0000050:4",
            paramset_key=ParamsetKey.VALUES,
            parameter="LOWERING_MODE",
            value=True,
            wait_for_callback=WAIT_FOR_CALLBACK,
            priority=CommandPriority.HIGH,
            retry=True,
        )

        await central.event_coordinator.data_point_event(
            interface_id=const.INTERFACE_ID, channel_address="VCU0000050:4", parameter="CONTROL_MODE", value=3
        )
        # The report can still belong to an earlier command, so another profile than the one commanded last is sent.
        await climate.set_profile(profile=ClimateProfile.BOOST)
        call_count = len(mock_client.method_calls)
        await climate.set_profile(profile=ClimateProfile.BOOST)
        assert call_count == len(mock_client.method_calls)

        await climate.set_mode(mode=ClimateMode.AUTO)
        call_count = len(mock_client.method_calls)
        await climate.set_mode(mode=ClimateMode.AUTO)
        assert call_count == len(mock_client.method_calls)

        with freeze_time("2023-03-03 08:00:00"):
            await climate.enable_away_mode_by_duration(hours=100, away_temperature=17.0)
        assert mock_client.method_calls[-1] == call.set_value(
            channel_address="VCU0000050:4",
            paramset_key=ParamsetKey.VALUES,
            parameter="PARTY_MODE_SUBMIT",
            value="17.0,470,03,03,23,720,07,03,23",
        )

        with freeze_time("2023-03-03 08:00:00"):
            await climate.enable_away_mode_by_calendar(
                start=datetime(2000, 12, 1), end=datetime(2024, 12, 1), away_temperature=17.0
            )
        assert mock_client.method_calls[-1] == call.set_value(
            channel_address="VCU0000050:4",
            paramset_key=ParamsetKey.VALUES,
            parameter="PARTY_MODE_SUBMIT",
            value="17.0,0,01,12,00,0,01,12,24",
        )

        with freeze_time("2023-03-03 08:00:00"):
            await climate.disable_away_mode()
        assert mock_client.method_calls[-1] == call.set_value(
            channel_address="VCU0000050:4",
            paramset_key=ParamsetKey.VALUES,
            parameter="PARTY_MODE_SUBMIT",
            value="12.0,1260,02,03,23,1320,02,03,23",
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
    async def test_cerfthermostat_profile_with_string_bounds(
        self,
        central_client_factory_with_homegear_client,
    ) -> None:
        """Send the week program as index when the CCU describes MIN/MAX as strings (HM-CC-VG-1)."""
        central, mock_client, _ = central_client_factory_with_homegear_client
        climate: CustomDpRfThermostat = cast(
            CustomDpRfThermostat, get_prepared_custom_data_point(central, "VCU0000341", 2)
        )
        climate._dp_week_program_pointer._assign_parameter_data(
            parameter_data={
                "TYPE": "ENUM",
                "VALUE_LIST": ["WEEK PROGRAM 1", "WEEK PROGRAM 2", "WEEK PROGRAM 3"],
                "MIN": "0",
                "MAX": "2",
                "DEFAULT": "0",
                "FLAGS": 1,
                "OPERATIONS": 3,
            }
        )
        climate._dp_control_mode._current_value = _ModeHm.AUTO
        climate._dp_week_program_pointer._current_value = 0

        await climate.set_profile(profile=ClimateProfile.WEEK_PROGRAM_2)
        assert mock_client.method_calls[-1] == call.set_value(
            channel_address="VCU0000341",
            paramset_key=ParamsetKey.MASTER,
            parameter="WEEK_PROGRAM_POINTER",
            value=1,
            wait_for_callback=WAIT_FOR_CALLBACK,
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
    async def test_cerfthermostat_with_profiles(
        self,
        central_client_factory_with_homegear_client,
    ) -> None:
        """Test CustomDpRfThermostat."""
        central, mock_client, _ = central_client_factory_with_homegear_client
        climate: CustomDpRfThermostat = cast(
            CustomDpRfThermostat, get_prepared_custom_data_point(central, "VCU0000341", 2)
        )
        assert climate.usage == DataPointUsage.CDP_PRIMARY
        assert climate.service_method_names == (
            "disable_away_mode",
            "enable_away_mode_by_calendar",
            "enable_away_mode_by_duration",
            "load_data_point_value",
            "set_mode",
            "set_profile",
            "set_temperature",
        )
        assert climate.min_temp == 5.0
        assert climate.max_temp == 30.5
        assert climate.capabilities.profiles is True
        assert climate.target_temperature_step == 0.5
        assert climate.profile == ClimateProfile.NONE
        assert climate.activity is None
        assert climate.current_humidity is None
        assert climate.target_temperature is None
        await climate.set_temperature(temperature=12.0)
        assert mock_client.method_calls[-1] == call.set_value(
            channel_address="VCU0000341:2",
            paramset_key=ParamsetKey.VALUES,
            parameter="SET_TEMPERATURE",
            value=12.0,
            wait_for_callback=WAIT_FOR_CALLBACK,
            priority=CommandPriority.HIGH,
            retry=True,
        )
        assert climate.target_temperature == 12.0

        assert climate.current_temperature is None
        await central.event_coordinator.data_point_event(
            interface_id=const.INTERFACE_ID, channel_address="VCU0000341:2", parameter="ACTUAL_TEMPERATURE", value=11.0
        )
        assert climate.current_temperature == 11.0

        assert climate.mode == ClimateMode.AUTO
        assert climate.modes == (ClimateMode.AUTO, ClimateMode.HEAT, ClimateMode.OFF)
        await climate.set_mode(mode=ClimateMode.HEAT)
        assert mock_client.method_calls[-1] == call.set_value(
            channel_address="VCU0000341:2",
            paramset_key=ParamsetKey.VALUES,
            parameter="MANU_MODE",
            value=12.0,
            wait_for_callback=WAIT_FOR_CALLBACK,
            priority=CommandPriority.HIGH,
            retry=True,
        )
        await central.event_coordinator.data_point_event(
            interface_id=const.INTERFACE_ID,
            channel_address="VCU0000341:2",
            parameter="CONTROL_MODE",
            value=_ModeHmIP.MANU.value,
        )
        assert climate.mode == ClimateMode.HEAT

        await climate.set_temperature(temperature=13.0)
        await central.looper.block_till_done()
        assert mock_client.method_calls[-1] == call.set_value(
            channel_address="VCU0000341:2",
            paramset_key=ParamsetKey.VALUES,
            parameter="SET_TEMPERATURE",
            value=13.0,
            wait_for_callback=WAIT_FOR_CALLBACK,
            priority=CommandPriority.HIGH,
            retry=True,
        )
        assert climate._old_manu_setpoint == 13.0

        await climate.set_mode(mode=ClimateMode.OFF)
        assert mock_client.method_calls[-1] == call.put_paramset(
            channel_address="VCU0000341:2",
            paramset_key_or_link_address=ParamsetKey.VALUES,
            values={"MANU_MODE": 13.0, "SET_TEMPERATURE": 4.5},
            wait_for_callback=WAIT_FOR_CALLBACK,
            priority=CommandPriority.HIGH,
            retry=True,
        )

        assert climate.mode == ClimateMode.OFF
        assert climate._old_manu_setpoint == 13.0

        await climate.set_mode(mode=ClimateMode.AUTO)
        assert mock_client.method_calls[-1] == call.set_value(
            channel_address="VCU0000341:2",
            paramset_key=ParamsetKey.VALUES,
            parameter="AUTO_MODE",
            value=True,
            wait_for_callback=WAIT_FOR_CALLBACK,
            priority=CommandPriority.HIGH,
            retry=True,
        )
        await central.event_coordinator.data_point_event(
            interface_id=const.INTERFACE_ID,
            channel_address="VCU0000341:2",
            parameter="CONTROL_MODE",
            value=_ModeHmIP.AUTO.value,
        )
        await central.event_coordinator.data_point_event(
            interface_id=const.INTERFACE_ID, channel_address="VCU0000341:2", parameter="SET_TEMPERATURE", value=24.0
        )
        assert climate.mode == ClimateMode.AUTO
        assert climate._old_manu_setpoint == 13.0
        assert climate.target_temperature == 24.0
        await climate.set_mode(mode=ClimateMode.HEAT)
        assert mock_client.method_calls[-1] == call.set_value(
            channel_address="VCU0000341:2",
            paramset_key=ParamsetKey.VALUES,
            parameter="MANU_MODE",
            value=climate._temperature_for_heat_mode,
            wait_for_callback=WAIT_FOR_CALLBACK,
            priority=CommandPriority.HIGH,
            retry=True,
        )
        await central.event_coordinator.data_point_event(
            interface_id=const.INTERFACE_ID,
            channel_address="VCU0000341:2",
            parameter="CONTROL_MODE",
            value=_ModeHmIP.MANU.value,
        )
        await central.event_coordinator.data_point_event(
            interface_id=const.INTERFACE_ID,
            channel_address="VCU0000341:2",
            parameter="SET_TEMPERATURE",
            value=climate._temperature_for_heat_mode,
        )
        assert climate.mode == ClimateMode.HEAT

        await climate.set_mode(mode=ClimateMode.AUTO)
        assert mock_client.method_calls[-1] == call.set_value(
            channel_address="VCU0000341:2",
            paramset_key=ParamsetKey.VALUES,
            parameter="AUTO_MODE",
            value=True,
            wait_for_callback=WAIT_FOR_CALLBACK,
            priority=CommandPriority.HIGH,
            retry=True,
        )
        await central.event_coordinator.data_point_event(
            interface_id=const.INTERFACE_ID,
            channel_address="VCU0000341:2",
            parameter="CONTROL_MODE",
            value=_ModeHmIP.AUTO.value,
        )
        await central.event_coordinator.data_point_event(
            interface_id=const.INTERFACE_ID, channel_address="VCU0000341:2", parameter="SET_TEMPERATURE", value=24.0
        )
        assert climate.profile == ClimateProfile.WEEK_PROGRAM_1
        assert climate.profiles == (
            ClimateProfile.BOOST,
            ClimateProfile.COMFORT,
            ClimateProfile.ECO,
            ClimateProfile.NONE,
            ClimateProfile.WEEK_PROGRAM_1,
            ClimateProfile.WEEK_PROGRAM_2,
            ClimateProfile.WEEK_PROGRAM_3,
        )
        await climate.set_profile(profile=ClimateProfile.BOOST)
        assert mock_client.method_calls[-1] == call.set_value(
            channel_address="VCU0000341:2",
            paramset_key=ParamsetKey.VALUES,
            parameter="BOOST_MODE",
            value=True,
            wait_for_callback=WAIT_FOR_CALLBACK,
            priority=CommandPriority.HIGH,
            retry=True,
        )
        await central.event_coordinator.data_point_event(
            interface_id=const.INTERFACE_ID, channel_address="VCU0000341:2", parameter="CONTROL_MODE", value=3
        )
        assert climate.profile == ClimateProfile.BOOST
        await central.event_coordinator.data_point_event(
            interface_id=const.INTERFACE_ID, channel_address="VCU0000341:2", parameter="CONTROL_MODE", value=2
        )
        assert climate.profile == ClimateProfile.AWAY
        await climate.set_profile(profile=ClimateProfile.COMFORT)
        assert mock_client.method_calls[-1] == call.set_value(
            channel_address="VCU0000341:2",
            paramset_key=ParamsetKey.VALUES,
            parameter="COMFORT_MODE",
            value=True,
            wait_for_callback=WAIT_FOR_CALLBACK,
            priority=CommandPriority.HIGH,
            retry=True,
        )
        await climate.set_profile(profile=ClimateProfile.ECO)
        assert mock_client.method_calls[-1] == call.set_value(
            channel_address="VCU0000341:2",
            paramset_key=ParamsetKey.VALUES,
            parameter="LOWERING_MODE",
            value=True,
            wait_for_callback=WAIT_FOR_CALLBACK,
            priority=CommandPriority.HIGH,
            retry=True,
        )

        await central.event_coordinator.data_point_event(
            interface_id=const.INTERFACE_ID, channel_address="VCU0000341:2", parameter="CONTROL_MODE", value=3
        )
        # The report can still belong to an earlier command, so another profile than the one commanded last is sent.
        await climate.set_profile(profile=ClimateProfile.BOOST)
        call_count = len(mock_client.method_calls)
        await climate.set_profile(profile=ClimateProfile.BOOST)
        assert call_count == len(mock_client.method_calls)

        await climate.set_mode(mode=ClimateMode.AUTO)
        call_count = len(mock_client.method_calls)
        await climate.set_mode(mode=ClimateMode.AUTO)
        assert call_count == len(mock_client.method_calls)

        with freeze_time("2023-03-03 08:00:00"):
            await climate.enable_away_mode_by_duration(hours=100, away_temperature=17.0)
        assert mock_client.method_calls[-1] == call.set_value(
            channel_address="VCU0000341:2",
            paramset_key=ParamsetKey.VALUES,
            parameter="PARTY_MODE_SUBMIT",
            value="17.0,470,03,03,23,720,07,03,23",
        )

        with freeze_time("2023-03-03 08:00:00"):
            await climate.enable_away_mode_by_calendar(
                start=datetime(2000, 12, 1), end=datetime(2024, 12, 1), away_temperature=17.0
            )
        assert mock_client.method_calls[-1] == call.set_value(
            channel_address="VCU0000341:2",
            paramset_key=ParamsetKey.VALUES,
            parameter="PARTY_MODE_SUBMIT",
            value="17.0,0,01,12,00,0,01,12,24",
        )

        with freeze_time("2023-03-03 08:00:00"):
            await climate.disable_away_mode()
        assert mock_client.method_calls[-1] == call.set_value(
            channel_address="VCU0000341:2",
            paramset_key=ParamsetKey.VALUES,
            parameter="PARTY_MODE_SUBMIT",
            value="12.0,1260,02,03,23,1320,02,03,23",
        )
        assert climate.profile == ClimateProfile.BOOST

        await climate.set_profile(profile=ClimateProfile.WEEK_PROGRAM_2)
        assert mock_client.method_calls[-1] == call.set_value(
            channel_address="VCU0000341",
            paramset_key=ParamsetKey.MASTER,
            parameter="WEEK_PROGRAM_POINTER",
            value=1,
            wait_for_callback=WAIT_FOR_CALLBACK,
            priority=CommandPriority.HIGH,
            retry=True,
        )
        climate._dp_control_mode._current_value = _ModeHm.AUTO
        climate._dp_boost_mode._current_value = 0
        climate._dp_week_program_pointer._current_value = 1
        assert climate.profile == ClimateProfile.WEEK_PROGRAM_2

        await climate.set_profile(profile=ClimateProfile.WEEK_PROGRAM_3)
        assert mock_client.method_calls[-1] == call.set_value(
            channel_address="VCU0000341",
            paramset_key=ParamsetKey.MASTER,
            parameter="WEEK_PROGRAM_POINTER",
            value=2,
            wait_for_callback=WAIT_FOR_CALLBACK,
            priority=CommandPriority.HIGH,
            retry=True,
        )
        climate._dp_control_mode._current_value = _ModeHm.AUTO
        climate._dp_boost_mode._current_value = 0
        climate._dp_week_program_pointer._current_value = 2
        assert climate.profile == ClimateProfile.WEEK_PROGRAM_3

        await climate.set_profile(profile=ClimateProfile.WEEK_PROGRAM_1)
        assert mock_client.method_calls[-1] == call.set_value(
            channel_address="VCU0000341",
            paramset_key=ParamsetKey.MASTER,
            parameter="WEEK_PROGRAM_POINTER",
            value=0,
            wait_for_callback=WAIT_FOR_CALLBACK,
            priority=CommandPriority.HIGH,
            retry=True,
        )
        climate._dp_control_mode._current_value = _ModeHm.AUTO
        climate._dp_boost_mode._current_value = 0
        climate._dp_week_program_pointer._current_value = 0
        assert climate.profile == ClimateProfile.WEEK_PROGRAM_1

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
    async def test_rf_thermostat_schedule_read_write(
        self,
        central_client_factory_with_homegear_client,
    ) -> None:
        """Test schedule read/write for HM-TC-IT-WM-W-EU (classic Homematic RF thermostat)."""
        central, mock_client, _ = central_client_factory_with_homegear_client
        climate: CustomDpRfThermostat = cast(
            CustomDpRfThermostat, get_prepared_custom_data_point(central, "VCU0000341", 2)
        )

        # Verify schedule is supported via week_profile_data_point
        wp_dp = climate.device.week_profile_data_point
        assert wp_dp is not None
        assert climate.device.week_profile is not None
        assert climate.device.week_profile.has_schedule is True
        # HM-TC-IT-WM-W-EU uses device address (not channel) for schedule
        assert wp_dp.schedule_channel_address == "VCU0000341"

        # Read schedule profile P1 - should return data from session
        profile_data = await wp_dp.get_schedule_profile(profile=ScheduleProfile.P1)
        assert len(profile_data) == 7  # 7 weekdays
        assert "MONDAY" in profile_data
        assert "SATURDAY" in profile_data

        # Read individual weekday schedule
        weekday_data = await wp_dp.get_schedule_weekday(profile=ScheduleProfile.P1, weekday=WeekdayStr.SATURDAY)
        # Verify weekday data structure (dict with base_temperature and periods)
        assert "base_temperature" in weekday_data
        assert "periods" in weekday_data
        assert len(weekday_data["periods"]) >= 0
        # Verify period structure if periods exist
        if weekday_data["periods"]:
            first_period = weekday_data["periods"][0]
            assert "starttime" in first_period
            assert "endtime" in first_period
            assert "temperature" in first_period

        # Write schedule profile back (verifies put_paramset is called correctly)
        await wp_dp.set_schedule_profile(profile=ScheduleProfile.P1, profile_data=profile_data)
        # Verify put_paramset was called with MASTER paramset on device address
        # NOTE: set_schedule_profile normalizes weekday data to 13 slots (fills missing slots with 24:00)
        # Verify that put_paramset was called (actual values contain normalized 13-slot data)
        last_call = mock_client.method_calls[-1]
        assert last_call[0] == "put_paramset"
        assert last_call[2]["channel_address"] == "VCU0000341"
        assert last_call[2]["paramset_key_or_link_address"] == ParamsetKey.MASTER
        # Verify some sample values from the normalized schedule
        values = last_call[2]["values"]
        assert "P1_ENDTIME_SATURDAY_1" in values
        assert "P1_TEMPERATURE_SATURDAY_1" in values
        # Verify all 13 slots are present for Saturday (normalized)
        for slot_no in range(1, 14):
            assert f"P1_ENDTIME_SATURDAY_{slot_no}" in values
            assert f"P1_TEMPERATURE_SATURDAY_{slot_no}" in values

        # Write individual weekday schedule
        await wp_dp.set_schedule_weekday(
            profile=ScheduleProfile.P1, weekday=WeekdayStr.SATURDAY, weekday_data=weekday_data
        )
        # Verify put_paramset was called
        # NOTE: Single weekday writes also normalize to 13 slots
        last_call = mock_client.method_calls[-1]
        assert last_call[0] == "put_paramset"
        assert last_call[2]["channel_address"] == "VCU0000341"
        assert last_call[2]["paramset_key_or_link_address"] == ParamsetKey.MASTER
        # Verify Saturday slots are present in the call
        values = last_call[2]["values"]
        assert "P1_ENDTIME_SATURDAY_1" in values
        assert "P1_TEMPERATURE_SATURDAY_1" in values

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
    async def test_rf_thermostat_simple_schedule_integer_temperature_conversion(
        self,
        central_client_factory_with_homegear_client,
    ) -> None:
        """
        Test that integer temperatures are converted to floats (Issue #2789).

        When users provide temperatures as integers in YAML (e.g., temperature: 17
        instead of temperature: 17.0), the CCU requires them to be floats.
        This test verifies the conversion happens correctly.
        """
        central, mock_client, _ = central_client_factory_with_homegear_client
        climate: CustomDpRfThermostat = cast(
            CustomDpRfThermostat, get_prepared_custom_data_point(central, "VCU0000341", 2)
        )

        # Create simple schedule with INTEGER temperatures (as user would in YAML)
        # Note: Pydantic will validate and convert integers to floats
        simple_weekday_data = ClimateWeekdaySchedule(
            base_temperature=16,  # Integer - Pydantic converts to float
            periods=[
                ClimateSchedulePeriod(starttime="05:00", endtime="06:00", temperature=17),
                ClimateSchedulePeriod(starttime="09:00", endtime="15:00", temperature=17),
                ClimateSchedulePeriod(starttime="19:00", endtime="22:00", temperature=22),
            ],
        )

        # Write schedule with integer temperatures via week_profile_data_point
        wp_dp = climate.device.week_profile_data_point
        assert wp_dp is not None
        await wp_dp.set_schedule_weekday(
            profile=ScheduleProfile.P1, weekday=WeekdayStr.SATURDAY, weekday_data=simple_weekday_data
        )

        # Verify put_paramset was called
        last_call = mock_client.method_calls[-1]
        assert last_call[0] == "put_paramset"
        assert last_call[2]["channel_address"] == "VCU0000341"
        assert last_call[2]["paramset_key_or_link_address"] == ParamsetKey.MASTER

        # CRITICAL: Verify temperature values are passed through to put_paramset
        # Note: Integer-to-float conversion happens in _convert_value when check_against_pd=True
        # In mock context, values remain as passed (int or float) before _convert_value processes them
        values = last_call[2]["values"]

        # Check base temperatures (passed through as-is)
        assert values["P1_TEMPERATURE_SATURDAY_1"] in (16, 16.0)  # Base temp

        # Check period temperatures (passed through as-is)
        assert values["P1_TEMPERATURE_SATURDAY_2"] in (17, 17.0)  # First period
        assert values["P1_TEMPERATURE_SATURDAY_4"] in (17, 17.0)  # Second period
        assert values["P1_TEMPERATURE_SATURDAY_6"] in (22, 22.0)  # Third period

        # Verify that _check_put_paramset converts integer values to floats
        # (Only for InterfaceClient which has this method)
        client = central.client_coordinator.primary_client
        assert client is not None
        real_client = client._mock_wraps if hasattr(client, "_mock_wraps") else client
        if hasattr(real_client, "_check_put_paramset"):
            # Test that _check_put_paramset converts integer temperatures to float
            test_values = {"P1_TEMPERATURE_SATURDAY_1": 16}  # Integer input
            checked_values = real_client._check_put_paramset(
                channel_address="VCU0000341",
                paramset_key=ParamsetKey.MASTER,
                values=test_values,
            )
            assert isinstance(checked_values["P1_TEMPERATURE_SATURDAY_1"], float)
            assert checked_values["P1_TEMPERATURE_SATURDAY_1"] == 16.0

        # Verify all 13 temperature slots are present
        # Note: Values may be int or float before _convert_value processes them
        for slot_no in range(1, 14):
            temp_key = f"P1_TEMPERATURE_SATURDAY_{slot_no}"
            assert temp_key in values, f"Missing temperature slot {slot_no}"
            # Temperature can be int or float - _convert_value handles conversion
            assert isinstance(values[temp_key], (int, float)), (
                f"Temperature slot {slot_no} is not numeric: {type(values[temp_key])}"
            )


class TestCustomDpIpThermostat:
    """Tests for CustomDpIpThermostat data points."""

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
    async def test_ceipthermostat_activity_fallback_to_link_peer(
        self,
        central_client_factory_with_homegear_client,
    ) -> None:
        """
        Activity falls back to a link peer's STATE/LEVEL when own DPs are DpDummy.

        We simulate a device where the thermostat channel has dummy `STATE`/`LEVEL`.
        We then point its `link_peer_channel` to a channel that exposes `STATE` and
        verify that `activity` uses the peer values and reacts to changes.
        """
        central, _mock_client, _ = central_client_factory_with_homegear_client

        # Use the IP thermostat used above; it has a real STATE on channel 9 in the fixture data
        climate: CustomDpIpThermostat = cast(
            CustomDpIpThermostat, get_prepared_custom_data_point(central, "VCU1769958", 1)
        )

        # Ensure default mode is AUTO and not OFF
        assert climate.mode in (ClimateMode.AUTO, ClimateMode.HEAT)

        # Force own LEVEL/STATE to be dummy so fallback path is used
        climate._data_points[Field.STATE] = DpDummy(channel=climate._channel, param_field=Field.STATE)
        climate._data_points[Field.LEVEL] = DpDummy(channel=climate._channel, param_field=Field.LEVEL)

        # Point link peer to channel 9 which exposes a usable STATE
        device = central.device_coordinator.get_device(address="VCU1769958")
        peer_address = f"{device.address}:9"
        peer_channel = central.device_coordinator.get_channel(channel_address=peer_address)
        peer_channel._link_target_categories = (DataPointCategory.CLIMATE,)
        climate._channel._link_peer_addresses = (peer_address,)  # type: ignore[attr-defined]
        # Publish peer-changed so the thermostat refreshes its peer DP references
        climate._channel.publish_link_peer_changed_event()
        await central.looper.block_till_done()

        assert climate.activity is None

        # Set peer STATE to ON → activity should be HEAT
        await central.event_coordinator.data_point_event(
            interface_id=const.INTERFACE_ID,
            channel_address=peer_address,
            parameter=Parameter.STATE,
            value=1,
        )
        await central.looper.block_till_done()
        assert climate.activity == ClimateActivity.HEAT

        # Set peer STATE to OFF → activity should be IDLE (unless target temp forces OFF)
        await central.event_coordinator.data_point_event(
            interface_id=const.INTERFACE_ID,
            channel_address=peer_address,
            parameter=Parameter.STATE,
            value=0,
        )
        await central.looper.block_till_done()
        assert climate.activity == ClimateActivity.IDLE

        # Now set mode OFF (via dedicated method) and ensure OFF overrides peer state
        await climate.set_mode(mode=ClimateMode.OFF)
        assert climate.activity == ClimateActivity.OFF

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
    async def test_ceipthermostat_activity_reports_cool_in_cooling_mode(
        self,
        central_client_factory_with_homegear_client,
    ) -> None:
        """
        Activity reports COOL (not HEAT) when HEATING_COOLING is COOLING.

        Regression test for #3164: with HmIP-FALMOT-C12 + HmIP-WTH-1 in cooling
        mode, the climate entity wrongly reported HEAT because both branches in
        ``activity`` used to return ``ClimateActivity.HEAT`` unconditionally.
        Both the STATE branch and the LEVEL branch must honour
        ``_is_heating_mode``.
        """
        central, _mock_client, _ = central_client_factory_with_homegear_client

        climate: CustomDpIpThermostat = cast(
            CustomDpIpThermostat, get_prepared_custom_data_point(central, "VCU1769958", 1)
        )
        assert climate.mode in (ClimateMode.AUTO, ClimateMode.HEAT)

        # Switch the thermostat into COOLING mode.
        await central.event_coordinator.data_point_event(
            interface_id=const.INTERFACE_ID,
            channel_address="VCU1769958:1",
            parameter=Parameter.HEATING_COOLING,
            value="COOLING",
        )
        await central.looper.block_till_done()
        assert climate._is_heating_mode is False

        # STATE branch: own STATE on channel 9 reports valve open → COOL.
        await central.event_coordinator.data_point_event(
            interface_id=const.INTERFACE_ID,
            channel_address="VCU1769958:9",
            parameter=Parameter.STATE,
            value=1,
        )
        await central.looper.block_till_done()
        assert climate.activity == ClimateActivity.COOL

        await central.event_coordinator.data_point_event(
            interface_id=const.INTERFACE_ID,
            channel_address="VCU1769958:9",
            parameter=Parameter.STATE,
            value=0,
        )
        await central.looper.block_till_done()
        assert climate.activity == ClimateActivity.IDLE

        # LEVEL branch (the path that was buggy in #3164): a peer LEVEL > 0 must
        # also map to COOL in cooling mode. We synthesise a peer-provided LEVEL
        # signal because no test fixture exposes both LEVEL and HEATING_COOLING
        # on the same channel group.
        fake_level_dp = SimpleNamespace(value=0.5)
        previous_peer_level_dp = climate._peer_level_dp
        try:
            climate._peer_level_dp = cast(DpFloat, fake_level_dp)
            assert climate.activity == ClimateActivity.COOL
        finally:
            climate._peer_level_dp = previous_peer_level_dp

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
    async def test_ceipthermostat_bwth(
        self,
        central_client_factory_with_homegear_client,
    ) -> None:
        """Test CustomDpIpThermostat."""
        central, mock_client, _ = central_client_factory_with_homegear_client
        climate: CustomDpIpThermostat = cast(
            CustomDpIpThermostat, get_prepared_custom_data_point(central, "VCU1769958", 1)
        )
        assert climate.usage == DataPointUsage.CDP_PRIMARY
        assert climate.service_method_names == (
            "disable_away_mode",
            "enable_away_mode_by_calendar",
            "enable_away_mode_by_duration",
            "load_data_point_value",
            "set_mode",
            "set_profile",
            "set_temperature",
        )
        assert climate.min_temp == 5.0
        assert climate.max_temp == 30.0
        assert climate.capabilities.profiles is True
        assert climate.target_temperature_step == 0.5
        assert climate.activity is None
        await central.event_coordinator.data_point_event(
            interface_id=const.INTERFACE_ID, channel_address="VCU1769958:9", parameter="STATE", value=1
        )
        assert climate.activity == ClimateActivity.HEAT
        await central.event_coordinator.data_point_event(
            interface_id=const.INTERFACE_ID, channel_address="VCU1769958:9", parameter="STATE", value=0
        )
        assert climate.activity == ClimateActivity.IDLE
        assert climate._old_manu_setpoint is None
        assert climate.current_humidity is None
        await central.event_coordinator.data_point_event(
            interface_id=const.INTERFACE_ID, channel_address="VCU1769958:1", parameter="HUMIDITY", value=75
        )
        assert climate.current_humidity == 75

        assert climate.target_temperature is None
        await climate.set_temperature(temperature=12.0)
        assert mock_client.method_calls[-1] == call.set_value(
            channel_address="VCU1769958:1",
            paramset_key=ParamsetKey.VALUES,
            parameter="SET_POINT_TEMPERATURE",
            value=12.0,
            wait_for_callback=WAIT_FOR_CALLBACK,
            priority=CommandPriority.HIGH,
            retry=True,
        )
        assert climate.target_temperature == 12.0

        assert climate.current_temperature is None
        await central.event_coordinator.data_point_event(
            interface_id=const.INTERFACE_ID, channel_address="VCU1769958:1", parameter="ACTUAL_TEMPERATURE", value=11.0
        )
        assert climate.current_temperature == 11.0

        assert climate.mode == ClimateMode.AUTO
        assert climate.modes == (ClimateMode.AUTO, ClimateMode.HEAT, ClimateMode.OFF)
        assert climate.profile == ClimateProfile.NONE

        await climate.set_mode(mode=ClimateMode.OFF)
        assert mock_client.method_calls[-1] == call.put_paramset(
            channel_address="VCU1769958:1",
            paramset_key_or_link_address=ParamsetKey.VALUES,
            values={"CONTROL_MODE": 1, "SET_POINT_TEMPERATURE": 4.5},
            wait_for_callback=WAIT_FOR_CALLBACK,
            priority=CommandPriority.HIGH,
            retry=True,
        )
        assert climate.mode == ClimateMode.OFF
        assert climate.activity == ClimateActivity.OFF

        await climate.set_mode(mode=ClimateMode.HEAT)
        assert mock_client.method_calls[-1] == call.put_paramset(
            channel_address="VCU1769958:1",
            paramset_key_or_link_address=ParamsetKey.VALUES,
            values={"CONTROL_MODE": 1, "SET_POINT_TEMPERATURE": 5.0},
            wait_for_callback=WAIT_FOR_CALLBACK,
            priority=CommandPriority.HIGH,
            retry=True,
        )
        await climate.set_temperature(temperature=19.5)
        assert mock_client.method_calls[-1] == call.set_value(
            channel_address="VCU1769958:1",
            paramset_key=ParamsetKey.VALUES,
            parameter="SET_POINT_TEMPERATURE",
            value=19.5,
            wait_for_callback=WAIT_FOR_CALLBACK,
            priority=CommandPriority.HIGH,
            retry=True,
        )
        await central.event_coordinator.data_point_event(
            interface_id=const.INTERFACE_ID,
            channel_address="VCU1769958:1",
            parameter="SET_POINT_TEMPERATURE",
            value=19.5,
        )
        await central.event_coordinator.data_point_event(
            interface_id=const.INTERFACE_ID,
            channel_address="VCU1769958:1",
            parameter="SET_POINT_MODE",
            value=_ModeHmIP.MANU.value,
        )
        await central.looper.block_till_done()
        assert climate.mode == ClimateMode.HEAT
        assert climate._old_manu_setpoint == 19.5

        assert climate.profile == ClimateProfile.NONE
        assert climate.profiles == (
            ClimateProfile.BOOST,
            ClimateProfile.NONE,
        )
        await climate.set_profile(profile=ClimateProfile.BOOST)
        assert mock_client.method_calls[-1] == call.set_value(
            channel_address="VCU1769958:1",
            paramset_key=ParamsetKey.VALUES,
            parameter="BOOST_MODE",
            value=True,
            wait_for_callback=WAIT_FOR_CALLBACK,
            priority=CommandPriority.HIGH,
            retry=True,
        )
        await central.event_coordinator.data_point_event(
            interface_id=const.INTERFACE_ID, channel_address="VCU1769958:1", parameter="BOOST_MODE", value=1
        )
        assert climate.profile == ClimateProfile.BOOST

        await climate.set_mode(mode=ClimateMode.AUTO)
        assert mock_client.method_calls[-1] == call.put_paramset(
            channel_address="VCU1769958:1",
            paramset_key_or_link_address=ParamsetKey.VALUES,
            values={"BOOST_MODE": False, "CONTROL_MODE": 0},
            wait_for_callback=WAIT_FOR_CALLBACK,
            priority=CommandPriority.HIGH,
            retry=True,
        )
        await central.event_coordinator.data_point_event(
            interface_id=const.INTERFACE_ID,
            channel_address="VCU1769958:1",
            parameter="SET_POINT_MODE",
            value=_ModeHmIP.AUTO.value,
        )
        await central.event_coordinator.data_point_event(
            interface_id=const.INTERFACE_ID, channel_address="VCU1769958:1", parameter="BOOST_MODE", value=1
        )
        assert climate.mode == ClimateMode.AUTO
        assert climate.profiles == (
            ClimateProfile.BOOST,
            ClimateProfile.NONE,
            "week_program_1",
            "week_program_2",
            "week_program_3",
            "week_program_4",
            "week_program_5",
            "week_program_6",
        )

        await climate.set_mode(mode=ClimateMode.HEAT)
        assert mock_client.method_calls[-1] == call.put_paramset(
            channel_address="VCU1769958:1",
            paramset_key_or_link_address=ParamsetKey.VALUES,
            values={
                "BOOST_MODE": False,
                "CONTROL_MODE": 1,
                "SET_POINT_TEMPERATURE": climate._temperature_for_heat_mode,
            },
            wait_for_callback=None,
            priority=CommandPriority.HIGH,
            retry=True,
        )

        await central.event_coordinator.data_point_event(
            interface_id=const.INTERFACE_ID,
            channel_address="VCU1769958:1",
            parameter="SET_POINT_TEMPERATURE",
            value=19.5,
        )
        await central.event_coordinator.data_point_event(
            interface_id=const.INTERFACE_ID,
            channel_address="VCU1769958:1",
            parameter="SET_POINT_MODE",
            value=_ModeHmIP.MANU.value,
        )
        assert climate.mode == ClimateMode.HEAT
        assert climate.target_temperature == 19.5

        await climate.set_profile(profile=ClimateProfile.NONE)
        assert mock_client.method_calls[-1] == call.put_paramset(
            channel_address="VCU1769958:1",
            paramset_key_or_link_address=ParamsetKey.VALUES,
            values={"BOOST_MODE": False, "CONTROL_MODE": 1, "SET_POINT_TEMPERATURE": 19.5},
            wait_for_callback=None,
            priority=CommandPriority.HIGH,
            retry=True,
        )
        await central.event_coordinator.data_point_event(
            interface_id=const.INTERFACE_ID,
            channel_address="VCU1769958:1",
            parameter="SET_POINT_MODE",
            value=_ModeHmIP.AWAY.value,
        )
        assert climate.profile == ClimateProfile.AWAY

        await central.event_coordinator.data_point_event(
            interface_id=const.INTERFACE_ID,
            channel_address="VCU1769958:1",
            parameter="SET_POINT_MODE",
            value=_ModeHmIP.AUTO.value,
        )
        await climate.set_profile(profile=ClimateProfile.WEEK_PROGRAM_1)
        assert mock_client.method_calls[-1] == call.set_value(
            channel_address="VCU1769958:1",
            paramset_key=ParamsetKey.VALUES,
            parameter="ACTIVE_PROFILE",
            value=1,
            wait_for_callback=WAIT_FOR_CALLBACK,
            priority=CommandPriority.HIGH,
            retry=True,
        )
        assert climate.profile == ClimateProfile.WEEK_PROGRAM_1

        with freeze_time("2023-03-03 08:00:00"):
            await climate.enable_away_mode_by_duration(hours=100, away_temperature=17.0)
        assert mock_client.method_calls[-1] == call.put_paramset(
            channel_address="VCU1769958:1",
            paramset_key_or_link_address=ParamsetKey.VALUES,
            values={
                "SET_POINT_MODE": 2,
                "SET_POINT_TEMPERATURE": 17.0,
                "PARTY_TIME_START": "2023_03_03 07:50",
                "PARTY_TIME_END": "2023_03_07 12:00",
            },
        )

        await climate.enable_away_mode_by_calendar(
            start=datetime(2000, 12, 1), end=datetime(2024, 12, 1), away_temperature=17.0
        )
        assert mock_client.method_calls[-1] == call.put_paramset(
            channel_address="VCU1769958:1",
            paramset_key_or_link_address=ParamsetKey.VALUES,
            values={
                "SET_POINT_MODE": 2,
                "SET_POINT_TEMPERATURE": 17.0,
                "PARTY_TIME_START": "2000_12_01 00:00",
                "PARTY_TIME_END": "2024_12_01 00:00",
            },
        )

        await climate.disable_away_mode()
        assert mock_client.method_calls[-1] == call.put_paramset(
            channel_address="VCU1769958:1",
            paramset_key_or_link_address=ParamsetKey.VALUES,
            values={
                "SET_POINT_MODE": 2,
                "PARTY_TIME_START": "2000_01_01 00:00",
                "PARTY_TIME_END": "2000_01_01 00:00",
            },
        )

        await central.event_coordinator.data_point_event(
            interface_id=const.INTERFACE_ID, channel_address="VCU1769958:1", parameter="BOOST_MODE", value=1
        )
        # The report can still belong to an earlier command, so another profile than the one commanded last is sent.
        await climate.set_profile(profile=ClimateProfile.BOOST)
        call_count = len(mock_client.method_calls)
        await climate.set_profile(profile=ClimateProfile.BOOST)
        assert call_count == len(mock_client.method_calls)

        await central.event_coordinator.data_point_event(
            interface_id=const.INTERFACE_ID,
            channel_address="VCU1769958:1",
            parameter="SET_POINT_TEMPERATURE",
            value=12.0,
        )
        call_count = len(mock_client.method_calls)
        await climate.set_temperature(temperature=12.0)
        assert call_count + 1 == len(mock_client.method_calls)

        await climate.set_mode(mode=ClimateMode.AUTO)
        call_count = len(mock_client.method_calls)
        await climate.set_mode(mode=ClimateMode.AUTO)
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
    async def test_ceipthermostat_wgtc(
        self,
        central_client_factory_with_homegear_client,
    ) -> None:
        """Test CustomDpIpThermostat."""
        central, mock_client, _ = central_client_factory_with_homegear_client
        climate: CustomDpIpThermostat = cast(
            CustomDpIpThermostat, get_prepared_custom_data_point(central, "VCU4105035", 8)
        )
        assert climate.usage == DataPointUsage.CDP_PRIMARY
        assert climate.service_method_names == (
            "disable_away_mode",
            "enable_away_mode_by_calendar",
            "enable_away_mode_by_duration",
            "load_data_point_value",
            "set_mode",
            "set_profile",
            "set_temperature",
        )
        assert climate.min_temp == 5.0
        assert climate.max_temp == 30.0
        assert climate.capabilities.profiles is True
        assert climate.target_temperature_step == 0.5
        assert climate.activity is None
        await central.event_coordinator.data_point_event(
            interface_id=const.INTERFACE_ID, channel_address="VCU4105035:3", parameter="STATE", value=1
        )
        await central.looper.block_till_done()
        assert climate.activity == ClimateActivity.HEAT
        await central.event_coordinator.data_point_event(
            interface_id=const.INTERFACE_ID, channel_address="VCU4105035:3", parameter="STATE", value=0
        )
        await central.looper.block_till_done()
        assert climate.activity == ClimateActivity.IDLE
        assert climate._old_manu_setpoint is None
        assert climate.current_humidity is None
        await central.event_coordinator.data_point_event(
            interface_id=const.INTERFACE_ID, channel_address="VCU4105035:8", parameter="HUMIDITY", value=75
        )
        await central.looper.block_till_done()
        assert climate.current_humidity == 75

        assert climate.target_temperature is None
        await climate.set_temperature(temperature=12.0)
        await central.looper.block_till_done()
        assert mock_client.method_calls[-1] == call.set_value(
            channel_address="VCU4105035:8",
            paramset_key=ParamsetKey.VALUES,
            parameter="SET_POINT_TEMPERATURE",
            value=12.0,
            wait_for_callback=WAIT_FOR_CALLBACK,
            priority=CommandPriority.HIGH,
            retry=True,
        )
        assert climate.target_temperature == 12.0

        assert climate.current_temperature is None
        await central.event_coordinator.data_point_event(
            interface_id=const.INTERFACE_ID, channel_address="VCU4105035:8", parameter="ACTUAL_TEMPERATURE", value=11.0
        )
        await central.looper.block_till_done()
        assert climate.current_temperature == 11.0

        assert climate.mode == ClimateMode.AUTO
        assert climate.modes == (ClimateMode.AUTO, ClimateMode.HEAT, ClimateMode.OFF)
        assert climate.profile == ClimateProfile.NONE

        await climate.set_mode(mode=ClimateMode.OFF)
        assert mock_client.method_calls[-1] == call.put_paramset(
            channel_address="VCU4105035:8",
            paramset_key_or_link_address=ParamsetKey.VALUES,
            values={"CONTROL_MODE": 1, "SET_POINT_TEMPERATURE": 4.5},
            wait_for_callback=WAIT_FOR_CALLBACK,
            priority=CommandPriority.HIGH,
            retry=True,
        )
        assert climate.mode == ClimateMode.OFF
        assert climate.activity == ClimateActivity.OFF

        await climate.set_mode(mode=ClimateMode.HEAT)
        assert mock_client.method_calls[-1] == call.put_paramset(
            channel_address="VCU4105035:8",
            paramset_key_or_link_address=ParamsetKey.VALUES,
            values={"CONTROL_MODE": 1, "SET_POINT_TEMPERATURE": 5.0},
            wait_for_callback=WAIT_FOR_CALLBACK,
            priority=CommandPriority.HIGH,
            retry=True,
        )
        await climate.set_temperature(temperature=19.5)
        assert mock_client.method_calls[-1] == call.set_value(
            channel_address="VCU4105035:8",
            paramset_key=ParamsetKey.VALUES,
            parameter="SET_POINT_TEMPERATURE",
            value=19.5,
            wait_for_callback=WAIT_FOR_CALLBACK,
            priority=CommandPriority.HIGH,
            retry=True,
        )
        await central.event_coordinator.data_point_event(
            interface_id=const.INTERFACE_ID,
            channel_address="VCU4105035:8",
            parameter="SET_POINT_TEMPERATURE",
            value=19.5,
        )
        await central.event_coordinator.data_point_event(
            interface_id=const.INTERFACE_ID,
            channel_address="VCU4105035:8",
            parameter="SET_POINT_MODE",
            value=_ModeHmIP.MANU.value,
        )
        await central.looper.block_till_done()
        assert climate.mode == ClimateMode.HEAT
        assert climate._old_manu_setpoint == 19.5

        assert climate.profile == ClimateProfile.NONE
        assert climate.profiles == (
            ClimateProfile.BOOST,
            ClimateProfile.NONE,
        )
        await climate.set_profile(profile=ClimateProfile.BOOST)
        assert mock_client.method_calls[-1] == call.set_value(
            channel_address="VCU4105035:8",
            paramset_key=ParamsetKey.VALUES,
            parameter="BOOST_MODE",
            value=True,
            wait_for_callback=WAIT_FOR_CALLBACK,
            priority=CommandPriority.HIGH,
            retry=True,
        )
        await central.event_coordinator.data_point_event(
            interface_id=const.INTERFACE_ID, channel_address="VCU4105035:8", parameter="BOOST_MODE", value=1
        )
        assert climate.profile == ClimateProfile.BOOST

        await climate.set_mode(mode=ClimateMode.AUTO)
        assert mock_client.method_calls[-1] == call.put_paramset(
            channel_address="VCU4105035:8",
            paramset_key_or_link_address=ParamsetKey.VALUES,
            values={"BOOST_MODE": False, "CONTROL_MODE": 0},
            wait_for_callback=WAIT_FOR_CALLBACK,
            priority=CommandPriority.HIGH,
            retry=True,
        )
        await central.event_coordinator.data_point_event(
            interface_id=const.INTERFACE_ID,
            channel_address="VCU4105035:8",
            parameter="SET_POINT_MODE",
            value=_ModeHmIP.AUTO.value,
        )
        await central.event_coordinator.data_point_event(
            interface_id=const.INTERFACE_ID, channel_address="VCU4105035:8", parameter="BOOST_MODE", value=1
        )
        assert climate.mode == ClimateMode.AUTO
        assert climate.profiles == (
            ClimateProfile.BOOST,
            ClimateProfile.NONE,
            "week_program_1",
            "week_program_2",
            "week_program_3",
            "week_program_4",
            "week_program_5",
            "week_program_6",
        )

        await climate.set_mode(mode=ClimateMode.HEAT)
        assert mock_client.method_calls[-1] == call.put_paramset(
            channel_address="VCU4105035:8",
            paramset_key_or_link_address=ParamsetKey.VALUES,
            values={
                "BOOST_MODE": False,
                "CONTROL_MODE": 1,
                "SET_POINT_TEMPERATURE": climate._temperature_for_heat_mode,
            },
            wait_for_callback=None,
            priority=CommandPriority.HIGH,
            retry=True,
        )

        await central.event_coordinator.data_point_event(
            interface_id=const.INTERFACE_ID,
            channel_address="VCU4105035:8",
            parameter="SET_POINT_TEMPERATURE",
            value=19.5,
        )
        await central.event_coordinator.data_point_event(
            interface_id=const.INTERFACE_ID,
            channel_address="VCU4105035:8",
            parameter="SET_POINT_MODE",
            value=_ModeHmIP.MANU.value,
        )
        assert climate.mode == ClimateMode.HEAT
        assert climate.target_temperature == 19.5

        await climate.set_profile(profile=ClimateProfile.NONE)
        assert mock_client.method_calls[-1] == call.put_paramset(
            channel_address="VCU4105035:8",
            paramset_key_or_link_address=ParamsetKey.VALUES,
            values={"BOOST_MODE": False, "CONTROL_MODE": 1, "SET_POINT_TEMPERATURE": 19.5},
            wait_for_callback=None,
            priority=CommandPriority.HIGH,
            retry=True,
        )
        await central.event_coordinator.data_point_event(
            interface_id=const.INTERFACE_ID,
            channel_address="VCU4105035:8",
            parameter="SET_POINT_MODE",
            value=_ModeHmIP.AWAY.value,
        )
        assert climate.profile == ClimateProfile.AWAY

        await central.event_coordinator.data_point_event(
            interface_id=const.INTERFACE_ID,
            channel_address="VCU4105035:8",
            parameter="SET_POINT_MODE",
            value=_ModeHmIP.AUTO.value,
        )
        await climate.set_profile(profile=ClimateProfile.WEEK_PROGRAM_1)
        assert mock_client.method_calls[-1] == call.set_value(
            channel_address="VCU4105035:8",
            paramset_key=ParamsetKey.VALUES,
            parameter="ACTIVE_PROFILE",
            value=1,
            wait_for_callback=WAIT_FOR_CALLBACK,
            priority=CommandPriority.HIGH,
            retry=True,
        )
        assert climate.profile == ClimateProfile.WEEK_PROGRAM_1

        with freeze_time("2023-03-03 08:00:00"):
            await climate.enable_away_mode_by_duration(hours=100, away_temperature=17.0)
        assert mock_client.method_calls[-1] == call.put_paramset(
            channel_address="VCU4105035:8",
            paramset_key_or_link_address=ParamsetKey.VALUES,
            values={
                "SET_POINT_MODE": 2,
                "SET_POINT_TEMPERATURE": 17.0,
                "PARTY_TIME_START": "2023_03_03 07:50",
                "PARTY_TIME_END": "2023_03_07 12:00",
            },
        )

        await climate.enable_away_mode_by_calendar(
            start=datetime(2000, 12, 1), end=datetime(2024, 12, 1), away_temperature=17.0
        )
        assert mock_client.method_calls[-1] == call.put_paramset(
            channel_address="VCU4105035:8",
            paramset_key_or_link_address=ParamsetKey.VALUES,
            values={
                "SET_POINT_MODE": 2,
                "SET_POINT_TEMPERATURE": 17.0,
                "PARTY_TIME_START": "2000_12_01 00:00",
                "PARTY_TIME_END": "2024_12_01 00:00",
            },
        )

        await climate.disable_away_mode()
        assert mock_client.method_calls[-1] == call.put_paramset(
            channel_address="VCU4105035:8",
            paramset_key_or_link_address=ParamsetKey.VALUES,
            values={
                "SET_POINT_MODE": 2,
                "PARTY_TIME_START": "2000_01_01 00:00",
                "PARTY_TIME_END": "2000_01_01 00:00",
            },
        )

        await central.event_coordinator.data_point_event(
            interface_id=const.INTERFACE_ID, channel_address="VCU4105035:8", parameter="BOOST_MODE", value=1
        )
        # The report can still belong to an earlier command, so another profile than the one commanded last is sent.
        await climate.set_profile(profile=ClimateProfile.BOOST)
        call_count = len(mock_client.method_calls)
        await climate.set_profile(profile=ClimateProfile.BOOST)
        assert call_count == len(mock_client.method_calls)

        await central.event_coordinator.data_point_event(
            interface_id=const.INTERFACE_ID,
            channel_address="VCU4105035:8",
            parameter="SET_POINT_TEMPERATURE",
            value=12.0,
        )
        call_count = len(mock_client.method_calls)
        await climate.set_temperature(temperature=12.0)
        assert call_count + 1 == len(mock_client.method_calls)

        await climate.set_mode(mode=ClimateMode.AUTO)
        call_count = len(mock_client.method_calls)
        await climate.set_mode(mode=ClimateMode.AUTO)
        assert call_count == len(mock_client.method_calls)


@pytest.mark.xdist_group("godevccu")
class TestClimateIntegration:
    """Integration tests for climate data points with GoDevCCU."""

    @pytest.mark.enable_socket
    @pytest.mark.asyncio
    async def test_climate_ip_with_godevccu(self, central_unit_godevccu_mini) -> None:
        """Test the central."""
        assert central_unit_godevccu_mini

        climate_bwth: BaseCustomDpClimate = cast(
            BaseCustomDpClimate,
            central_unit_godevccu_mini.query_facade.get_custom_data_point(address="VCU1769958", channel_no=1),
        )
        climate_etrv: BaseCustomDpClimate = cast(
            BaseCustomDpClimate,
            central_unit_godevccu_mini.query_facade.get_custom_data_point(address="VCU3609622", channel_no=1),
        )
        assert climate_bwth

        # Access schedule operations via week_profile_data_point
        wp_dp_bwth = climate_bwth.device.week_profile_data_point
        wp_dp_etrv = climate_etrv.device.week_profile_data_point
        assert wp_dp_bwth is not None
        assert wp_dp_etrv is not None

        profile_data = await wp_dp_bwth.get_schedule_profile(profile=ScheduleProfile.P1)
        assert len(profile_data) == 7
        weekday_data = await wp_dp_bwth.get_schedule_weekday(profile=ScheduleProfile.P1, weekday=WeekdayStr.MONDAY)
        # weekday_data is now a JSON-serializable dict with base_temperature and periods
        assert weekday_data["base_temperature"] is not None
        assert isinstance(weekday_data["periods"], list)
        await wp_dp_bwth.set_schedule_profile(profile=ScheduleProfile.P1, profile_data=profile_data)
        await wp_dp_bwth.set_schedule_weekday(
            profile=ScheduleProfile.P1, weekday=WeekdayStr.MONDAY, weekday_data=weekday_data
        )

        # Test validation: temperature out of range (38.0 > max allowed)
        with pytest.raises(ValidationException):
            await wp_dp_bwth.set_schedule_weekday(
                profile=ScheduleProfile.P1,
                weekday=WeekdayStr.MONDAY,
                weekday_data={
                    "base_temperature": 18.0,
                    "periods": [{"starttime": "06:00", "endtime": "08:00", "temperature": 38.0}],
                },
            )

        # Test validation: invalid time format (hour > 24)
        with pytest.raises(ValidationException):
            await wp_dp_bwth.set_schedule_weekday(
                profile=ScheduleProfile.P1,
                weekday=WeekdayStr.MONDAY,
                weekday_data={
                    "base_temperature": 18.0,
                    "periods": [{"starttime": "06:00", "endtime": "25:40", "temperature": 21.0}],
                },
            )

        # Test validation: invalid time format (hour > 24)
        with pytest.raises(ValidationException):
            await wp_dp_bwth.set_schedule_weekday(
                profile=ScheduleProfile.P1,
                weekday=WeekdayStr.MONDAY,
                weekday_data={
                    "base_temperature": 18.0,
                    "periods": [{"starttime": "06:00", "endtime": "35:00", "temperature": 21.0}],
                },
            )

        # Test validation: invalid endtime type (int instead of str)
        with pytest.raises(ValidationException):
            await wp_dp_bwth.set_schedule_weekday(
                profile=ScheduleProfile.P1,
                weekday=WeekdayStr.MONDAY,
                weekday_data={
                    "base_temperature": 18.0,
                    "periods": [{"starttime": "06:00", "endtime": 100, "temperature": 21.0}],
                },
            )
        # Test with simple format: base_temperature 17, periods where temp differs
        manual_week_profile_data = ClimateWeekdaySchedule(
            base_temperature=17.0,
            periods=[
                ClimateSchedulePeriod(starttime="06:00", endtime="07:00", temperature=21.0),
                ClimateSchedulePeriod(starttime="10:00", endtime="23:00", temperature=21.0),
            ],
        )
        await wp_dp_bwth.set_schedule_weekday(
            profile="P1",
            weekday="MONDAY",
            weekday_data=manual_week_profile_data,
        )

        manual_simple_weekday_data = {
            "base_temperature": 16.0,
            "periods": [
                {"temperature": 17.0, "starttime": "05:00", "endtime": "06:00"},
                {"temperature": 22.0, "starttime": "19:00", "endtime": "22:00"},
                {"temperature": 17.0, "starttime": "09:00", "endtime": "15:00"},
            ],
        }
        weekday_data = climate_bwth.device.week_profile._validate_and_convert_simple_to_weekday(
            simple_weekday_data=manual_simple_weekday_data
        )
        assert weekday_data == {
            1: {"endtime": "05:00", "temperature": 16.0},
            2: {"endtime": "06:00", "temperature": 17.0},
            3: {"endtime": "09:00", "temperature": 16.0},
            4: {"endtime": "15:00", "temperature": 17.0},
            5: {"endtime": "19:00", "temperature": 16.0},
            6: {"endtime": "22:00", "temperature": 22.0},
            7: {"endtime": "24:00", "temperature": 16.0},
            8: {"endtime": "24:00", "temperature": 16.0},
            9: {"endtime": "24:00", "temperature": 16.0},
            10: {"endtime": "24:00", "temperature": 16.0},
            11: {"endtime": "24:00", "temperature": 16.0},
            12: {"endtime": "24:00", "temperature": 16.0},
            13: {"endtime": "24:00", "temperature": 16.0},
        }
        await wp_dp_bwth.set_schedule_weekday(
            profile="P1",
            weekday="MONDAY",
            weekday_data=manual_simple_weekday_data,
        )

        manual_simple_weekday_data2 = {"base_temperature": 16.0, "periods": []}
        weekday_data2 = climate_bwth.device.week_profile._validate_and_convert_simple_to_weekday(
            simple_weekday_data=manual_simple_weekday_data2
        )
        assert weekday_data2 == {
            1: {"endtime": "24:00", "temperature": 16.0},
            2: {"endtime": "24:00", "temperature": 16.0},
            3: {"endtime": "24:00", "temperature": 16.0},
            4: {"endtime": "24:00", "temperature": 16.0},
            5: {"endtime": "24:00", "temperature": 16.0},
            6: {"endtime": "24:00", "temperature": 16.0},
            7: {"endtime": "24:00", "temperature": 16.0},
            8: {"endtime": "24:00", "temperature": 16.0},
            9: {"endtime": "24:00", "temperature": 16.0},
            10: {"endtime": "24:00", "temperature": 16.0},
            11: {"endtime": "24:00", "temperature": 16.0},
            12: {"endtime": "24:00", "temperature": 16.0},
            13: {"endtime": "24:00", "temperature": 16.0},
        }
        await wp_dp_bwth.set_schedule_weekday(
            profile="P1",
            weekday="MONDAY",
            weekday_data=manual_simple_weekday_data2,
        )

        with pytest.raises(ValidationException):
            await wp_dp_bwth.set_schedule_weekday(
                profile="P1",
                weekday="MONDAY",
                weekday_data={
                    "base_temperature": 16.0,
                    "periods": [
                        {"temperature": 34.0, "starttime": "05:00", "endtime": "06:00"},
                    ],
                },
            )

        with pytest.raises(ValidationException):
            await wp_dp_bwth.set_schedule_weekday(
                profile="P1",
                weekday="MONDAY",
                weekday_data={"base_temperature": 34.0, "periods": []},
            )

        with pytest.raises(ValidationException):
            await wp_dp_bwth.set_schedule_weekday(
                profile="P1",
                weekday="MONDAY",
                weekday_data={
                    "base_temperature": 16.0,
                    "periods": [
                        {"temperature": 17.0, "starttime": "05:00", "endtime": "06:00"},
                        {"temperature": 22.0, "starttime": "19:00", "endtime": "22:00"},
                        {"temperature": 17.0, "starttime": "09:00", "endtime": "20:00"},
                    ],
                },
            )

        await wp_dp_bwth.set_schedule_profile(
            profile="P1",
            profile_data={
                "MONDAY": {
                    "base_temperature": 16.0,
                    "periods": [
                        {"temperature": 17.0, "starttime": "05:00", "endtime": "06:00"},
                        {"temperature": 22.0, "starttime": "19:00", "endtime": "22:00"},
                        {"temperature": 17.0, "starttime": "09:00", "endtime": "15:00"},
                    ],
                },
                "TUESDAY": {
                    "base_temperature": 16.0,
                    "periods": [
                        {"temperature": 17.0, "starttime": "05:00", "endtime": "06:00"},
                        {"temperature": 22.0, "starttime": "19:00", "endtime": "22:00"},
                        {"temperature": 17.0, "starttime": "09:00", "endtime": "15:00"},
                    ],
                },
            },
        )

        await wp_dp_bwth.set_schedule_profile(
            profile="P1",
            profile_data={
                "MONDAY": {"base_temperature": 16.0, "periods": []},
            },
        )

        manual_simple_weekday_data3 = {
            "base_temperature": 16.0,
            "periods": [
                {"temperature": 17.0, "starttime": "05:00", "endtime": "06:00"},
                {"temperature": 17.0, "starttime": "06:00", "endtime": "07:00"},
                {"temperature": 17.0, "starttime": "07:00", "endtime": "08:00"},
                {"temperature": 17.0, "starttime": "08:00", "endtime": "09:00"},
                {"temperature": 17.0, "starttime": "09:00", "endtime": "10:00"},
                {"temperature": 17.0, "starttime": "10:00", "endtime": "11:00"},
                {"temperature": 17.0, "starttime": "11:00", "endtime": "12:00"},
                {"temperature": 17.0, "starttime": "12:00", "endtime": "13:00"},
                {"temperature": 17.0, "starttime": "13:00", "endtime": "14:00"},
                {"temperature": 17.0, "starttime": "14:00", "endtime": "15:00"},
                {"temperature": 17.0, "starttime": "15:00", "endtime": "16:00"},
            ],
        }
        weekday_data3 = climate_bwth.device.week_profile._validate_and_convert_simple_to_weekday(
            simple_weekday_data=manual_simple_weekday_data3
        )
        assert weekday_data3 == {
            1: {"endtime": "05:00", "temperature": 16.0},
            2: {"endtime": "06:00", "temperature": 17.0},
            3: {"endtime": "07:00", "temperature": 17.0},
            4: {"endtime": "08:00", "temperature": 17.0},
            5: {"endtime": "09:00", "temperature": 17.0},
            6: {"endtime": "10:00", "temperature": 17.0},
            7: {"endtime": "11:00", "temperature": 17.0},
            8: {"endtime": "12:00", "temperature": 17.0},
            9: {"endtime": "13:00", "temperature": 17.0},
            10: {"endtime": "14:00", "temperature": 17.0},
            11: {"endtime": "15:00", "temperature": 17.0},
            12: {"endtime": "16:00", "temperature": 17.0},
            13: {"endtime": "24:00", "temperature": 16.0},
        }
        await wp_dp_bwth.set_schedule_weekday(
            profile="P1",
            weekday="MONDAY",
            weekday_data=manual_simple_weekday_data3,
        )

        await wp_dp_bwth.set_schedule_weekday(
            profile="P1",
            weekday="MONDAY",
            weekday_data={
                "base_temperature": 16.0,
                "periods": [
                    {"temperature": 17.0, "starttime": "05:00", "endtime": "06:00"},
                    {"temperature": 17.0, "starttime": "06:00", "endtime": "07:00"},
                    {"temperature": 17.0, "starttime": "13:00", "endtime": "14:00"},
                    {"temperature": 17.0, "starttime": "14:00", "endtime": "15:00"},
                    {"temperature": 17.0, "starttime": "15:00", "endtime": "16:00"},
                    {"temperature": 17.0, "starttime": "12:00", "endtime": "13:00"},
                    {"temperature": 17.0, "starttime": "07:00", "endtime": "08:00"},
                    {"temperature": 17.0, "starttime": "08:00", "endtime": "09:00"},
                    {"temperature": 17.0, "starttime": "10:00", "endtime": "11:00"},
                    {"temperature": 17.0, "starttime": "11:00", "endtime": "12:00"},
                    {"temperature": 17.0, "starttime": "09:00", "endtime": "10:00"},
                ],
            },
        )

        # 14 entries
        with pytest.raises(ValidationException):
            await wp_dp_bwth.set_schedule_weekday(
                profile="P1",
                weekday="MONDAY",
                weekday_data={
                    "base_temperature": 16.0,
                    "periods": [
                        {"temperature": 17.0, "starttime": "05:00", "endtime": "06:00"},
                        {"temperature": 17.0, "starttime": "06:00", "endtime": "07:00"},
                        {"temperature": 17.0, "starttime": "07:00", "endtime": "08:00"},
                        {"temperature": 17.0, "starttime": "08:00", "endtime": "09:00"},
                        {"temperature": 17.0, "starttime": "09:00", "endtime": "10:00"},
                        {"temperature": 17.0, "starttime": "10:00", "endtime": "11:00"},
                        {"temperature": 17.0, "starttime": "11:00", "endtime": "12:00"},
                        {"temperature": 17.0, "starttime": "12:00", "endtime": "13:00"},
                        {"temperature": 17.0, "starttime": "13:00", "endtime": "14:00"},
                        {"temperature": 17.0, "starttime": "14:00", "endtime": "15:00"},
                        {"temperature": 17.0, "starttime": "15:00", "endtime": "16:00"},
                        {"temperature": 17.0, "starttime": "16:00", "endtime": "17:00"},
                        {"temperature": 22.0, "starttime": "17:00", "endtime": "18:00"},
                        {"temperature": 17.0, "starttime": "18:00", "endtime": "19:00"},
                    ],
                },
            )

        await wp_dp_bwth.copy_schedule_profile(source_profile=ScheduleProfile.P1, target_profile=ScheduleProfile.P2)

        await wp_dp_bwth.copy_schedule_profile(
            source_profile=ScheduleProfile.P1,
            target_profile=ScheduleProfile.P2,
            target_data_point=wp_dp_etrv,
        )

        await wp_dp_bwth.copy_schedule(target_data_point=wp_dp_bwth)

        with pytest.raises(ValidationException):
            await wp_dp_bwth.copy_schedule(target_data_point=wp_dp_etrv)

    @pytest.mark.enable_socket
    @pytest.mark.asyncio
    async def test_reload_schedule_survives_missing_temp_bounds(self, central_unit_godevccu_mini) -> None:
        """
        Regression #3281: a missing temperature bound must not crash schedule caching.

        When a device's SETPOINT paramset description is incomplete, the climate week profile's
        upper bound can be None. Previously the schedule conversion raised an uncaught TypeError
        ("'<=' not supported between 'float' and 'NoneType'") from within
        reload_and_cache_schedule, which prevented the climate entity from being added at all.
        The conversion must now fail with a caught ValidationException so the reload returns
        cleanly and the entity still loads.
        """
        climate_bwth = cast(
            BaseCustomDpClimate,
            central_unit_godevccu_mini.query_facade.get_custom_data_point(address="VCU1769958", channel_no=1),
        )
        week_profile = climate_bwth.device.week_profile
        assert isinstance(week_profile, ClimateWeekProfile)
        # Simulate the incomplete SETPOINT paramset description: upper bound unavailable.
        week_profile._max_temp = None
        # Must not raise; the TypeError regression would propagate out of reload_and_cache_schedule.
        await week_profile.reload_and_cache_schedule(force=True)


class TestClimateHelperMethods:
    """Tests for untested climate helper methods and properties."""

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
    async def test_available_profiles(
        self,
        central_client_factory_with_homegear_client,
    ) -> None:
        """Test available_profiles property."""
        central, _mock_client, _ = central_client_factory_with_homegear_client
        climate: CustomDpRfThermostat = cast(
            CustomDpRfThermostat, get_prepared_custom_data_point(central, "VCU0000341", 2)
        )

        # Access schedule operations via week_profile_data_point
        wp_dp = climate.device.week_profile_data_point
        assert wp_dp is not None
        assert isinstance(wp_dp, ClimateWeekProfileDataPoint)

        # Load schedule first
        await wp_dp.get_schedule_profile(profile=ScheduleProfile.P1)

        # Check available profiles
        available = wp_dp.available_profiles
        assert isinstance(available, tuple)
        # Should have at least P1 after loading it
        assert len(available) > 0, "Should have at least one profile after loading"
        assert all(isinstance(p, ScheduleProfile) for p in available)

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
    async def test_is_state_change_mode(
        self,
        central_client_factory_with_homegear_client,
    ) -> None:
        """Test is_state_change method for mode changes."""
        central, _mock_client, _ = central_client_factory_with_homegear_client
        climate: CustomDpRfThermostat = cast(
            CustomDpRfThermostat, get_prepared_custom_data_point(central, "VCU0000341", 2)
        )

        # Different mode should return True
        current_mode = climate.mode
        new_mode = ClimateMode.AUTO if current_mode != ClimateMode.AUTO else ClimateMode.HEAT
        assert climate.is_state_change(mode=new_mode) is True

        # Same mode should return False
        assert climate.is_state_change(mode=current_mode) is False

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
    async def test_is_state_change_profile(
        self,
        central_client_factory_with_homegear_client,
    ) -> None:
        """Test is_state_change method for profile changes."""
        central, _mock_client, _ = central_client_factory_with_homegear_client
        climate: CustomDpRfThermostat = cast(
            CustomDpRfThermostat, get_prepared_custom_data_point(central, "VCU0000341", 2)
        )

        # Different profile should return True
        current_profile = climate.profile
        new_profile = ClimateProfile.COMFORT if current_profile != ClimateProfile.COMFORT else ClimateProfile.ECO
        assert climate.is_state_change(profile=new_profile) is True

        # Same profile should return False
        assert climate.is_state_change(profile=current_profile) is False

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
    async def test_is_state_change_temperature(
        self,
        central_client_factory_with_homegear_client,
    ) -> None:
        """Test is_state_change method for temperature changes."""
        central, _mock_client, _ = central_client_factory_with_homegear_client
        climate: CustomDpRfThermostat = cast(
            CustomDpRfThermostat, get_prepared_custom_data_point(central, "VCU0000341", 2)
        )

        # Temperature change should return True
        assert climate.is_state_change(temperature=22.0) is True

        # Test with OFF temperature
        await climate.set_temperature(temperature=4.5, do_validate=False)
        temp = climate._temperature_for_heat_mode
        assert temp > 4.5
        assert temp >= climate.min_temp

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
    async def test_optimum_start_stop_property(
        self,
        central_client_factory_with_homegear_client,
    ) -> None:
        """Test optimum_start_stop property for IP thermostat."""
        central, _mock_client, _ = central_client_factory_with_homegear_client
        climate: CustomDpIpThermostat = cast(
            CustomDpIpThermostat, get_prepared_custom_data_point(central, "VCU3609622", 1)
        )

        # optimum_start_stop should be accessible
        optimum = climate.optimum_start_stop
        assert optimum is None or isinstance(optimum, bool)

    def test_party_mode_code_helper_function(self) -> None:
        """Test _party_mode_code helper function."""
        from aiohomematic.model.custom.climate import _party_mode_code

        # Test party mode code generation
        start = datetime(2025, 1, 15, 10, 30)
        end = datetime(2025, 1, 16, 14, 45)
        away_temp = 18.5

        code = _party_mode_code(start=start, end=end, away_temperature=away_temp)

        # Expected format: "18.5,630,15,01,25,885,16,01,25"
        parts = code.split(",")
        assert len(parts) == 9
        assert float(parts[0]) == away_temp
        assert int(parts[1]) == 630  # 10*60 + 30
        assert parts[2] == "15"  # day
        assert parts[3] == "01"  # month
        assert parts[4] == "25"  # year
        assert int(parts[5]) == 885  # 14*60 + 45
        assert parts[6] == "16"  # day
        assert parts[7] == "01"  # month
        assert parts[8] == "25"  # year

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
    async def test_schedule_profile_nos_property(
        self,
        central_client_factory_with_homegear_client,
    ) -> None:
        """Test schedule_profile_nos property."""
        central, _mock_client, _ = central_client_factory_with_homegear_client
        climate_rf: CustomDpRfThermostat = cast(
            CustomDpRfThermostat, get_prepared_custom_data_point(central, "VCU0000341", 2)
        )
        climate_ip: CustomDpIpThermostat = cast(
            CustomDpIpThermostat, get_prepared_custom_data_point(central, "VCU3609622", 1)
        )

        # RF thermostat should return profile count
        assert isinstance(climate_rf.schedule_profile_nos, int)

        # IP thermostat should return profile count
        assert isinstance(climate_ip.schedule_profile_nos, int)
        assert climate_ip.schedule_profile_nos > 0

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
    async def test_temperature_for_heat_mode_ip_thermostat(
        self,
        central_client_factory_with_homegear_client,
    ) -> None:
        """Test _temperature_for_heat_mode property for IP thermostat."""
        central, _mock_client, _ = central_client_factory_with_homegear_client
        climate: CustomDpIpThermostat = cast(
            CustomDpIpThermostat, get_prepared_custom_data_point(central, "VCU3609622", 1)
        )

        # Test with valid temperature
        temp = climate._temperature_for_heat_mode
        assert temp >= climate.min_temp
        assert temp <= climate.max_temp

        # Test with None target temperature
        climate._old_manu_setpoint = None
        temp = climate._temperature_for_heat_mode
        assert temp >= climate.min_temp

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
    async def test_temperature_for_heat_mode_rf_thermostat(
        self,
        central_client_factory_with_homegear_client,
    ) -> None:
        """Test _temperature_for_heat_mode property for RF thermostat."""
        central, _mock_client, _ = central_client_factory_with_homegear_client
        climate: CustomDpRfThermostat = cast(
            CustomDpRfThermostat, get_prepared_custom_data_point(central, "VCU0000341", 2)
        )

        # Test with valid temperature
        temp = climate._temperature_for_heat_mode
        assert temp >= climate.min_temp
        assert temp <= climate.max_temp

        # Test with OFF temperature
        await climate.set_temperature(temperature=4.5, do_validate=False)
        temp = climate._temperature_for_heat_mode
        assert temp > 4.5
        assert temp >= climate.min_temp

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
    async def test_temperature_offset_ip_thermostat(
        self,
        central_client_factory_with_homegear_client,
    ) -> None:
        """Test temperature_offset property for IP thermostat."""
        central, _mock_client, _ = central_client_factory_with_homegear_client
        climate: CustomDpIpThermostat = cast(
            CustomDpIpThermostat, get_prepared_custom_data_point(central, "VCU3609622", 1)
        )

        # Temperature offset should be accessible
        offset = climate.temperature_offset
        assert offset is None or isinstance(offset, float)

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
    async def test_temperature_offset_rf_thermostat(
        self,
        central_client_factory_with_homegear_client,
    ) -> None:
        """Test temperature_offset property for RF thermostat."""
        central, _mock_client, _ = central_client_factory_with_homegear_client
        climate: CustomDpRfThermostat = cast(
            CustomDpRfThermostat, get_prepared_custom_data_point(central, "VCU0000341", 2)
        )

        # Temperature offset should be accessible
        offset = climate.temperature_offset
        assert offset is None or isinstance(offset, str)


class TestClimateSimpleScheduleMethods:
    """Tests for simple schedule methods in climate module."""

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
    async def test_get_schedule(
        self,
        central_client_factory_with_homegear_client,
    ) -> None:
        """Test get_schedule method."""
        central, _mock_client, _ = central_client_factory_with_homegear_client
        climate: CustomDpRfThermostat = cast(
            CustomDpRfThermostat, get_prepared_custom_data_point(central, "VCU0000341", 2)
        )

        # Access schedule operations via week_profile_data_point
        wp_dp = climate.device.week_profile_data_point
        assert wp_dp is not None

        # Load schedule first
        await wp_dp.get_schedule_profile(profile=ScheduleProfile.P1)

        # Get simple schedule - returns JSON-serializable dict
        simple_schedule = await wp_dp.get_schedule()

        assert isinstance(simple_schedule, dict)
        # Should have profiles as keys
        assert len(simple_schedule) > 0
        for profile_str, profile_data in simple_schedule.items():
            assert isinstance(profile_str, str)
            assert isinstance(profile_data, dict)
            # Each profile should have weekdays
            for weekday_str, weekday_data in profile_data.items():
                assert isinstance(weekday_str, str)
                assert isinstance(weekday_data, dict)
                assert "base_temperature" in weekday_data
                assert "periods" in weekday_data
                assert isinstance(weekday_data["base_temperature"], float)
                assert isinstance(weekday_data["periods"], list)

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
    async def test_get_schedule_profile(
        self,
        central_client_factory_with_homegear_client,
    ) -> None:
        """Test get_schedule_profile method."""
        central, _mock_client, _ = central_client_factory_with_homegear_client
        climate: CustomDpRfThermostat = cast(
            CustomDpRfThermostat, get_prepared_custom_data_point(central, "VCU0000341", 2)
        )

        # Access schedule operations via week_profile_data_point
        wp_dp = climate.device.week_profile_data_point
        assert wp_dp is not None

        # Load schedule first
        await wp_dp.get_schedule_profile(profile=ScheduleProfile.P1)

        # Get simple profile - returns JSON-serializable dict
        simple_profile = await wp_dp.get_schedule_profile(profile=ScheduleProfile.P1)

        assert isinstance(simple_profile, dict)
        # Simple profile has weekdays as keys
        for weekday_str, simple_weekday in simple_profile.items():
            assert isinstance(weekday_str, str)
            assert isinstance(simple_weekday, dict)
            # Each period should have starttime, endtime, temperature
            for period in simple_weekday["periods"]:
                assert "starttime" in period
                assert "endtime" in period
                assert "temperature" in period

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
    async def test_get_schedule_weekday(
        self,
        central_client_factory_with_homegear_client,
    ) -> None:
        """Test get_schedule_weekday method."""
        central, _mock_client, _ = central_client_factory_with_homegear_client
        climate: CustomDpRfThermostat = cast(
            CustomDpRfThermostat, get_prepared_custom_data_point(central, "VCU0000341", 2)
        )

        # Access schedule operations via week_profile_data_point
        wp_dp = climate.device.week_profile_data_point
        assert wp_dp is not None

        # Load schedule first
        await wp_dp.get_schedule_profile(profile=ScheduleProfile.P1)

        # Get simple weekday - returns JSON-serializable dict
        simple_weekday = await wp_dp.get_schedule_weekday(profile=ScheduleProfile.P1, weekday=WeekdayStr.MONDAY)

        assert isinstance(simple_weekday, dict)
        assert "base_temperature" in simple_weekday
        assert "periods" in simple_weekday
        # Each period should have required fields
        for period in simple_weekday["periods"]:
            assert "starttime" in period
            assert "endtime" in period
            assert "temperature" in period
            # Start should be before end
            start_minutes = _convert_time_str_to_minutes(time_str=period["starttime"])
            end_minutes = _convert_time_str_to_minutes(time_str=period["endtime"])
            assert start_minutes < end_minutes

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
    async def test_set_schedule(
        self,
        central_client_factory_with_homegear_client,
    ) -> None:
        """Test set_schedule method."""
        central, mock_client, _ = central_client_factory_with_homegear_client
        climate: CustomDpRfThermostat = cast(
            CustomDpRfThermostat, get_prepared_custom_data_point(central, "VCU0000341", 2)
        )

        # Access schedule operations via week_profile_data_point
        wp_dp = climate.device.week_profile_data_point
        assert wp_dp is not None

        # Load schedule first
        await wp_dp.get_schedule_profile(profile=ScheduleProfile.P1)

        # Create simple schedule data
        simple_schedule = {
            ScheduleProfile.P1: {
                WeekdayStr.MONDAY: {
                    "base_temperature": 16.0,
                    "periods": [
                        {
                            "starttime": "06:00",
                            "endtime": "08:00",
                            "temperature": 21.0,
                        },
                        {
                            "starttime": "17:00",
                            "endtime": "22:00",
                            "temperature": 21.0,
                        },
                    ],
                },
            },
        }

        # Set simple schedule
        await wp_dp.set_schedule(schedule_data=simple_schedule)

        # Verify put_paramset was called
        assert mock_client.put_paramset.called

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
    async def test_set_schedule_profile(
        self,
        central_client_factory_with_homegear_client,
    ) -> None:
        """Test set_schedule_profile method."""
        central, mock_client, _ = central_client_factory_with_homegear_client
        climate: CustomDpRfThermostat = cast(
            CustomDpRfThermostat, get_prepared_custom_data_point(central, "VCU0000341", 2)
        )

        # Access schedule operations via week_profile_data_point
        wp_dp = climate.device.week_profile_data_point
        assert wp_dp is not None

        # Load schedule first
        await wp_dp.get_schedule_profile(profile=ScheduleProfile.P1)

        # Create simple profile data
        simple_profile = {
            WeekdayStr.MONDAY: {
                "base_temperature": 16.0,
                "periods": [
                    {
                        "starttime": "07:00",
                        "endtime": "22:00",
                        "temperature": 21.0,
                    },
                ],
            },
            WeekdayStr.TUESDAY: {
                "base_temperature": 16.0,
                "periods": [
                    {
                        "starttime": "07:00",
                        "endtime": "22:00",
                        "temperature": 20.0,
                    },
                ],
            },
        }

        # Set simple profile
        await wp_dp.set_schedule_profile(profile=ScheduleProfile.P1, profile_data=simple_profile)

        # Verify put_paramset was called
        assert mock_client.put_paramset.called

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
    async def test_set_schedule_weekday(
        self,
        central_client_factory_with_homegear_client,
    ) -> None:
        """Test set_schedule_weekday method."""
        central, mock_client, _ = central_client_factory_with_homegear_client
        climate: CustomDpRfThermostat = cast(
            CustomDpRfThermostat, get_prepared_custom_data_point(central, "VCU0000341", 2)
        )

        # Access schedule operations via week_profile_data_point
        wp_dp = climate.device.week_profile_data_point
        assert wp_dp is not None

        # Load schedule first
        await wp_dp.get_schedule_profile(profile=ScheduleProfile.P1)

        # Create simple weekday data
        simple_weekday = {
            "base_temperature": 18.0,
            "periods": [
                {
                    "starttime": "06:00",
                    "endtime": "08:00",
                    "temperature": 21,
                },
                {
                    "starttime": "17:00",
                    "endtime": "22:00",
                    "temperature": 21.0,
                },
            ],
        }

        # Set simple weekday
        await wp_dp.set_schedule_weekday(
            profile=ScheduleProfile.P1,
            weekday=WeekdayStr.MONDAY,
            weekday_data=simple_weekday,
        )

        # Verify put_paramset was called
        assert mock_client.put_paramset.called

        # Verify put_paramset was called with correct parameters
        last_call = mock_client.method_calls[-1]
        assert last_call[0] == "put_paramset"
        assert last_call[2]["channel_address"] == "VCU0000341"
        assert last_call[2]["paramset_key_or_link_address"] == ParamsetKey.MASTER

        # Verify the values contain correct schedule data for MONDAY
        values = last_call[2]["values"]
        # All 13 slots should be present for Monday
        for slot_no in range(1, 14):
            assert f"P1_ENDTIME_MONDAY_{slot_no}" in values
            assert f"P1_TEMPERATURE_MONDAY_{slot_no}" in values

        # Verify specific slot values from simple schedule conversion
        # Note: ENDTIME values are stored as minutes since midnight (integer)
        # Note: TEMPERATURE values are passed as-is to put_paramset and converted to float
        #       by _convert_value when check_against_pd=True (based on paramset description TYPE)
        # Slot 1: 00:00-06:00 at base temp (18.0)
        assert values["P1_ENDTIME_MONDAY_1"] == 360  # 06:00 = 6 * 60
        assert values["P1_TEMPERATURE_MONDAY_1"] == 18.0
        # Slot 2: 06:00-08:00 at heated temp (from input)
        assert values["P1_ENDTIME_MONDAY_2"] == 480  # 08:00 = 8 * 60
        # Temperature passes through unchanged - _convert_value handles int->float conversion
        assert values["P1_TEMPERATURE_MONDAY_2"] in (21, 21.0)
        # Slot 3: 08:00-17:00 at base temp (18.0)
        assert values["P1_ENDTIME_MONDAY_3"] == 1020  # 17:00 = 17 * 60
        assert values["P1_TEMPERATURE_MONDAY_3"] == 18.0
        # Slot 4: 17:00-22:00 at heated temp (from input)
        assert values["P1_ENDTIME_MONDAY_4"] == 1320  # 22:00 = 22 * 60
        assert values["P1_TEMPERATURE_MONDAY_4"] in (21, 21.0)
        # Slot 5: 22:00-24:00 at base temp (18.0)
        assert values["P1_ENDTIME_MONDAY_5"] == 1440  # 24:00 = 24 * 60
        assert values["P1_TEMPERATURE_MONDAY_5"] == 18.0
        # Remaining slots should be filled with 24:00 (1440 minutes)
        for slot_no in range(6, 14):
            assert values[f"P1_ENDTIME_MONDAY_{slot_no}"] == 1440

        # Note: With pessimistic cache updates, the cache won't contain the written data
        # until CONFIG_PENDING = False is received. The put_paramset call above already
        # validates that the data was sent correctly to the CCU.

        # Verify that _check_put_paramset converts integer values to floats
        # (Only for InterfaceClient which has this method)
        client = central.client_coordinator.primary_client
        assert client is not None
        real_client = client._mock_wraps if hasattr(client, "_mock_wraps") else client
        if hasattr(real_client, "_check_put_paramset"):
            # Test that _check_put_paramset converts integer temperatures to float
            test_values = {"P1_TEMPERATURE_MONDAY_2": 21}  # Integer input
            checked_values = real_client._check_put_paramset(
                channel_address="VCU0000341",
                paramset_key=ParamsetKey.MASTER,
                values=test_values,
            )
            assert isinstance(checked_values["P1_TEMPERATURE_MONDAY_2"], float)
            assert checked_values["P1_TEMPERATURE_MONDAY_2"] == 21.0


class TestClimateValidityIrrelevantDataPoints:
    """
    #3255: actuator/activity data points must not block climate validity.

    Heating groups (``HmIP-HEATING`` on the VirtualDevices interface) never receive
    events for actuator values like ``LEVEL``/``STATE``/``VALVE_STATE``, and since the
    #3228 fixes the ``getValue`` fallback returns ``NO_VALUE`` for VirtualDevices. Those
    data points would otherwise stay unrefreshed forever and invalidate the whole climate
    (frozen ``current_temperature``, ``value_state=restored``), while the sibling sensors
    keep updating. They are therefore excluded from the validity-relevant data points.
    """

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
    async def test_ip_heating_group_humidity_heating_cooling_excluded_from_validity(
        self,
        central_client_factory_with_homegear_client,
    ) -> None:
        """HUMIDITY/HEATING_COOLING must not block is_valid for a valve-only heating group (#3279)."""
        central, _mock_client, _ = central_client_factory_with_homegear_client
        climate = cast(CustomDpIpThermostat, get_prepared_custom_data_point(central, "VCU5778428", 1))
        # Preconditions: HUMIDITY and HEATING_COOLING are real, readable data points on the group.
        assert climate._dp_humidity.is_readable
        assert climate._dp_heating_mode.is_readable
        # They must be excluded from the validity-relevant data points (#3279).
        assert climate._dp_humidity not in climate._relevant_data_points
        assert climate._dp_heating_mode not in climate._relevant_data_points
        # Simulate a valve-only group: every value arrives via event EXCEPT the actuator values
        # (LEVEL/STATE) and the wall-thermostat-only values (HUMIDITY/HEATING_COOLING), which such
        # a group never reports.
        excluded = (climate._dp_level, climate._dp_state, climate._dp_humidity, climate._dp_heating_mode)
        for dp in climate._readable_data_points:
            if dp not in excluded:
                dp._set_refreshed_at(refreshed_at=datetime.now())
        assert climate._dp_humidity.is_refreshed is False
        assert climate._dp_heating_mode.is_refreshed is False
        # The climate must be valid even though HUMIDITY/HEATING_COOLING never refreshed.
        assert climate.is_valid is True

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
    async def test_ip_thermostat_level_excluded_from_validity(
        self,
        central_client_factory_with_homegear_client,
    ) -> None:
        """LEVEL/STATE must not block is_valid for an IP thermostat (#3255)."""
        central, _mock_client, _ = central_client_factory_with_homegear_client
        climate = cast(CustomDpIpThermostat, get_prepared_custom_data_point(central, "VCU3609622", 1))
        # Precondition: LEVEL is a real, readable data point on this device.
        assert climate._dp_level.is_readable
        # LEVEL/STATE must be excluded from the validity-relevant data points.
        assert climate._dp_level not in climate._relevant_data_points
        assert climate._dp_state not in climate._relevant_data_points
        # Simulate a heating group: every value arrives via event EXCEPT the actuator
        # values LEVEL/STATE, which the CCU never reports for groups.
        excluded = (climate._dp_level, climate._dp_state)
        for dp in climate._readable_data_points:
            if dp not in excluded:
                dp._set_refreshed_at(refreshed_at=datetime.now())
        assert climate._dp_level.is_refreshed is False
        # The climate must be valid even though LEVEL/STATE never refreshed.
        assert climate.is_valid is True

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
    async def test_ip_thermostat_set_point_mode_excluded_from_validity(
        self,
        central_client_factory_with_homegear_client,
    ) -> None:
        """SET_POINT_MODE must not block is_valid for an IP heating group (#3376)."""
        central, _mock_client, _ = central_client_factory_with_homegear_client
        climate = cast(CustomDpIpThermostat, get_prepared_custom_data_point(central, "VCU5778428", 1))
        # Precondition: SET_POINT_MODE is a real, readable data point on the group channel.
        assert climate._dp_set_point_mode.is_readable
        assert climate._dp_set_point_mode not in climate._relevant_data_points
        # A heating group reports ACTUAL_TEMPERATURE every few minutes and
        # SET_POINT_TEMPERATURE whenever the setpoint changes, but SET_POINT_MODE only when
        # the operating mode actually changes. After a CCU restart the mode therefore has a
        # Timestamp() but no LastTimestamp(), which keeps it out of the ReGa bulk result -
        # and VirtualDevices has no per-parameter getValue fallback to make up for it.
        for parameter, value in (
            ("ACTUAL_TEMPERATURE", 23.9),
            ("SET_POINT_TEMPERATURE", 21.0),
        ):
            await central.event_coordinator.data_point_event(
                interface_id=const.INTERFACE_ID,
                channel_address="VCU5778428:1",
                parameter=parameter,
                value=value,
            )
        assert climate._dp_set_point_mode.is_refreshed is False
        # The climate must be valid so Home Assistant leaves the restored state behind.
        assert climate.is_valid is True
        assert climate.current_temperature == 23.9
        assert climate.target_temperature == 21.0
        # Until SET_POINT_MODE arrives, mode reports its existing AUTO fallback.
        assert climate.mode == ClimateMode.AUTO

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
    async def test_rf_thermostat_control_mode_excluded_from_validity(
        self,
        central_client_factory_with_homegear_client,
    ) -> None:
        """CONTROL_MODE must not block is_valid for an RF thermostat."""
        central, _mock_client, _ = central_client_factory_with_homegear_client
        climate = cast(CustomDpRfThermostat, get_prepared_custom_data_point(central, "VCU0000341", 2))
        # Precondition: CONTROL_MODE is a real, readable data point on the thermal control channel.
        assert climate._dp_control_mode.is_readable
        assert climate._dp_control_mode not in climate._relevant_data_points
        # A wall thermostat reports temperature, setpoint and humidity every few minutes, but
        # CONTROL_MODE only when the operating mode actually changes.
        for parameter, value in (
            ("ACTUAL_TEMPERATURE", 22.5),
            ("SET_TEMPERATURE", 21.0),
            ("ACTUAL_HUMIDITY", 48),
        ):
            await central.event_coordinator.data_point_event(
                interface_id=const.INTERFACE_ID,
                channel_address="VCU0000341:2",
                parameter=parameter,
                value=value,
            )
        assert climate._dp_control_mode.is_refreshed is False
        # The climate must be valid so Home Assistant leaves the restored state behind.
        assert climate.is_valid is True
        assert climate.current_temperature == 22.5
        assert climate.target_temperature == 21.0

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
    async def test_rf_thermostat_valve_state_excluded_from_validity(
        self,
        central_client_factory_with_homegear_client,
    ) -> None:
        """VALVE_STATE must not block is_valid for an RF thermostat (#3255)."""
        central, _mock_client, _ = central_client_factory_with_homegear_client
        climate = cast(CustomDpRfThermostat, get_prepared_custom_data_point(central, "VCU0000050", 4))
        # Precondition: VALVE_STATE is a real, readable data point on this device.
        assert climate._dp_valve_state.is_readable
        assert climate._dp_valve_state not in climate._relevant_data_points
        excluded = (climate._dp_valve_state,)
        for dp in climate._readable_data_points:
            if dp not in excluded:
                dp._set_refreshed_at(refreshed_at=datetime.now())
        assert climate._dp_valve_state.is_refreshed is False
        assert climate.is_valid is True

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
    async def test_simple_rf_thermostat_setpoint_excluded_from_validity(
        self,
        central_client_factory_with_homegear_client,
    ) -> None:
        """SETPOINT must not block is_valid for a simple RF thermostat."""
        central, _mock_client, _ = central_client_factory_with_homegear_client
        climate = cast(CustomDpSimpleRfThermostat, get_prepared_custom_data_point(central, "VCU0000054", 1))
        # Precondition: SETPOINT is a real, readable data point on the regulator channel.
        assert climate._dp_setpoint.is_readable
        assert climate._dp_setpoint not in climate._relevant_data_points
        # HM-CC-TC only reports SETPOINT when the wheel is turned on the device, so after a
        # restart the regulator channel stays silent while the weather channel keeps sending.
        await central.event_coordinator.data_point_event(
            interface_id=const.INTERFACE_ID,
            channel_address="VCU0000054:1",
            parameter="TEMPERATURE",
            value=26.0,
        )
        assert climate._dp_setpoint.is_refreshed is False
        # The climate must be valid so Home Assistant leaves the restored state behind.
        assert climate.is_valid is True
        assert climate.current_temperature == 26.0
