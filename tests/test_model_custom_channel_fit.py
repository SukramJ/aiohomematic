# SPDX-License-Identifier: MIT
# Copyright (c) 2021-2026
"""
Tests for binding the channels of a custom data point to the channels a device carries.

A profile names channel numbers. They are candidates: a channel joins a channel group
and gets a custom data point only if the device carries it and the role accepts its
channel type.
"""

from collections.abc import Mapping

import pytest

from aiohomematic.const import DataPointCategory, DeviceProfile, Field, Parameter
from aiohomematic.model.custom import (
    ChannelGroupConfig,
    CustomDpDimmer,
    CustomDpIpRGBWColorTempLight,
    CustomDpSwitch,
    DeviceConfig,
    DeviceProfileRegistry,
    ProfileConfig,
    get_profile_config,
)
from aiohomematic.model.custom.definition import (
    UnconfirmedChannel,
    _get_channel_types,
    _get_relevant_channels,
    _resolve_channel_groups,
    get_unconfirmed_channels,
)
from aiohomematic.model.week_profile_data_point import ScheduleChannelSwitch

TEST_DEVICES: set[str] = {"VCU4105035", "VCU7603954", "VCU0000108", "VCU8033008"}

# pylint: disable=protected-access

# Channel layouts of the eQ-3 device documentation (crRFD 1.60.1), as used by the
# openccu-loom guards TestWGTBindsDimmerAndSwitchToTheirOwnChannels,
# TestRGBWVariantsBindLightToTheirOwnChannels and TestDRSVariantsGroupOnlyTheirOwnChannels.
_WGT_LAYOUT: tuple[str, ...] = (
    "MAINTENANCE",
    "KEY_TRANSCEIVER",
    "BACKLIGHTING_RECEIVER",
    "SWITCH_TRANSMITTER",
    "SWITCH_VIRTUAL_RECEIVER",
    "SWITCH_VIRTUAL_RECEIVER",
    "SWITCH_VIRTUAL_RECEIVER",
    "SWITCH_WEEK_PROFILE",
)
_LSC_LAYOUT: tuple[str, ...] = ("MAINTENANCE", "UNIVERSAL_LIGHT_RECEIVER", "UNIVERSAL_LIGHT_WEEK_PROFILE")
_RGBW_LAYOUT: tuple[str, ...] = (
    "MAINTENANCE",
    "UNIVERSAL_LIGHT_RECEIVER",
    "UNIVERSAL_LIGHT_RECEIVER",
    "UNIVERSAL_LIGHT_RECEIVER",
    "UNIVERSAL_LIGHT_RECEIVER",
    "UNIVERSAL_LIGHT_WEEK_PROFILE",
)

# Channel layouts of the MAX! thermostats, from the device description files of Homegear
# (Homegear-MAX 19b48df, misc/Device Description Files/BC-RT-TRX-CyG-2.xml, BC-TC-C-WM-4.xml).
_MAX_RADIATOR_THERMOSTAT_TYPES: Mapping[int, str] = {
    0: "MAINTENANCE",
    1: "CLIMATECONTROL_TRANSCEIVER",
    3: "CLIMATECONTROL_RECEIVER",
    4: "WINDOW_SWITCH_RECEIVER",
}
_MAX_WALL_THERMOSTAT_TYPES: Mapping[int, str] = {
    0: "MAINTENANCE",
    1: "CLIMATECONTROL_TRANSCEIVER",
    4: "WINDOW_SWITCH_RECEIVER",
}


def _channel_types(*, layout: tuple[str, ...]) -> Mapping[int, str]:
    """Return the channel types of a layout keyed by channel number."""
    return dict(enumerate(layout))


def _drs_layout(*, week_profile_channel: int) -> tuple[str, ...]:
    """Return the layout of a HmIPW-DRS: maintenance, per output a transmitter and three receivers, week profile."""
    layout: list[str] = []
    for channel_no in range(week_profile_channel + 1):
        if channel_no == 0:
            layout.append("MAINTENANCE")
        elif channel_no == week_profile_channel:
            layout.append("SWITCH_WEEK_PROFILE")
        elif channel_no % 4 == 1:
            layout.append("SWITCH_TRANSMITTER")
        else:
            layout.append("SWITCH_VIRTUAL_RECEIVER")
    return tuple(layout)


