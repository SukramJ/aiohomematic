# SPDX-License-Identifier: MIT
# Copyright (c) 2021-2026
"""
Contract tests for the channel types of a channel group.

STABILITY GUARANTEE
-------------------
A profile names channel numbers. They are candidates: a channel is bound only if the
device carries it and the role accepts its channel type. An empty type list accepts
any type, which would turn the check off for every model of that profile.

The contract ensures that:
1. Every registered profile declares the channel types of every role it uses.
2. The declared channel types are the ones openccu-loom declares
   (internal/model/custom/profile_configs.go), so both stacks bind the same channels.
"""

from aiohomematic.const import DeviceProfile
from aiohomematic.model.custom import DeviceConfig, DeviceProfileRegistry, get_profile_config

# profile -> (primary, secondary, state) channel types.
# Source: openccu-loom internal/model/custom/profile_configs.go, ProfileConfigs
# (PrimaryChannelTypes, SecondaryChannelTypes, StateChannelTypes), commit 3aa6e22a (0.115.0).
# CLIMATECONTROL_TRANSCEIVER (MAX! thermostats on Homegear) was added to both stacks for homematicip_local#1495,
# DIMMER as a cover channel (CUxD blinds reported as HM-LC-Bl1-FM) for homematicip_local#1517.
_EXPECTED_CHANNEL_TYPES: dict[DeviceProfile, tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]] = {
    DeviceProfile.IP_ACCESS_PERMISSION: (("ACCESS_RECEIVER", "ACCESS_TRANSCEIVER"), (), ()),
    DeviceProfile.IP_BUTTON_LOCK: (("MAINTENANCE", "MAINTENANCE_BAT_BL", "MAINTENANCE_BAT_CL"), (), ()),
    DeviceProfile.IP_COVER: (
        ("BLIND_VIRTUAL_RECEIVER", "SHUTTER_VIRTUAL_RECEIVER"),
        ("BLIND_VIRTUAL_RECEIVER", "SHUTTER_VIRTUAL_RECEIVER"),
        ("BLIND_TRANSMITTER", "SHUTTER_TRANSMITTER"),
    ),
    DeviceProfile.IP_DIMMER: (
        ("BACKLIGHTING_RECEIVER", "DIMMER_VIRTUAL_RECEIVER"),
        ("DIMMER_VIRTUAL_RECEIVER",),
        ("DIMMER_TRANSMITTER",),
    ),
    DeviceProfile.IP_DRG_DALI: (("UNIVERSAL_LIGHT_RECEIVER",), (), ()),
    DeviceProfile.IP_FIXED_COLOR_LIGHT: (
        ("DIMMER_VIRTUAL_RECEIVER",),
        ("DIMMER_VIRTUAL_RECEIVER",),
        ("DIMMER_TRANSMITTER",),
    ),
    DeviceProfile.IP_GARAGE: (("DOOR_RECEIVER",), (), ()),
    DeviceProfile.IP_HDM: (("SHADING_RECEIVER",), (), ()),
    DeviceProfile.IP_IRRIGATION_VALVE: (
        ("WATER_SWITCH_VIRTUAL_RECEIVER",),
        ("WATER_SWITCH_VIRTUAL_RECEIVER",),
        (),
    ),
    DeviceProfile.IP_LOCK: (("DOOR_LOCK_STATE_TRANSMITTER", "DOOR_LOCK_TRANSCEIVER"), (), ()),
    DeviceProfile.IP_RGBW_LIGHT: (("UNIVERSAL_LIGHT_RECEIVER",), ("UNIVERSAL_LIGHT_RECEIVER",), ()),
    DeviceProfile.IP_SIMPLE_FIXED_COLOR_LIGHT_WIRED: (("OPTICAL_SIGNAL_RECEIVER",), (), ()),
    DeviceProfile.IP_SIREN: (("ALARM_SWITCH_VIRTUAL_RECEIVER",), (), ()),
    DeviceProfile.IP_SIREN_SMOKE: (("SMOKE_DETECTOR",), (), ()),
    DeviceProfile.IP_SOUND_PLAYER: (("ACOUSTIC_SIGNAL_VIRTUAL_RECEIVER",), (), ()),
    DeviceProfile.IP_SOUND_PLAYER_LED: (("DIMMER_VIRTUAL_RECEIVER",), (), ()),
    DeviceProfile.IP_SWITCH: (
        ("SWITCH_VIRTUAL_RECEIVER",),
        ("SWITCH_VIRTUAL_RECEIVER",),
        ("SWITCH_TRANSMITTER",),
    ),
    DeviceProfile.IP_TEXT_DISPLAY: (("ACOUSTIC_DISPLAY_RECEIVER",), (), ()),
    DeviceProfile.IP_THERMOSTAT: (("CLIMATE_TRANSCEIVER", "HEATING_CLIMATECONTROL_TRANSCEIVER"), (), ()),
    DeviceProfile.IP_THERMOSTAT_GROUP: (("HEATING_CLIMATECONTROL_TRANSCEIVER",), (), ()),
    DeviceProfile.RF_BUTTON_LOCK: ((), (), ()),
    DeviceProfile.RF_COVER: (("BLIND", "DIMMER", "JALOUSIE", "WINMATIC"), (), ()),
    DeviceProfile.RF_DIMMER: (("DIMMER", "VIRTUAL_DIMMER"), (), ()),
    DeviceProfile.RF_DIMMER_COLOR: (("DIMMER",), (), ()),
    DeviceProfile.RF_DIMMER_COLOR_FIXED: (("DIMMER",), (), ()),
    DeviceProfile.RF_DIMMER_COLOR_TEMP: (("DUAL_WHITE_BRIGHTNESS", "VIRTUAL_DUAL_WHITE_BRIGHTNESS"), (), ()),
    DeviceProfile.RF_DIMMER_WITH_VIRT_CHANNEL: (("DIMMER",), ("VIRTUAL_DIMMER",), ()),
    DeviceProfile.RF_LOCK: (("KEYMATIC",), (), ()),
    DeviceProfile.RF_THERMOSTAT: (
        ("CLIMATECONTROL_RT_TRANSCEIVER", "CLIMATECONTROL_TRANSCEIVER", "THERMALCONTROL_TRANSMIT"),
        (),
        (),
    ),
    DeviceProfile.RF_THERMOSTAT_GROUP: (("CLIMATECONTROL_RT_TRANSCEIVER",), (), ()),
    DeviceProfile.SIMPLE_RF_THERMOSTAT: (("WEATHER",), (), ()),
}


