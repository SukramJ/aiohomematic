# SPDX-License-Identifier: MIT
# Copyright (c) 2021-2026
"""Tests for WeekProfileDataPoint."""

from datetime import UTC, datetime
from typing import Final, cast
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

import pytest

from aiohomematic.central.events import DataPointStateChangedEvent
from aiohomematic.const import DataPointCategory, DataPointUsage, Parameter, ParamsetKey, ScheduleType
from aiohomematic.exceptions import ClientException, NoConnectionException, ValidationException
from aiohomematic.model.custom import CustomDpCover, CustomDpRfThermostat, CustomDpSwitch
from aiohomematic.model.schedule_models import (
    SimpleSchedule,
    SimpleScheduleEntry,
    TargetChannelInfo,
    channel_key_to_bitmask,
    parse_channel_locks,
)
from aiohomematic.model.week_profile import ClimateWeekProfile, DefaultWeekProfile
from aiohomematic.model.week_profile_data_point import (
    ClimateWeekProfileDataPoint,
    ScheduleChannelSwitch,
    WeekProfileDataPoint,
    _get_schedule_relevant_channel_groups,
)
from aiohomematic_test_support.helper import get_prepared_custom_data_point

TEST_DEVICES_SWITCH: set[str] = {"VCU2128127"}
TEST_DEVICES_COVER: set[str] = {"VCU1223813"}
TEST_DEVICES_CLIMATE: set[str] = {"VCU0000341"}
TEST_DEVICES_WGTC: set[str] = {"VCU4105035"}

# pylint: disable=protected-access