def _config(*, model: str, category: DataPointCategory, profile: DeviceProfile) -> DeviceConfig:
    """Return the registered device config of a model for a profile."""
    configs = [
        config
        for config in DeviceProfileRegistry.get_configs(model=model, category=category)
        if config.profile_type == profile
    ]
    assert len(configs) == 1
    return configs[0]


def _groups(
    *, model: str, category: DataPointCategory, profile: DeviceProfile, layout: tuple[str, ...]
) -> list[tuple[int, int | None, tuple[int, ...]]]:
    """Return the confirmed channel groups as (primary, state, secondaries)."""
    return [
        (group.primary_channel, group.state_channel, group.secondary_channels)
        for group in _resolve_channel_groups(
            channel_types=_channel_types(layout=layout),
            profile_config=get_profile_config(profile_type=profile),
            device_config=_config(model=model, category=category, profile=profile),
        )
    ]


class TestResolveChannelGroups:
    """The registered profiles resolve to the channels of the documented layouts."""

    def test_cuxd_blind_binds_its_dimmer_channel(self) -> None:
        """A CUxD blind reported as HM-LC-Bl1-FM has a channel of type DIMMER (homematicip_local#1517)."""
        profile_config = get_profile_config(profile_type=DeviceProfile.RF_COVER)
        device_configs = DeviceProfileRegistry.get_configs(model="HM-LC-Bl1-FM")
        assert [c.profile_type for c in device_configs] == [DeviceProfile.RF_COVER]
        channel_types = {0: "MAINTENANCE", 1: "DIMMER"}
        assert _get_relevant_channels(
            channel_types=channel_types, profile_config=profile_config, device_config=device_configs[0]
        ) == {1}
        assert (
            get_unconfirmed_channels(
                channel_types=channel_types, profile_config=profile_config, device_config=device_configs[0]
            )
            == ()
        )

    @pytest.mark.parametrize(
        ("model", "week_profile_channel", "expected_groups"),
        [
            ("HmIPW-DRS4", 17, [2, 6, 10, 14]),
            ("HmIPW-DRS8", 33, [2, 6, 10, 14, 18, 22, 26, 30]),
        ],
    )
    def test_drs_groups_only_its_own_channels(
        self, model: str, week_profile_channel: int, expected_groups: list[int]
    ) -> None:
        """HmIPW-DRS4 shares the HmIPW-DRS prefix, its week profile channel 17 joins no group."""
        layout = _drs_layout(week_profile_channel=week_profile_channel)
        groups = _groups(model=model, category=DataPointCategory.SWITCH, profile=DeviceProfile.IP_SWITCH, layout=layout)
        assert groups == [(primary, primary - 1, (primary + 1, primary + 2)) for primary in expected_groups]
        members = {
            channel_no for primary, state, secondaries in groups for channel_no in (primary, state, *secondaries)
        }
        assert week_profile_channel not in members

    def test_empty_channel_types_accept_any_type(self) -> None:
        """A profile without declared channel types binds every channel the device carries."""
        profile_config = ProfileConfig(
            profile_type=DeviceProfile.IP_SWITCH,
            channel_group=ChannelGroupConfig(
                secondary_channels=(1, 2),
                state_channel_offset=-1,
                fields={Field.STATE: Parameter.STATE},
            ),
        )
        device_config = _config(model="HmIP-WGT", category=DataPointCategory.SWITCH, profile=DeviceProfile.IP_SWITCH)
        groups = _resolve_channel_groups(
            channel_types={3: "A", 4: "B", 5: "C"},
            profile_config=profile_config,
            device_config=device_config,
        )
        assert [(g.primary_channel, g.state_channel, g.secondary_channels) for g in groups] == [(4, 3, (5,))]

    @pytest.mark.parametrize(
        ("model", "channel_types"),
        [
            ("BC-RT-TRX-CyG", _MAX_RADIATOR_THERMOSTAT_TYPES),
            ("BC-RT-TRX-CyG-2", _MAX_RADIATOR_THERMOSTAT_TYPES),
            ("BC-RT-TRX-CyG-3", _MAX_RADIATOR_THERMOSTAT_TYPES),
            ("BC-RT-TRX-CyN", _MAX_RADIATOR_THERMOSTAT_TYPES),
            ("BC-TC-C-WM-2", _MAX_WALL_THERMOSTAT_TYPES),
            ("BC-TC-C-WM-4", _MAX_WALL_THERMOSTAT_TYPES),
        ],
    )
    def test_max_thermostats_bind_their_climate_channel(self, model: str, channel_types: Mapping[int, str]) -> None:
        """The MAX! thermostats of Homegear get their climate data point on channel 1 (homematicip_local#1495)."""
        profile_config = get_profile_config(profile_type=DeviceProfile.RF_THERMOSTAT)
        device_config = _config(model=model, category=DataPointCategory.CLIMATE, profile=DeviceProfile.RF_THERMOSTAT)
        assert _get_relevant_channels(
            channel_types=channel_types, profile_config=profile_config, device_config=device_config
        ) == {1}
        assert (
            get_unconfirmed_channels(
                channel_types=channel_types, profile_config=profile_config, device_config=device_config
            )
            == ()
        )

    @pytest.mark.parametrize(
        ("model", "layout", "expected_groups"),
        [
            ("HmIP-LSC", _LSC_LAYOUT, [(1, None, ())]),
            ("HmIP-RGBW", _RGBW_LAYOUT, [(1, None, (2, 3, 4))]),
        ],
    )
    def test_rgbw_variants_bind_their_own_channels(
        self, model: str, layout: tuple[str, ...], expected_groups: list[tuple[int, int | None, tuple[int, ...]]]
    ) -> None:
        """HmIP-LSC has one light channel, its channel 2 is the week profile."""
        assert (
            _groups(model=model, category=DataPointCategory.LIGHT, profile=DeviceProfile.IP_RGBW_LIGHT, layout=layout)
            == expected_groups
        )
        assert _get_relevant_channels(
            channel_types=_channel_types(layout=layout),
            profile_config=get_profile_config(profile_type=DeviceProfile.IP_RGBW_LIGHT),
            device_config=_config(model=model, category=DataPointCategory.LIGHT, profile=DeviceProfile.IP_RGBW_LIGHT),
        ) == {channel_no for primary, _, secondaries in expected_groups for channel_no in (primary, *secondaries)}

    @pytest.mark.parametrize("model", ["HmIP-WGT", "HmIP-WGT-A", "HmIP-WGTC", "HmIP-WGTC-A"])
    def test_wgt_binds_dimmer_and_switch_to_their_own_channels(self, model: str) -> None:
        """The backlight is a dimmer on channel 2 only, the switch group is 3 to 6."""
        assert _groups(
            model=model, category=DataPointCategory.LIGHT, profile=DeviceProfile.IP_DIMMER, layout=_WGT_LAYOUT
        ) == [(2, None, ())]
        assert _groups(
            model=model, category=DataPointCategory.SWITCH, profile=DeviceProfile.IP_SWITCH, layout=_WGT_LAYOUT
        ) == [(4, 3, (5, 6))]
        assert get_unconfirmed_channels(
            channel_types=_channel_types(layout=_WGT_LAYOUT),
            profile_config=get_profile_config(profile_type=DeviceProfile.IP_DIMMER),
            device_config=_config(model=model, category=DataPointCategory.LIGHT, profile=DeviceProfile.IP_DIMMER),
        ) == (
            UnconfirmedChannel(
                profile_type=DeviceProfile.IP_DIMMER, role="state", channel_no=1, channel_type="KEY_TRANSCEIVER"
            ),
            UnconfirmedChannel(
                profile_type=DeviceProfile.IP_DIMMER, role="secondary", channel_no=3, channel_type="SWITCH_TRANSMITTER"
            ),
            UnconfirmedChannel(
                profile_type=DeviceProfile.IP_DIMMER,
                role="secondary",
                channel_no=4,
                channel_type="SWITCH_VIRTUAL_RECEIVER",
            ),
        )