def _registered_profiles() -> set[DeviceProfile]:
    """Return every profile a model is registered for."""
    profiles: set[DeviceProfile] = set()
    for category_configs in DeviceProfileRegistry._configs.values():  # pylint: disable=protected-access
        for entry in category_configs.values():
            configs: tuple[DeviceConfig, ...] = entry if isinstance(entry, tuple) else (entry,)
            profiles.update(config.profile_type for config in configs)
    return profiles


class TestChannelGroupTypesContract:
    """Every registered profile declares the channel types of its roles."""

    def test_channel_types_match_openccu_loom(self) -> None:
        """The declared channel types are the ones openccu-loom declares."""
        for profile in sorted(_registered_profiles()):
            cg = get_profile_config(profile_type=profile).channel_group
            assert (
                cg.primary_channel_types,
                cg.secondary_channel_types,
                cg.state_channel_types,
            ) == _EXPECTED_CHANNEL_TYPES[profile], profile

    def test_every_registered_profile_is_pinned(self) -> None:
        """A newly registered profile has to be added to the expected channel types."""
        assert _registered_profiles() == set(_EXPECTED_CHANNEL_TYPES)

    def test_every_used_role_declares_its_channel_types(self) -> None:
        """An empty type list accepts any type, so a role in use must not have one."""
        profiles = _registered_profiles()
        assert profiles, "no registered profile found - the walk is broken"
        for profile in sorted(profiles):
            cg = get_profile_config(profile_type=profile).channel_group
            if cg.primary_channel is not None:
                assert cg.primary_channel_types, f"{profile} declares no primary channel types"
            if cg.secondary_channels:
                assert cg.secondary_channel_types, f"{profile} declares no secondary channel types"
            if cg.state_channel_offset is not None:
                assert cg.state_channel_types, f"{profile} declares no state channel types"