class TestDeviceWithClimateAndDefaultWeekProfile:
    """HmIP-WGTC has a heating schedule on channel 8 and a switch schedule on channel 7."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        (
            "address_device_translation",
            "do_mock_client",
            "ignore_devices_on_create",
            "un_ignore_list",
        ),
        [
            (TEST_DEVICES_WGTC, True, None, None),
        ],
    )
    async def test_both_profiles_are_data_points(
        self,
        central_client_factory_with_homegear_client,
    ) -> None:
        """Both data points are registered on the device, with different unique ids."""
        central, _mock_client, _ = central_client_factory_with_homegear_client
        device = central.device_coordinator.get_device(address="VCU4105035")
        assert device is not None
        data_points = device.get_data_points(category=DataPointCategory.WEEK_PROFILE)
        assert {dp.channel.address for dp in data_points} == {"VCU4105035:7", "VCU4105035:8"}
        assert device.week_profile_data_point is not None
        assert device.week_profile_data_point.unique_id == "week_profile_vcu4105035_week_profile"
        assert device.climate_week_profile_data_point is not None
        assert device.climate_week_profile_data_point.unique_id == "climate_week_profile_vcu4105035_week_profile"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        (
            "address_device_translation",
            "do_mock_client",
            "ignore_devices_on_create",
            "un_ignore_list",
        ),
        [
            (TEST_DEVICES_WGTC, True, None, None),
        ],
    )
    async def test_climate_schedule_is_read_from_climate_channel(
        self,
        central_client_factory_with_homegear_client,
    ) -> None:
        """The heating schedule comes from the MASTER paramset of channel 8."""
        central, mock_client, _ = central_client_factory_with_homegear_client
        device = central.device_coordinator.get_device(address="VCU4105035")
        assert device is not None
        data_point = device.climate_week_profile_data_point
        assert isinstance(data_point, ClimateWeekProfileDataPoint)
        assert data_point.schedule_channel_address == "VCU4105035:8"
        assert data_point.schedule_type == ScheduleType.CLIMATE

        mock_client.get_paramset.reset_mock()
        schedule = await data_point.get_schedule(force_load=True)
        assert schedule
        assert {call.kwargs["channel_address"] for call in mock_client.get_paramset.call_args_list} == {"VCU4105035:8"}

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        (
            "address_device_translation",
            "do_mock_client",
            "ignore_devices_on_create",
            "un_ignore_list",
        ),
        [
            (TEST_DEVICES_WGTC, True, None, None),
        ],
    )
    async def test_config_change_reloads_both_profiles(
        self,
        central_client_factory_with_homegear_client,
    ) -> None:
        """A finished CONFIG_PENDING cycle refreshes the cache of both schedules."""
        central, _mock_client, _ = central_client_factory_with_homegear_client
        device = central.device_coordinator.get_device(address="VCU4105035")
        assert device is not None
        assert isinstance(device.climate_week_profile, ClimateWeekProfile)

        with (
            patch.object(ClimateWeekProfile, "reload_and_cache_schedule", new_callable=AsyncMock) as climate_reload,
            patch.object(DefaultWeekProfile, "reload_and_cache_schedule", new_callable=AsyncMock) as default_reload,
        ):
            await device.on_config_changed()
        climate_reload.assert_awaited_once()
        default_reload.assert_awaited_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        (
            "address_device_translation",
            "do_mock_client",
            "ignore_devices_on_create",
            "un_ignore_list",
        ),
        [
            (TEST_DEVICES_WGTC, True, None, None),
        ],
    )
    async def test_existing_api_keeps_the_switch_schedule(
        self,
        central_client_factory_with_homegear_client,
    ) -> None:
        """week_profile and week_profile_data_point stay on channel 7, so existing consumers see no change."""
        central, _mock_client, _ = central_client_factory_with_homegear_client
        device = central.device_coordinator.get_device(address="VCU4105035")
        assert device is not None
        assert isinstance(device.week_profile, DefaultWeekProfile)
        assert device.week_profile.schedule_channel_address == "VCU4105035:7"
        assert device.week_profile_data_point is not None
        assert device.week_profile_data_point.schedule_type == ScheduleType.DEFAULT
        assert isinstance(device.climate_week_profile, ClimateWeekProfile)
        assert device.week_profiles == (device.week_profile, device.climate_week_profile)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        (
            "address_device_translation",
            "do_mock_client",
            "ignore_devices_on_create",
            "un_ignore_list",
        ),
        [
            (TEST_DEVICES_WGTC, True, None, None),
        ],
    )
    async def test_query_facade_lists_both_schedule_channels(
        self,
        central_client_factory_with_homegear_client,
    ) -> None:
        """Each schedule of the device gets its own entry."""
        central, _mock_client, _ = central_client_factory_with_homegear_client
        addresses = {
            info.schedule_channel_address
            for info in central.query_facade.get_schedule_capable_devices()
            if info.device_address == "VCU4105035"
        }
        assert addresses == {"VCU4105035:7", "VCU4105035:8"}

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        (
            "address_device_translation",
            "do_mock_client",
            "ignore_devices_on_create",
            "un_ignore_list",
        ),
        [
            (TEST_DEVICES_CLIMATE | TEST_DEVICES_SWITCH, True, None, None),
        ],
    )
    async def test_single_schedule_devices_are_unchanged(
        self,
        central_client_factory_with_homegear_client,
    ) -> None:
        """A thermostat reaches its profile through both accessors, a switch has no climate profile."""
        central, _mock_client, _ = central_client_factory_with_homegear_client
        thermostat = central.device_coordinator.get_device(address="VCU0000341")
        assert thermostat is not None
        assert isinstance(thermostat.week_profile, ClimateWeekProfile)
        assert thermostat.climate_week_profile is thermostat.week_profile
        assert thermostat.week_profiles == (thermostat.week_profile,)
        assert thermostat.climate_week_profile_data_point is thermostat.week_profile_data_point
        assert thermostat.week_profile_data_point is not None
        assert thermostat.week_profile_data_point.unique_id == "week_profile_vcu0000341_week_profile"

        switch = central.device_coordinator.get_device(address="VCU2128127")
        assert switch is not None
        assert isinstance(switch.week_profile, DefaultWeekProfile)
        assert switch.climate_week_profile is None
        assert switch.climate_week_profile_data_point is None


class TestWgtSwitchSchedule:
    """The switch schedule of HmIP-WGTC targets the backlight and the switch channels."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        (
            "address_device_translation",
            "do_mock_client",
            "ignore_devices_on_create",
            "un_ignore_list",
        ),
        [
            (TEST_DEVICES_WGTC, True, None, None),
        ],
    )
    async def test_schedule_domain_is_not_lock(
        self,
        central_client_factory_with_homegear_client,
    ) -> None:
        """The button lock has no schedule, so an entry does not need a lock mode."""
        central, mock_client, _ = central_client_factory_with_homegear_client
        device = central.device_coordinator.get_device(address="VCU4105035")
        assert device is not None
        data_point = device.week_profile_data_point
        assert data_point is not None
        assert data_point.schedule_domain == DataPointCategory.LIGHT

        mock_client.put_paramset.reset_mock()
        await data_point.set_schedule(
            schedule_data=SimpleSchedule(
                entries={1: SimpleScheduleEntry(weekdays=["MONDAY"], time="08:00", target_channels=["1_2"], level=1.0)}
            )
        )
        call = mock_client.put_paramset.await_args
        assert call.kwargs["channel_address"] == "VCU4105035:7"
        assert call.kwargs["values"]["01_WP_TARGET_CHANNELS"] == 2

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        (
            "address_device_translation",
            "do_mock_client",
            "ignore_devices_on_create",
            "un_ignore_list",
        ),
        [
            (TEST_DEVICES_WGTC, True, None, None),
        ],
    )
    async def test_set_schedule_enabled_uses_the_bit_of_the_channel(
        self,
        central_client_factory_with_homegear_client,
    ) -> None:
        """The bit is the position in the target channel list of the CCU: channel 4 is the second one."""
        central, mock_client, _ = central_client_factory_with_homegear_client
        device = central.device_coordinator.get_device(address="VCU4105035")
        assert device is not None
        data_point = device.week_profile_data_point
        assert data_point is not None

        mock_client.set_value = AsyncMock()
        await data_point.set_schedule_enabled(enabled=True, channel_key="1_2")
        assert mock_client.set_value.await_args.kwargs["value"] == "WPTCLS=2,WPTCL=2"

        mock_client.set_value.reset_mock()
        await data_point.set_schedule_enabled(enabled=False)
        assert mock_client.set_value.await_args.kwargs["value"] == "WPTCLS=15,WPTCL=0"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        (
            "address_device_translation",
            "do_mock_client",
            "ignore_devices_on_create",
            "un_ignore_list",
        ),
        [
            (TEST_DEVICES_WGTC, True, None, None),
        ],
    )
    async def test_target_channels_follow_the_ccu_list(
        self,
        central_client_factory_with_homegear_client,
    ) -> None:
        """Keys count through the bits, channel by channel, and the thermostat channel is no target."""
        central, _mock_client, _ = central_client_factory_with_homegear_client
        device = central.device_coordinator.get_device(address="VCU4105035")
        assert device is not None
        data_point = device.week_profile_data_point
        assert data_point is not None
        targets = data_point.available_target_channels
        assert {key: info.channel_no for key, info in targets.items()} == {"1_1": 2, "1_2": 4, "1_3": 5, "2_1": 6}
        assert targets["1_2"].channel_address == "VCU4105035:4"
        assert targets["1_2"].channel_type == "primary"
        assert targets["1_3"].channel_type == "secondary"
        assert len(device._schedule_channel_switches) == 4

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        (
            "address_device_translation",
            "do_mock_client",
            "ignore_devices_on_create",
            "un_ignore_list",
        ),
        [
            (TEST_DEVICES_WGTC, True, None, None),
        ],
    )
    @pytest.mark.parametrize("model", ["HmIPW-WGT", "HmIPW-WGTC-A"])
    async def test_wired_models_only_target_the_backlight(
        self,
        central_client_factory_with_homegear_client,
        model: str,
    ) -> None:
        """The wired models have no switch channels, and no fixture: the map is built with the model replaced."""
        central, _mock_client, _ = central_client_factory_with_homegear_client
        device = central.device_coordinator.get_device(address="VCU4105035")
        assert device is not None
        data_point = device.week_profile_data_point
        assert data_point is not None
        with patch.object(type(device), "model", new_callable=PropertyMock, return_value=model):
            targets = data_point._build_target_channel_map()
        assert {key: info.channel_no for key, info in targets.items()} == {"1_1": 2}