class TestChannelFitOnDevices:
    """The fixture devices bind only the channels they carry."""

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
    async def test_absent_channels_join_no_group(self, central_client_factory_with_homegear_client) -> None:
        """HM-LC-Dim1T-Pl has no virtual channels 2 and 3, HB-LC-Bl1-Velux no channel 2."""
        central, _, _ = central_client_factory_with_homegear_client

        dimmer = central.device_coordinator.get_device(address="VCU0000108")
        assert dimmer._group_channels == {1: {1}}
        dimmer_dp = dimmer.get_channel(channel_address="VCU0000108:1").custom_data_point
        assert isinstance(dimmer_dp, CustomDpDimmer)
        assert dimmer_dp.channel_group.secondary_channels == ()
        assert dimmer_dp.get_channel_group_addresses() == frozenset({"VCU0000108:1"})

        cover = central.device_coordinator.get_device(address="VCU8033008")
        assert cover._group_channels == {1: {1}}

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
    async def test_lsc_has_no_light_on_the_week_profile_channel(
        self, central_client_factory_with_homegear_client
    ) -> None:
        """HmIP-LSC: channel 2 is UNIVERSAL_LIGHT_WEEK_PROFILE, channels 3 and 4 do not exist."""
        central, _, _ = central_client_factory_with_homegear_client
        device = central.device_coordinator.get_device(address="VCU7603954")

        assert device._group_channels == {1: {1}}
        light = device.get_channel(channel_address="VCU7603954:1").custom_data_point
        assert isinstance(light, CustomDpIpRGBWColorTempLight)
        assert light.channel_group.secondary_channels == ()

        week_profile_channel = device.get_channel(channel_address="VCU7603954:2")
        assert week_profile_channel.type_name == "UNIVERSAL_LIGHT_WEEK_PROFILE"
        assert week_profile_channel.custom_data_point is None
        assert week_profile_channel.group_no is None

        schedule_switches = [
            dp
            for dp in device.get_data_points(category=DataPointCategory.SCHEDULE_SWITCH)
            if isinstance(dp, ScheduleChannelSwitch)
        ]
        assert {dp.unique_id for dp in schedule_switches} == {
            "schedule_channel_switch_vcu7603954_schedule_channel_lock_1_1"
        }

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
    async def test_wgtc_groups_backlight_and_switch_apart(self, central_client_factory_with_homegear_client) -> None:
        """HmIP-WGTC: the backlight group is channel 2 alone, the switch group is 3 to 6."""
        central, _, _ = central_client_factory_with_homegear_client
        device = central.device_coordinator.get_device(address="VCU4105035")

        assert device._group_channels == {0: {0}, 2: {2}, 4: {3, 4, 5, 6}, 8: {8}}
        assert {
            channel.no: channel.group_no for channel in device.channels.values() if channel.no in (1, 2, 3, 4, 5, 6)
        } == {1: None, 2: 2, 3: 4, 4: 4, 5: 4, 6: 4}
        # One multi-channel group is left, so the device splits into no sub devices.
        assert device.has_sub_devices is False

        backlight = device.get_channel(channel_address="VCU4105035:2").custom_data_point
        assert isinstance(backlight, CustomDpDimmer)
        assert backlight.channel_group.secondary_channels == ()
        assert backlight.channel_group.state_channel is None

        assert device.get_channel(channel_address="VCU4105035:1").custom_data_point is None
        assert device.get_channel(channel_address="VCU4105035:3").custom_data_point is None

        switch = device.get_channel(channel_address="VCU4105035:4").custom_data_point
        assert isinstance(switch, CustomDpSwitch)
        assert switch.group_no == 4
        assert switch.channel_group.primary_channel == 4
        assert switch.channel_group.state_channel == 3
        assert switch.channel_group.secondary_channels == (5, 6)
        assert switch._data_points[Field.GROUP_STATE].unique_id == "vcu4105035_3_state"