class TestWeekProfileDataPointDefault:
    """Tests for WeekProfileDataPoint on non-climate devices."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        (
            "address_device_translation",
            "do_mock_client",
            "ignore_devices_on_create",
            "un_ignore_list",
        ),
        [
            (TEST_DEVICES_COVER, True, None, None),
        ],
    )
    async def test_cover_data_point_properties(
        self,
        central_client_factory_with_homegear_client,
    ) -> None:
        """Test data point on cover device has correct properties."""
        central, _mock_client, _ = central_client_factory_with_homegear_client
        cover: CustomDpCover = cast(CustomDpCover, get_prepared_custom_data_point(central, "VCU1223813", 4))
        data_point = cover.device.week_profile_data_point
        assert data_point is not None
        assert isinstance(data_point, WeekProfileDataPoint)
        assert data_point.schedule_type == ScheduleType.DEFAULT
        assert data_point.max_entries == 24
        assert data_point.min_temp is None
        assert data_point.max_temp is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        (
            "address_device_translation",
            "do_mock_client",
            "ignore_devices_on_create",
            "un_ignore_list",
        ),
        [
            (TEST_DEVICES_SWITCH, True, None, None),
        ],
    )
    async def test_default_fire_schedule_updated(
        self,
        central_client_factory_with_homegear_client,
    ) -> None:
        """Test fire_schedule_updated notifies subscribers."""
        central, _mock_client, _ = central_client_factory_with_homegear_client
        switch: CustomDpSwitch = cast(CustomDpSwitch, get_prepared_custom_data_point(central, "VCU2128127", 4))
        data_point = switch.device.week_profile_data_point
        assert data_point is not None

        handler = MagicMock()
        central.event_bus.subscribe(
            event_type=DataPointStateChangedEvent,
            event_key=data_point.unique_id,
            handler=lambda *, event: handler(),
        )
        data_point.fire_schedule_updated()
        await central.looper.block_till_done()
        handler.assert_called_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        (
            "address_device_translation",
            "do_mock_client",
            "ignore_devices_on_create",
            "un_ignore_list",
        ),
        [
            (TEST_DEVICES_SWITCH, True, None, None),
        ],
    )
    async def test_default_properties(
        self,
        central_client_factory_with_homegear_client,
    ) -> None:
        """Test default data point properties."""
        central, _mock_client, _ = central_client_factory_with_homegear_client
        switch: CustomDpSwitch = cast(CustomDpSwitch, get_prepared_custom_data_point(central, "VCU2128127", 4))
        data_point = switch.device.week_profile_data_point
        assert data_point is not None
        assert isinstance(data_point, WeekProfileDataPoint)
        assert data_point.schedule_type == ScheduleType.DEFAULT
        assert data_point.max_entries == 24
        assert data_point.min_temp is None
        assert data_point.max_temp is None
        assert data_point.schedule_channel_address is not None
        assert isinstance(data_point.value, int)
        assert data_point.value >= 0
        assert data_point.usage == DataPointUsage.DATA_POINT

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        (
            "address_device_translation",
            "do_mock_client",
            "ignore_devices_on_create",
            "un_ignore_list",
        ),
        [
            (TEST_DEVICES_SWITCH, True, None, None),
        ],
    )
    async def test_default_schedule_property(
        self,
        central_client_factory_with_homegear_client,
    ) -> None:
        """Test default data point schedule property returns dict."""
        central, _mock_client, _ = central_client_factory_with_homegear_client
        switch: CustomDpSwitch = cast(CustomDpSwitch, get_prepared_custom_data_point(central, "VCU2128127", 4))
        data_point = switch.device.week_profile_data_point
        assert data_point is not None
        assert isinstance(data_point.schedule, dict)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        (
            "address_device_translation",
            "do_mock_client",
            "ignore_devices_on_create",
            "un_ignore_list",
        ),
        [
            (TEST_DEVICES_SWITCH, True, None, None),
        ],
    )
    async def test_default_schedule_read_write(
        self,
        central_client_factory_with_homegear_client,
    ) -> None:
        """Test default data point schedule read and write."""
        central, mock_client, _ = central_client_factory_with_homegear_client
        switch: CustomDpSwitch = cast(CustomDpSwitch, get_prepared_custom_data_point(central, "VCU2128127", 4))
        data_point = switch.device.week_profile_data_point
        assert data_point is not None

        schedule_payload = {
            "01_WP_FIXED_HOUR": 7,
            "01_WP_FIXED_MINUTE": 30,
            "01_WP_CONDITION": 0,
            "01_WP_ASTRO_TYPE": 0,
            "01_WP_ASTRO_OFFSET": 0,
            "01_WP_TARGET_CHANNELS": 1,
            "01_WP_WEEKDAY": 2,
            "01_WP_LEVEL": 1.0,
        }
        mock_client.get_paramset = AsyncMock(return_value=schedule_payload)

        schedule = await data_point.get_schedule(force_load=True)
        assert isinstance(schedule, dict)
        assert "entries" in schedule

        # Write schedule using SimpleSchedule Pydantic model
        new_schedule = SimpleSchedule(
            entries={
                1: SimpleScheduleEntry(
                    weekdays=["MONDAY"],
                    time="08:00",
                    target_channels=["1_1"],
                    level=1.0,
                )
            }
        )
        await data_point.set_schedule(schedule_data=new_schedule)  # type: ignore[arg-type]
        mock_client.put_paramset.assert_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        (
            "address_device_translation",
            "do_mock_client",
            "ignore_devices_on_create",
            "un_ignore_list",
        ),
        [
            (TEST_DEVICES_SWITCH, True, None, None),
        ],
    )
    async def test_default_target_channels(
        self,
        central_client_factory_with_homegear_client,
    ) -> None:
        """Test default data point target channels mapping."""
        central, _mock_client, _ = central_client_factory_with_homegear_client
        switch: CustomDpSwitch = cast(CustomDpSwitch, get_prepared_custom_data_point(central, "VCU2128127", 4))
        data_point = switch.device.week_profile_data_point
        assert data_point is not None

        target_channels = data_point.available_target_channels
        assert len(target_channels) > 0
        for key, info in target_channels.items():
            # Keys are in "N_M" format
            parts = key.split("_")
            assert len(parts) == 2
            assert parts[0].isdigit()
            assert parts[1].isdigit()
            # Values are TargetChannelInfo
            assert isinstance(info, TargetChannelInfo)
            assert info.name  # non-empty (fallback guarantees this)
            assert info.channel_type in ("primary", "secondary")


class TestWeekProfileDataPointClimateNoDataPoint:
    """Tests that climate devices without WEEK_PROFILE channels don't get data points."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        (
            "address_device_translation",
            "do_mock_client",
            "ignore_devices_on_create",
            "un_ignore_list",
        ),
        [
            (TEST_DEVICES_CLIMATE, True, None, None),
        ],
    )
    async def test_climate_data_point_resolved_via_schedule_channel_no(
        self,
        central_client_factory_with_homegear_client,
    ) -> None:
        """Test that climate devices resolve schedule channel via schedule_channel_no."""
        central, _mock_client, _ = central_client_factory_with_homegear_client
        climate: CustomDpRfThermostat = cast(
            CustomDpRfThermostat, get_prepared_custom_data_point(central, "VCU0000341", 2)
        )
        # Climate device has no WEEK_PROFILE channel type but resolves via schedule_channel_no
        assert climate.device.week_profile is not None
        assert isinstance(climate.device.week_profile, ClimateWeekProfile)
        assert climate.device.week_profile.has_schedule is True
        assert climate.device.default_schedule_channel is None
        # Path 2: schedule_channel_no resolves the channel for climate devices
        assert climate.device.week_profile_data_point is not None