def _unconfirmed_of_fleet(*, central) -> set[tuple[str, str, str, str, int, str | None]]:
    """Return (address, model, profile, role, channel_no, channel_type) of every unconfirmed channel."""
    unconfirmed: set[tuple[str, str, str, str, int, str | None]] = set()
    for device in central.device_registry.devices:
        channel_types = _get_channel_types(device=device)
        for device_config in DeviceProfileRegistry.get_configs(model=device.model):
            unconfirmed.update(
                (device.address, device.model, str(item.profile_type), item.role, item.channel_no, item.channel_type)
                for item in get_unconfirmed_channels(
                    channel_types=channel_types,
                    profile_config=get_profile_config(profile_type=device_config.profile_type),
                    device_config=device_config,
                )
            )
    return unconfirmed


class TestProfilesFitEveryFixture:
    """
    Every channel a profile names and a fixture device does not confirm is listed here.

    A new entry is a change of what a device binds: either the registration or the
    channel types of the profile are wrong for that model, or the entry is a layout
    fact to record here with its reason.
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
            (None, True, None, None),
        ],
    )
    async def test_ccu_session(self, central_client_factory_with_ccu_client) -> None:
        """Every device of the CCU session confirms every channel its profiles name."""
        central, _, _ = central_client_factory_with_ccu_client
        assert len(central.device_registry.devices) == 123
        assert _unconfirmed_of_fleet(central=central) == set()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        (
            "address_device_translation",
            "do_mock_client",
            "ignore_devices_on_create",
            "un_ignore_list",
        ),
        [
            (None, True, None, None),
        ],
    )
    async def test_godevccu_session(self, central_client_factory_with_homegear_client) -> None:
        """The godevccu fleet has 17 unconfirmed channels on 8 devices."""
        central, _, _ = central_client_factory_with_homegear_client
        assert len(central.device_registry.devices) == 401
        assert _unconfirmed_of_fleet(central=central) == {
            # The registration names channels 1 and 2, the Velux actuator has one.
            ("VCU8033008", "HB-LC-Bl1-Velux", "RfCover", "primary", 2, None),
            # These five dimmers have no virtual dimmer channels.
            ("VCU0000108", "HM-LC-Dim1T-Pl", "RfDimmerWithVirtChannel", "secondary", 2, None),
            ("VCU0000108", "HM-LC-Dim1T-Pl", "RfDimmerWithVirtChannel", "secondary", 3, None),
            ("VCU0000109", "HM-LC-Dim1T-CV", "RfDimmerWithVirtChannel", "secondary", 2, None),
            ("VCU0000109", "HM-LC-Dim1T-CV", "RfDimmerWithVirtChannel", "secondary", 3, None),
            ("VCU0000111", "HM-LC-Dim1T-FM", "RfDimmerWithVirtChannel", "secondary", 2, None),
            ("VCU0000111", "HM-LC-Dim1T-FM", "RfDimmerWithVirtChannel", "secondary", 3, None),
            ("VCU0000121", "HM-LC-Dim1L-Pl", "RfDimmerWithVirtChannel", "secondary", 2, None),
            ("VCU0000121", "HM-LC-Dim1L-Pl", "RfDimmerWithVirtChannel", "secondary", 3, None),
            ("VCU0000122", "HM-LC-Dim1L-CV", "RfDimmerWithVirtChannel", "secondary", 2, None),
            ("VCU0000122", "HM-LC-Dim1L-CV", "RfDimmerWithVirtChannel", "secondary", 3, None),
            # HmIP-LSC shares the profile of HmIP-RGBW and has one light channel.
            ("VCU7603954", "HmIP-LSC", "IPRGBW", "secondary", 2, "UNIVERSAL_LIGHT_WEEK_PROFILE"),
            ("VCU7603954", "HmIP-LSC", "IPRGBW", "secondary", 3, None),
            ("VCU7603954", "HmIP-LSC", "IPRGBW", "secondary", 4, None),
            # The backlight of HmIP-WGTC uses the dimmer profile, its neighbours are the key and the switch.
            ("VCU4105035", "HmIP-WGTC", "IPDimmer", "state", 1, "KEY_TRANSCEIVER"),
            ("VCU4105035", "HmIP-WGTC", "IPDimmer", "secondary", 3, "SWITCH_TRANSMITTER"),
            ("VCU4105035", "HmIP-WGTC", "IPDimmer", "secondary", 4, "SWITCH_VIRTUAL_RECEIVER"),
        }