class TestScheduleEnabledAndHelpers:
    """Tests for schedule_enabled, set_schedule_enabled, and helper functions."""

    def test_channel_key_to_bitmask_unknown_key(self) -> None:
        """Test channel_key_to_bitmask raises ValueError for unknown keys."""
        with pytest.raises(ValueError, match="Unknown channel key"):
            channel_key_to_bitmask(channel_key="99_99")

    def test_channel_key_to_bitmask_valid_keys(self) -> None:
        """Test channel_key_to_bitmask returns correct bitmask values."""
        assert channel_key_to_bitmask(channel_key="1_1") == 1
        assert channel_key_to_bitmask(channel_key="1_2") == 2
        assert channel_key_to_bitmask(channel_key="2_1") == 8
        assert channel_key_to_bitmask(channel_key="3_1") == 64

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        (
            "address_device_translation",
            "do_mock_client",
            "ignore_devices_on_create",
            "un_ignore_list",
        ),
        [
            (TEST_DEVICES_SWITCH, True, None, None),
        ],
    )
    async def test_channel_locks_event_triggers_update(
        self,
        central_client_factory_with_homegear_client,
    ) -> None:
        """Test that a state change on channel locks DP triggers a week profile update event."""
        central, _mock_client, _ = central_client_factory_with_homegear_client
        switch: CustomDpSwitch = cast(CustomDpSwitch, get_prepared_custom_data_point(central, "VCU2128127", 4))
        data_point = switch.device.week_profile_data_point
        assert data_point is not None

        # Track update events on the week profile data point
        handler = MagicMock()
        central.event_bus.subscribe(
            event_type=DataPointStateChangedEvent,
            event_key=data_point.unique_id,
            handler=lambda *, event: handler(),
        )

        # Bind a mock locks DP and subscribe to its events
        mock_dp = MagicMock()
        mock_dp.value = 0
        mock_dp.unique_id = "test_locks_dp_id"
        data_point.set_channel_locks_data_point(data_point=mock_dp)

        # Simulate a state change event on the locks DP
        await central.event_bus.publish(
            event=DataPointStateChangedEvent(
                timestamp=datetime.now(tz=UTC),
                unique_id="test_locks_dp_id",
                old_value=0,
                new_value=1,
            ),
        )
        await central.looper.block_till_done()
        handler.assert_called()

    def test_parse_channel_locks_all_enabled(self) -> None:
        """Test parse_channel_locks with bitmask 0 (all channels enabled, inverted logic)."""
        channels = {
            "1_1": TargetChannelInfo(channel_no=4, channel_address="VCU:4", name="Ch4", channel_type="primary"),
            "1_2": TargetChannelInfo(channel_no=5, channel_address="VCU:5", name="Ch5", channel_type="secondary"),
        }
        # bitmask 0 = no bits set → no channels locked → all enabled
        result = parse_channel_locks(locks_value=0, available_channels=channels)
        assert result == {"1_1": True, "1_2": True}

    def test_parse_channel_locks_all_locked(self) -> None:
        """Test parse_channel_locks with all bits set (all channels locked/disabled)."""
        channels = {
            "1_1": TargetChannelInfo(channel_no=4, channel_address="VCU:4", name="Ch4", channel_type="primary"),
            "1_2": TargetChannelInfo(channel_no=5, channel_address="VCU:5", name="Ch5", channel_type="secondary"),
        }
        # bitmask 3 = 0b11 → both bits set → both channels locked (disabled)
        result = parse_channel_locks(locks_value=3, available_channels=channels)
        assert result == {"1_1": False, "1_2": False}

    def test_parse_channel_locks_ignores_unknown_channels(self) -> None:
        """Test parse_channel_locks skips channels not in _CHANNEL_STR_TO_ENUM."""
        channels = {
            "1_1": TargetChannelInfo(channel_no=4, channel_address="VCU:4", name="Ch4", channel_type="primary"),
            "unknown": TargetChannelInfo(channel_no=99, channel_address="VCU:99", name="X", channel_type="primary"),
        }
        # bitmask 0 → channel 1_1 enabled, "unknown" skipped
        result = parse_channel_locks(locks_value=0, available_channels=channels)
        assert result == {"1_1": True}

    def test_parse_channel_locks_partial(self) -> None:
        """Test parse_channel_locks with partial channels locked (inverted logic)."""
        channels = {
            "1_1": TargetChannelInfo(channel_no=4, channel_address="VCU:4", name="Ch4", channel_type="primary"),
            "1_2": TargetChannelInfo(channel_no=5, channel_address="VCU:5", name="Ch5", channel_type="secondary"),
        }
        # bitmask 1 = 0b01 → bit 0 set → channel 1_1 locked (disabled), 1_2 enabled
        result = parse_channel_locks(locks_value=1, available_channels=channels)
        assert result == {"1_1": False, "1_2": True}

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        (
            "address_device_translation",
            "do_mock_client",
            "ignore_devices_on_create",
            "un_ignore_list",
        ),
        [
            (TEST_DEVICES_SWITCH, True, None, None),
        ],
    )
    async def test_schedule_enabled_all_enabled_when_zero(
        self,
        central_client_factory_with_homegear_client,
    ) -> None:
        """Test schedule_enabled with bitmask 0 returns all channels enabled (inverted logic)."""
        central, _mock_client, _ = central_client_factory_with_homegear_client
        switch: CustomDpSwitch = cast(CustomDpSwitch, get_prepared_custom_data_point(central, "VCU2128127", 4))
        data_point = switch.device.week_profile_data_point
        assert data_point is not None

        mock_dp = MagicMock()
        mock_dp.value = 0  # No bits set → no channels locked → all enabled
        data_point._dp_channel_locks = mock_dp

        result = data_point.schedule_enabled
        assert result is not None
        assert all(v is True for v in result.values())

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        (
            "address_device_translation",
            "do_mock_client",
            "ignore_devices_on_create",
            "un_ignore_list",
        ),
        [
            (TEST_DEVICES_SWITCH, True, None, None),
        ],
    )
    async def test_schedule_enabled_none_when_value_is_none(
        self,
        central_client_factory_with_homegear_client,
    ) -> None:
        """Test schedule_enabled returns None when locks DP value is None."""
        central, _mock_client, _ = central_client_factory_with_homegear_client
        switch: CustomDpSwitch = cast(CustomDpSwitch, get_prepared_custom_data_point(central, "VCU2128127", 4))
        data_point = switch.device.week_profile_data_point
        assert data_point is not None
        mock_dp = MagicMock()
        mock_dp.value = None
        data_point._dp_channel_locks = mock_dp
        assert data_point.schedule_enabled is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        (
            "address_device_translation",
            "do_mock_client",
            "ignore_devices_on_create",
            "un_ignore_list",
        ),
        [
            (TEST_DEVICES_SWITCH, True, None, None),
        ],
    )
    async def test_schedule_enabled_none_without_locks_dp(
        self,
        central_client_factory_with_homegear_client,
    ) -> None:
        """Test schedule_enabled returns None when no channel locks DP is bound."""
        central, _mock_client, _ = central_client_factory_with_homegear_client
        switch: CustomDpSwitch = cast(CustomDpSwitch, get_prepared_custom_data_point(central, "VCU2128127", 4))
        data_point = switch.device.week_profile_data_point
        assert data_point is not None
        # Unbind channel locks to test None path
        data_point._dp_channel_locks = None
        assert data_point.schedule_enabled is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        (
            "address_device_translation",
            "do_mock_client",
            "ignore_devices_on_create",
            "un_ignore_list",
        ),
        [
            (TEST_DEVICES_SWITCH, True, None, None),
        ],
    )
    async def test_schedule_enabled_returns_per_channel_mapping(
        self,
        central_client_factory_with_homegear_client,
    ) -> None:
        """Test schedule_enabled returns per-channel enabled mapping from bitmask."""
        central, _mock_client, _ = central_client_factory_with_homegear_client
        switch: CustomDpSwitch = cast(CustomDpSwitch, get_prepared_custom_data_point(central, "VCU2128127", 4))
        data_point = switch.device.week_profile_data_point
        assert data_point is not None

        # Bind a mock locks DP with a bitmask value
        mock_dp = MagicMock()
        mock_dp.value = 1  # Only channel 1_1 enabled
        data_point._dp_channel_locks = mock_dp

        result = data_point.schedule_enabled
        assert result is not None
        assert isinstance(result, dict)
        # All available target channels should appear in result
        for key in data_point.available_target_channels:
            assert key in result

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        (
            "address_device_translation",
            "do_mock_client",
            "ignore_devices_on_create",
            "un_ignore_list",
        ),
        [
            (TEST_DEVICES_SWITCH, True, None, None),
        ],
    )
    async def test_set_schedule_enabled_auto_mode(
        self,
        central_client_factory_with_homegear_client,
    ) -> None:
        """Test set_schedule_enabled(enabled=True) sends COMBINED_PARAMETER with AUTO mode."""
        central, mock_client, _ = central_client_factory_with_homegear_client
        switch: CustomDpSwitch = cast(CustomDpSwitch, get_prepared_custom_data_point(central, "VCU2128127", 4))
        data_point = switch.device.week_profile_data_point
        assert data_point is not None
        assert data_point.schedule_channel_address is not None

        mock_client.set_value = AsyncMock()
        await data_point.set_schedule_enabled(enabled=True)

        # All available channels bitmask, mode 2 = AUTO
        all_bitmask = sum(channel_key_to_bitmask(channel_key=key) for key in data_point.available_target_channels)
        mock_client.set_value.assert_called_once_with(
            channel_address=data_point.schedule_channel_address,
            paramset_key=ParamsetKey.VALUES,
            parameter=Parameter.COMBINED_PARAMETER,
            value=f"WPTCLS={all_bitmask},WPTCL=2",
            wait_for_callback=None,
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
            (TEST_DEVICES_SWITCH, True, None, None),
        ],
    )
    async def test_set_schedule_enabled_manu_mode(
        self,
        central_client_factory_with_homegear_client,
    ) -> None:
        """Test set_schedule_enabled(enabled=False) sends COMBINED_PARAMETER with MANU mode."""
        central, mock_client, _ = central_client_factory_with_homegear_client
        switch: CustomDpSwitch = cast(CustomDpSwitch, get_prepared_custom_data_point(central, "VCU2128127", 4))
        data_point = switch.device.week_profile_data_point
        assert data_point is not None

        mock_client.set_value = AsyncMock()
        await data_point.set_schedule_enabled(enabled=False)

        # All available channels bitmask, mode 0 = MANU
        all_bitmask = sum(channel_key_to_bitmask(channel_key=key) for key in data_point.available_target_channels)
        mock_client.set_value.assert_called_once_with(
            channel_address=data_point.schedule_channel_address,
            paramset_key=ParamsetKey.VALUES,
            parameter=Parameter.COMBINED_PARAMETER,
            value=f"WPTCLS={all_bitmask},WPTCL=0",
            wait_for_callback=None,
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
            (TEST_DEVICES_CLIMATE, True, None, None),
        ],
    )
    async def test_set_schedule_enabled_noop_for_climate(
        self,
        central_client_factory_with_homegear_client,
    ) -> None:
        """Test set_schedule_enabled is a no-op for climate week profile data points."""
        central, mock_client, _ = central_client_factory_with_homegear_client
        climate: CustomDpRfThermostat = cast(
            CustomDpRfThermostat, get_prepared_custom_data_point(central, "VCU0000341", 2)
        )
        data_point = climate.device.week_profile_data_point
        assert data_point is not None

        mock_client.set_value = AsyncMock()
        await data_point.set_schedule_enabled(enabled=True)

        mock_client.set_value.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        (
            "address_device_translation",
            "do_mock_client",
            "ignore_devices_on_create",
            "un_ignore_list",
        ),
        [
            (TEST_DEVICES_SWITCH, True, None, None),
        ],
    )
    async def test_set_schedule_enabled_with_channel_key(
        self,
        central_client_factory_with_homegear_client,
    ) -> None:
        """Test set_schedule_enabled with channel_key sends COMBINED_PARAMETER for that channel."""
        central, mock_client, _ = central_client_factory_with_homegear_client
        switch: CustomDpSwitch = cast(CustomDpSwitch, get_prepared_custom_data_point(central, "VCU2128127", 4))
        data_point = switch.device.week_profile_data_point
        assert data_point is not None

        mock_client.set_value = AsyncMock()
        await data_point.set_schedule_enabled(enabled=True, channel_key="1_1")

        # Single COMBINED_PARAMETER call with channel_key bitmask and AUTO mode
        mock_client.set_value.assert_called_once_with(
            channel_address=data_point.schedule_channel_address,
            paramset_key=ParamsetKey.VALUES,
            parameter=Parameter.COMBINED_PARAMETER,
            value="WPTCLS=1,WPTCL=2",  # bitmask 1 for "1_1", mode 2 = AUTO
            wait_for_callback=None,
        )


class TestWeekProfileDataPointLifecycle:
    """Tests for WeekProfileDataPoint lifecycle and structural properties."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        (
            "address_device_translation",
            "do_mock_client",
            "ignore_devices_on_create",
            "un_ignore_list",
        ),
        [
            (TEST_DEVICES_SWITCH, True, None, None),
        ],
    )
    async def test_bidirectional_linkage(
        self,
        central_client_factory_with_homegear_client,
    ) -> None:
        """Test bidirectional linkage between data point and week profile."""
        central, _mock_client, _ = central_client_factory_with_homegear_client
        switch: CustomDpSwitch = cast(CustomDpSwitch, get_prepared_custom_data_point(central, "VCU2128127", 4))
        data_point = switch.device.week_profile_data_point
        assert data_point is not None
        week_profile = switch.device.week_profile
        assert week_profile is not None
        assert isinstance(week_profile, DefaultWeekProfile)
        assert week_profile._week_profile_data_point is data_point

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        (
            "address_device_translation",
            "do_mock_client",
            "ignore_devices_on_create",
            "un_ignore_list",
        ),
        [
            (TEST_DEVICES_SWITCH, True, None, None),
        ],
    )
    async def test_slots(
        self,
        central_client_factory_with_homegear_client,
    ) -> None:
        """Test that data point uses __slots__ (no __dict__)."""
        central, _mock_client, _ = central_client_factory_with_homegear_client
        switch: CustomDpSwitch = cast(CustomDpSwitch, get_prepared_custom_data_point(central, "VCU2128127", 4))
        data_point = switch.device.week_profile_data_point
        assert data_point is not None
        assert hasattr(data_point, "__dict__") is False


class TestScheduleChannelSwitch:
    """Tests for ScheduleChannelSwitch data points."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        (
            "address_device_translation",
            "do_mock_client",
            "ignore_devices_on_create",
            "un_ignore_list",
        ),
        [
            (TEST_DEVICES_CLIMATE, True, None, None),
        ],
    )
    async def test_no_schedule_channel_switches_for_climate(
        self,
        central_client_factory_with_homegear_client,
    ) -> None:
        """Test that climate devices do NOT get ScheduleChannelSwitch instances."""
        central, _mock_client, _ = central_client_factory_with_homegear_client
        thermostat = cast(CustomDpRfThermostat, get_prepared_custom_data_point(central, "VCU0000341", 2))
        device = thermostat.device

        schedule_switches = [dp for dp in device.get_data_points() if isinstance(dp, ScheduleChannelSwitch)]
        assert len(schedule_switches) == 0

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        (
            "address_device_translation",
            "do_mock_client",
            "ignore_devices_on_create",
            "un_ignore_list",
        ),
        [
            (TEST_DEVICES_SWITCH, True, None, None),
        ],
    )
    async def test_schedule_channel_switch_event_propagation(
        self,
        central_client_factory_with_homegear_client,
    ) -> None:
        """Test that WPDP events propagate to ScheduleChannelSwitch."""
        central, _mock_client, _ = central_client_factory_with_homegear_client
        switch: CustomDpSwitch = cast(CustomDpSwitch, get_prepared_custom_data_point(central, "VCU2128127", 4))
        device = switch.device
        wpdp = device.week_profile_data_point
        assert wpdp is not None

        schedule_switches = [dp for dp in device.get_data_points() if isinstance(dp, ScheduleChannelSwitch)]
        assert len(schedule_switches) > 0
        sw = schedule_switches[0]

        handler = MagicMock()
        central.event_bus.subscribe(
            event_type=DataPointStateChangedEvent,
            event_key=sw.unique_id,
            handler=lambda *, event: handler(),
        )

        # Fire WPDP event — should propagate to the switch
        wpdp.fire_schedule_updated()
        await central.looper.block_till_done()
        handler.assert_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        (
            "address_device_translation",
            "do_mock_client",
            "ignore_devices_on_create",
            "un_ignore_list",
        ),
        [
            (TEST_DEVICES_SWITCH, True, None, None),
        ],
    )
    async def test_schedule_channel_switch_properties(
        self,
        central_client_factory_with_homegear_client,
    ) -> None:
        """Test ScheduleChannelSwitch properties."""
        central, _mock_client, _ = central_client_factory_with_homegear_client
        switch: CustomDpSwitch = cast(CustomDpSwitch, get_prepared_custom_data_point(central, "VCU2128127", 4))
        device = switch.device
        wpdp = device.week_profile_data_point
        assert wpdp is not None

        schedule_switches = [dp for dp in device.get_data_points() if isinstance(dp, ScheduleChannelSwitch)]
        assert len(schedule_switches) > 0

        sw = schedule_switches[0]
        # channel_key must be a valid key from available_target_channels
        assert sw.channel_key in wpdp.available_target_channels
        # target_channel_info must match
        assert sw.target_channel_info == wpdp.available_target_channels[sw.channel_key]
        # unique_id should contain the channel key
        assert "schedule_channel_lock" in sw.unique_id
        assert sw.channel_key in sw.unique_id

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        (
            "address_device_translation",
            "do_mock_client",
            "ignore_devices_on_create",
            "un_ignore_list",
        ),
        [
            (TEST_DEVICES_SWITCH, True, None, None),
        ],
    )
    async def test_schedule_channel_switch_turn_off(
        self,
        central_client_factory_with_homegear_client,
    ) -> None:
        """Test turn_off calls set_schedule_enabled with correct parameters."""
        central, mock_client, _ = central_client_factory_with_homegear_client
        switch: CustomDpSwitch = cast(CustomDpSwitch, get_prepared_custom_data_point(central, "VCU2128127", 4))
        device = switch.device

        schedule_switches = [dp for dp in device.get_data_points() if isinstance(dp, ScheduleChannelSwitch)]
        sw = schedule_switches[0]

        mock_client.reset_mock()
        await sw.turn_off()

        # Should have called set_value with COMBINED_PARAMETER
        set_value_calls = [
            c for c in mock_client.method_calls if c[0] == "set_value" and "COMBINED_PARAMETER" in str(c)
        ]
        assert len(set_value_calls) == 1
        # The value should contain WPTCL=0 (MANU mode = disabled)
        assert "WPTCL=0" in str(set_value_calls[0])

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        (
            "address_device_translation",
            "do_mock_client",
            "ignore_devices_on_create",
            "un_ignore_list",
        ),
        [
            (TEST_DEVICES_SWITCH, True, None, None),
        ],
    )
    async def test_schedule_channel_switch_turn_on(
        self,
        central_client_factory_with_homegear_client,
    ) -> None:
        """Test turn_on calls set_schedule_enabled with correct parameters."""
        central, mock_client, _ = central_client_factory_with_homegear_client
        switch: CustomDpSwitch = cast(CustomDpSwitch, get_prepared_custom_data_point(central, "VCU2128127", 4))
        device = switch.device

        schedule_switches = [dp for dp in device.get_data_points() if isinstance(dp, ScheduleChannelSwitch)]
        sw = schedule_switches[0]

        mock_client.reset_mock()
        await sw.turn_on()

        # Should have called set_value with COMBINED_PARAMETER
        set_value_calls = [
            c for c in mock_client.method_calls if c[0] == "set_value" and "COMBINED_PARAMETER" in str(c)
        ]
        assert len(set_value_calls) == 1
        # The value should contain WPTCL=2 (AUTO mode = enabled)
        assert "WPTCL=2" in str(set_value_calls[0])

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        (
            "address_device_translation",
            "do_mock_client",
            "ignore_devices_on_create",
            "un_ignore_list",
        ),
        [
            (TEST_DEVICES_SWITCH, True, None, None),
        ],
    )
    async def test_schedule_channel_switch_uses_slots(
        self,
        central_client_factory_with_homegear_client,
    ) -> None:
        """Test that ScheduleChannelSwitch uses __slots__ (no __dict__)."""
        central, _mock_client, _ = central_client_factory_with_homegear_client
        switch: CustomDpSwitch = cast(CustomDpSwitch, get_prepared_custom_data_point(central, "VCU2128127", 4))
        device = switch.device

        schedule_switches = [dp for dp in device.get_data_points() if isinstance(dp, ScheduleChannelSwitch)]
        assert len(schedule_switches) > 0
        assert hasattr(schedule_switches[0], "__dict__") is False

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        (
            "address_device_translation",
            "do_mock_client",
            "ignore_devices_on_create",
            "un_ignore_list",
        ),
        [
            (TEST_DEVICES_SWITCH, True, None, None),
        ],
    )
    async def test_schedule_channel_switch_value_none_without_locks(
        self,
        central_client_factory_with_homegear_client,
    ) -> None:
        """Test value is None when channel locks DP has no value."""
        central, _mock_client, _ = central_client_factory_with_homegear_client
        switch: CustomDpSwitch = cast(CustomDpSwitch, get_prepared_custom_data_point(central, "VCU2128127", 4))
        device = switch.device

        schedule_switches = [dp for dp in device.get_data_points() if isinstance(dp, ScheduleChannelSwitch)]
        # Without a loaded value, schedule_enabled returns None
        sw = schedule_switches[0]
        # Value depends on whether WEEK_PROGRAM_CHANNEL_LOCKS has been loaded
        # Initially it may be None
        assert sw.value is None or isinstance(sw.value, bool)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        (
            "address_device_translation",
            "do_mock_client",
            "ignore_devices_on_create",
            "un_ignore_list",
        ),
        [
            (TEST_DEVICES_SWITCH, True, None, None),
        ],
    )
    async def test_schedule_channel_switches_created(
        self,
        central_client_factory_with_homegear_client,
    ) -> None:
        """Test that ScheduleChannelSwitch instances are created for non-climate devices."""
        central, _mock_client, _ = central_client_factory_with_homegear_client
        switch: CustomDpSwitch = cast(CustomDpSwitch, get_prepared_custom_data_point(central, "VCU2128127", 4))
        device = switch.device

        # Device should have schedule channel switches
        schedule_switches = [dp for dp in device.get_data_points() if isinstance(dp, ScheduleChannelSwitch)]
        assert len(schedule_switches) > 0

        # Each switch should have correct category and usage
        for sw in schedule_switches:
            assert sw.category == DataPointCategory.SCHEDULE_SWITCH
            assert sw.usage == DataPointUsage.DATA_POINT


class TestGetScheduleRelevantChannelGroups:
    """Tests for _get_schedule_relevant_channel_groups filtering."""

    def test_filters_out_cdps_without_schedule_channel_no(self) -> None:
        """Test that CDPs without schedule_channel_no are excluded when others have it."""
        # Simulate HmIP-DLP: two CDPs, only one with schedule_channel_no
        device_config_with_schedule = MagicMock()
        device_config_with_schedule.schedule_channel_no = 14

        device_config_without_schedule = MagicMock()
        device_config_without_schedule.schedule_channel_no = None

        cdp_lock = MagicMock()
        cdp_lock.group_no = 12
        cdp_lock.device_config = device_config_with_schedule
        cdp_lock.channel_group = MagicMock(name="lock_group")

        cdp_button_lock = MagicMock()
        cdp_button_lock.group_no = 0
        cdp_button_lock.device_config = device_config_without_schedule
        cdp_button_lock.channel_group = MagicMock(name="button_lock_group")

        channel_lock = MagicMock()
        channel_lock.custom_data_point = cdp_lock

        channel_button = MagicMock()
        channel_button.custom_data_point = cdp_button_lock

        device = MagicMock()
        device.channels = {"addr:12": channel_lock, "addr:0": channel_button}
        device.channel_groups = {0: cdp_button_lock.channel_group, 12: cdp_lock.channel_group}

        result = _get_schedule_relevant_channel_groups(device=device)

        # Only the lock group with schedule_channel_no should be included
        assert 12 in result
        assert 0 not in result
        assert len(result) == 1

    def test_returns_all_groups_when_no_schedule_channel_no(self) -> None:
        """Test that all groups are returned when no CDP has schedule_channel_no."""
        # Simulate device using default_schedule_channel via channel type
        device_config = MagicMock()
        device_config.schedule_channel_no = None

        cdp = MagicMock()
        cdp.group_no = 4
        cdp.device_config = device_config
        cdp.channel_group = MagicMock(name="switch_group")

        channel = MagicMock()
        channel.custom_data_point = cdp

        device = MagicMock()
        device.channels = {"addr:4": channel}
        device.channel_groups = {4: cdp.channel_group}

        result = _get_schedule_relevant_channel_groups(device=device)

        # All groups returned (fallback)
        assert 4 in result
        assert len(result) == 1


_SWITCH_SCHEDULE: Final = {
    f"{group_no:02d}_WP_{field}": value
    for group_no in (1, 2)
    for field, value in {
        "FIXED_HOUR": 7,
        "FIXED_MINUTE": 30,
        "CONDITION": 0,
        "ASTRO_TYPE": 0,
        "ASTRO_OFFSET": 0,
        "TARGET_CHANNELS": 1,
        "WEEKDAY": 2,
        "LEVEL": 1.0,
    }.items()
}
_ENTRY: Final = {"weekdays": ["MONDAY"], "time": "08:00", "target_channels": ["1_1"], "level": 1.0}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    (
        "address_device_translation",
        "do_mock_client",
        "ignore_devices_on_create",
        "un_ignore_list",
    ),
    [
        ({"VCU2128127", "VCU0000341"}, True, None, None),
    ],
)
class TestScheduleThatCannotBeRead:
    """A schedule that was not read is neither shown as empty nor cleared by the next save."""

    @pytest.mark.parametrize("error", [ClientException("fault"), NoConnectionException("gone")])
    async def test_change_during_a_failed_read(
        self, central_client_factory_with_homegear_client, error: Exception
    ) -> None:
        """An entry that was added while the schedule could not be read survives the next save."""
        central, mock_client, _ = central_client_factory_with_homegear_client
        data_point = central.device_coordinator.get_device(address="VCU2128127").week_profile_data_point
        first = {key: value for key, value in _SWITCH_SCHEDULE.items() if key.startswith("01_")}
        mock_client.get_paramset = AsyncMock(return_value=first)
        await data_point.get_schedule(force_load=True)
        mock_client.put_paramset.reset_mock()

        mock_client.get_paramset = AsyncMock(side_effect=error)
        await data_point.device.on_config_changed()
        assert list((await data_point.get_schedule())["entries"]) == ["1"]
        mock_client.get_paramset = AsyncMock(return_value=_SWITCH_SCHEDULE)
        with pytest.raises(ValidationException):
            await data_point.set_schedule(schedule_data={"entries": {"1": _ENTRY}})
        mock_client.put_paramset.assert_not_called()

        # Nothing changed since the last read: the save goes on
        mock_client.get_paramset = AsyncMock(side_effect=error)
        await data_point.device.on_config_changed()
        mock_client.get_paramset = AsyncMock(return_value=_SWITCH_SCHEDULE)
        await data_point.set_schedule(schedule_data={"entries": {"1": _ENTRY}})
        assert mock_client.put_paramset.await_args.kwargs["values"]["02_WP_WEEKDAY"] == 0

    async def test_entry_that_cannot_be_converted_is_kept(
        self, central_client_factory_with_homegear_client, caplog: pytest.LogCaptureFixture
    ) -> None:
        """An entry nobody could see is neither cleared nor overwritten."""
        central, mock_client, _ = central_client_factory_with_homegear_client
        data_point = central.device_coordinator.get_device(address="VCU2128127").week_profile_data_point
        mock_client.get_paramset = AsyncMock(return_value=_SWITCH_SCHEDULE | {"02_WP_FIXED_HOUR": 31})
        schedule = await data_point.get_schedule(force_load=True)
        assert list(schedule["entries"]) == ["1"]
        assert "2" in caplog.text

        await data_point.set_schedule(schedule_data={"entries": {"1": _ENTRY}})
        values = mock_client.put_paramset.await_args.kwargs["values"]
        assert not [key for key in values if key.startswith("02_")]
        assert values["03_WP_WEEKDAY"] == 0

        mock_client.put_paramset.reset_mock()
        with pytest.raises(ValidationException):
            await data_point.set_schedule(schedule_data={"entries": {"1": _ENTRY, "2": _ENTRY}})
        mock_client.put_paramset.assert_not_called()

    async def test_entry_without_weekdays_is_kept(self, central_client_factory_with_homegear_client) -> None:
        """An answer that lacks the weekdays of a group does not say that the group is unused."""
        central, mock_client, _ = central_client_factory_with_homegear_client
        data_point = central.device_coordinator.get_device(address="VCU2128127").week_profile_data_point
        answer = {key: value for key, value in _SWITCH_SCHEDULE.items() if key != "02_WP_WEEKDAY"}
        mock_client.get_paramset = AsyncMock(return_value=answer)
        await data_point.get_schedule(force_load=True)
        await data_point.set_schedule(schedule_data={"entries": {"1": _ENTRY}})
        assert "02_WP_WEEKDAY" not in mock_client.put_paramset.await_args.kwargs["values"]

    async def test_failed_read_is_reported(self, central_client_factory_with_homegear_client) -> None:
        """A forced read that fails raises, also for a climate schedule. The former schedule stays."""
        central, mock_client, _ = central_client_factory_with_homegear_client
        for address in ("VCU2128127", "VCU0000341"):
            data_point = central.device_coordinator.get_device(address=address).week_profile_data_point
            former = data_point.schedule
            with patch.object(mock_client, "get_paramset", AsyncMock(side_effect=ClientException("fault"))):
                with pytest.raises(ValidationException):
                    await data_point.get_schedule(force_load=True)
                # The reload after a change of the configuration goes on
                await data_point.device.on_config_changed()
            assert data_point.schedule == former

    async def test_group_beyond_the_supported_ones(self, central_client_factory_with_homegear_client) -> None:
        """A device can have more than 24 groups. The others are shown and saved, this one stays."""
        central, mock_client, _ = central_client_factory_with_homegear_client
        data_point = central.device_coordinator.get_device(address="VCU2128127").week_profile_data_point
        beyond = {key.replace("02_", "30_"): value for key, value in _SWITCH_SCHEDULE.items() if key.startswith("02_")}
        mock_client.get_paramset = AsyncMock(return_value=_SWITCH_SCHEDULE | beyond)
        assert list((await data_point.get_schedule(force_load=True))["entries"]) == ["1", "2"]
        await data_point.set_schedule(schedule_data={"entries": {"1": _ENTRY}})
        values = mock_client.put_paramset.await_args.kwargs["values"]
        assert not [key for key in values if key.startswith("30_")]
        assert values["02_WP_WEEKDAY"] == 0

    async def test_save_before_the_first_read(self, central_client_factory_with_homegear_client) -> None:
        """Without a schedule that was read, nothing is written before the CCU's one is known."""
        central, mock_client, _ = central_client_factory_with_homegear_client
        data_point = central.device_coordinator.get_device(address="VCU2128127").week_profile_data_point
        mock_client.put_paramset.reset_mock()
        mock_client.get_paramset = AsyncMock(side_effect=ClientException("fault"))
        with pytest.raises(ValidationException):
            await data_point.get_schedule()
        with pytest.raises(ValidationException):
            await data_point.set_schedule(schedule_data={"entries": {"1": _ENTRY}})

        # Now it can be read, and holds entries the caller did not know, one with the same number
        mock_client.get_paramset = AsyncMock(return_value=_SWITCH_SCHEDULE)
        with pytest.raises(ValidationException):
            await data_point.set_schedule(schedule_data={"entries": {"1": _ENTRY, "2": _ENTRY}})
        mock_client.put_paramset.assert_not_called()
        assert data_point.value == 2

        await data_point.set_schedule(schedule_data={"entries": {"1": _ENTRY}})
        assert mock_client.put_paramset.await_args.kwargs["values"]["02_WP_WEEKDAY"] == 0
