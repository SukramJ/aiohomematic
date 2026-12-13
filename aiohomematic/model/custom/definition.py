# SPDX-License-Identifier: MIT
# Copyright (c) 2021-2026
"""
Device profile definitions for custom data point implementations.

This module provides profile definitions and factory functions for creating
custom data points. Device-to-profile mappings are managed by DeviceProfileRegistry
in registry.py.

Public API of this module is defined by __all__.
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
import logging
from typing import Final, cast

from aiohomematic import i18n
from aiohomematic.const import DataPointCategory, DeviceProfile, Parameter
from aiohomematic.exceptions import AioHomematicException
from aiohomematic.interfaces import ChannelProtocol, DeviceProtocol
from aiohomematic.model.custom.profile import (
    DEFAULT_DATA_POINTS,
    PROFILE_CONFIGS,
    FieldValue,
    ProfileConfig,
    RebasedChannelGroupConfig,
    get_profile_config,
    rebase_channel_group,
    resolve_field_value,
)
from aiohomematic.model.custom.registry import DeviceConfig, DeviceProfileRegistry
from aiohomematic.model.support import generate_unique_id
from aiohomematic.support import extract_exc_args

_LOGGER: Final = logging.getLogger(__name__)


def _extract_parameters(*, field_values: Iterable[FieldValue]) -> list[Parameter]:
    """Extract Parameter values from an iterable of FieldValue entries."""
    return [resolve_field_value(field_value=fv)[0] for fv in field_values]


def create_custom_data_point(
    *,
    channel: ChannelProtocol,
    device_config: DeviceConfig,
) -> None:
    """
    Create a custom data point for a channel.

    This is the main entry point for creating custom data points. It handles
    channel group setup, determines the relevant channels, and creates the
    actual data point instance.

    Args:
        channel: The channel to create the data point for.
        device_config: The device configuration from DeviceProfileRegistry.

    """
    device_profile = device_config.profile_type
    profile_config = get_profile_config(profile_type=device_profile)
    channel_types = _get_channel_types(device=channel.device)

    # Set up channel groups on the device
    _add_channel_groups_to_device(
        device=channel.device,
        channel_types=channel_types,
        profile_config=profile_config,
        device_config=device_config,
    )

    # Get the group number for this channel
    group_no = channel.device.get_channel_group_no(channel_no=channel.no)

    # Determine which channels are relevant for this data point
    relevant = _get_relevant_channels(
        channel_types=channel_types,
        profile_config=profile_config,
        device_config=device_config,
    )

    if channel.no not in relevant:
        return

    # Create the rebased channel group, reduced to the channels the device confirms
    channel_group = _confirm_channel_group(
        channel_group=rebase_channel_group(profile_config=profile_config, group_no=group_no),
        channel_types=channel_types,
        profile_config=profile_config,
    )

    # Get rebased additional data points
    custom_data_point_def = _rebase_additional_data_points(
        profile_config=profile_config,
        group_no=group_no,
    )

    # Rebase the device config channels
    rebased_device_config = _rebase_device_config_channels(
        profile_config=profile_config,
        device_config=device_config,
    )

    # Create the data point instance
    _instantiate_custom_data_point(
        channel=channel,
        device_config=rebased_device_config,
        device_profile=device_profile,
        channel_group=channel_group,
        custom_data_point_def=custom_data_point_def,
        group_no=group_no,
    )


def _instantiate_custom_data_point(
    *,
    channel: ChannelProtocol,
    device_config: DeviceConfig,
    device_profile: DeviceProfile,
    channel_group: RebasedChannelGroupConfig,
    custom_data_point_def: Mapping[int | tuple[int, ...], tuple[Parameter, ...]],
    group_no: int | None,
) -> None:
    """Instantiate and add a custom data point to the channel."""

    unique_id = generate_unique_id(config_provider=channel.device.config_provider, address=channel.address)

    try:
        dp = device_config.data_point_class(
            channel=channel,
            unique_id=unique_id,
            device_profile=device_profile,
            channel_group=channel_group,
            custom_data_point_def=custom_data_point_def,
            group_no=group_no,
            device_config=device_config,
        )
        if dp.has_data_points:
            channel.add_data_point(data_point=dp)
    except Exception as exc:
        raise AioHomematicException(
            i18n.tr(
                key="exception.model.custom.definition.create_custom_data_point.failed",
                reason=extract_exc_args(exc=exc),
            )
        ) from exc


@dataclass(frozen=True, kw_only=True, slots=True)
class _ResolvedChannelGroup:
    """One channel group as the device confirms it, in absolute channel numbers."""

    primary_channel: int
    state_channel: int | None
    secondary_channels: tuple[int, ...]


@dataclass(frozen=True, kw_only=True, slots=True)
class UnconfirmedChannel:
    """A channel a profile names for a role that the device does not confirm."""

    profile_type: DeviceProfile
    role: str
    channel_no: int
    channel_type: str | None


_ROLE_PRIMARY: Final = "primary"
_ROLE_SECONDARY: Final = "secondary"
_ROLE_STATE: Final = "state"


def _get_channel_types(*, device: DeviceProtocol) -> Mapping[int, str]:
    """Return the channel type of every numbered channel of the device."""
    return {channel.no: channel.type_name for channel in device.channels.values() if channel.no is not None}


def _channel_fits(*, channel_types: Mapping[int, str], channel_no: int, accepted_types: tuple[str, ...]) -> bool:
    """Return if the device carries the channel with an accepted type. No accepted types accept any type."""
    if (channel_type := channel_types.get(channel_no)) is None:
        return False
    return not accepted_types or channel_type in accepted_types


def _resolve_channel_groups(
    *,
    channel_types: Mapping[int, str],
    profile_config: ProfileConfig,
    device_config: DeviceConfig,
) -> tuple[_ResolvedChannelGroup, ...]:
    """
    Return the channel groups of a profile that the device confirms.

    The channel numbers of a profile are candidates. A candidate is bound if the
    device carries the channel and the role accepts its channel type. A group without
    a confirmed primary channel does not exist. This is the only place that decides
    the membership of a channel group.
    """
    cg = profile_config.channel_group
    if (primary_channel := cg.primary_channel) is None:
        return ()

    groups: list[_ResolvedChannelGroup] = []
    for conf_channel in device_config.channels:
        if conf_channel is None:
            continue
        primary = conf_channel + primary_channel
        if not _channel_fits(channel_types=channel_types, channel_no=primary, accepted_types=cg.primary_channel_types):
            continue
        state: int | None = None
        if cg.state_channel_offset is not None and _channel_fits(
            channel_types=channel_types,
            channel_no=conf_channel + cg.state_channel_offset,
            accepted_types=cg.state_channel_types,
        ):
            state = conf_channel + cg.state_channel_offset
        groups.append(
            _ResolvedChannelGroup(
                primary_channel=primary,
                state_channel=state,
                secondary_channels=tuple(
                    conf_channel + sec_channel
                    for sec_channel in cg.secondary_channels
                    if _channel_fits(
                        channel_types=channel_types,
                        channel_no=conf_channel + sec_channel,
                        accepted_types=cg.secondary_channel_types,
                    )
                ),
            )
        )
    return tuple(groups)


def get_unconfirmed_channels(
    *,
    channel_types: Mapping[int, str],
    profile_config: ProfileConfig,
    device_config: DeviceConfig,
) -> tuple[UnconfirmedChannel, ...]:
    """
    Return the channels a profile names that the device does not confirm.

    The state and secondary channels of a group without a confirmed primary channel
    are not listed, the missing primary channel stands for the whole group.
    """
    cg = profile_config.channel_group
    if (primary_channel := cg.primary_channel) is None:
        return ()

    def _unconfirmed(*, role: str, channel_no: int) -> UnconfirmedChannel:
        return UnconfirmedChannel(
            profile_type=profile_config.profile_type,
            role=role,
            channel_no=channel_no,
            channel_type=channel_types.get(channel_no),
        )

    unconfirmed: list[UnconfirmedChannel] = []
    for conf_channel in device_config.channels:
        if conf_channel is None:
            continue
        primary = conf_channel + primary_channel
        if not _channel_fits(channel_types=channel_types, channel_no=primary, accepted_types=cg.primary_channel_types):
            unconfirmed.append(_unconfirmed(role=_ROLE_PRIMARY, channel_no=primary))
            continue
        if cg.state_channel_offset is not None and not _channel_fits(
            channel_types=channel_types,
            channel_no=conf_channel + cg.state_channel_offset,
            accepted_types=cg.state_channel_types,
        ):
            unconfirmed.append(_unconfirmed(role=_ROLE_STATE, channel_no=conf_channel + cg.state_channel_offset))
        unconfirmed.extend(
            _unconfirmed(role=_ROLE_SECONDARY, channel_no=conf_channel + sec_channel)
            for sec_channel in cg.secondary_channels
            if not _channel_fits(
                channel_types=channel_types,
                channel_no=conf_channel + sec_channel,
                accepted_types=cg.secondary_channel_types,
            )
        )
    return tuple(unconfirmed)


def log_unconfirmed_channels(*, device: DeviceProtocol) -> None:
    """Log the channels the profiles of a device name that the device does not confirm."""
    if not _LOGGER.isEnabledFor(logging.DEBUG):
        return
    channel_types = _get_channel_types(device=device)
    for device_config in DeviceProfileRegistry.get_configs(model=device.model):
        for unconfirmed in get_unconfirmed_channels(
            channel_types=channel_types,
            profile_config=get_profile_config(profile_type=device_config.profile_type),
            device_config=device_config,
        ):
            _LOGGER.debug(
                "CREATE_CUSTOM_DATA_POINTS: %s %s: profile %s does not bind channel %i as %s channel (channel type %s)",
                device.model,
                device.address,
                unconfirmed.profile_type,
                unconfirmed.channel_no,
                unconfirmed.role,
                unconfirmed.channel_type,
            )


def _add_channel_groups_to_device(
    *,
    device: DeviceProtocol,
    channel_types: Mapping[int, str],
    profile_config: ProfileConfig,
    device_config: DeviceConfig,
) -> None:
    """Add the channel groups the device confirms to the device."""
    for group in _resolve_channel_groups(
        channel_types=channel_types,
        profile_config=profile_config,
        device_config=device_config,
    ):
        group_no = group.primary_channel
        device.add_channel_to_group(channel_no=group_no, group_no=group_no)

        if group.state_channel is not None:
            device.add_channel_to_group(channel_no=group.state_channel, group_no=group_no)

        for sec_channel in group.secondary_channels:
            device.add_channel_to_group(channel_no=sec_channel, group_no=group_no)


def _get_relevant_channels(
    *,
    channel_types: Mapping[int, str],
    profile_config: ProfileConfig,
    device_config: DeviceConfig,
) -> set[int | None]:
    """
    Return the set of channels that are relevant for this data point.

    These are the primary and secondary channels of every channel group the device
    confirms. A profile without a primary channel, or a registration without a
    channel number, has no channel group; it stays relevant for the channel ``None``.
    """
    cg = profile_config.channel_group
    relevant: set[int | None] = set()

    if cg.primary_channel is None or None in device_config.channels:
        relevant.add(None)

    if cg.primary_channel is None:
        relevant.update(
            conf_channel + sec_channel
            for conf_channel in device_config.channels
            if conf_channel is not None
            for sec_channel in cg.secondary_channels
            if _channel_fits(
                channel_types=channel_types,
                channel_no=conf_channel + sec_channel,
                accepted_types=cg.secondary_channel_types,
            )
        )
        return relevant

    for group in _resolve_channel_groups(
        channel_types=channel_types,
        profile_config=profile_config,
        device_config=device_config,
    ):
        relevant.add(group.primary_channel)
        relevant.update(group.secondary_channels)

    return relevant


def _confirm_channel_group(
    *,
    channel_group: RebasedChannelGroupConfig,
    channel_types: Mapping[int, str],
    profile_config: ProfileConfig,
) -> RebasedChannelGroupConfig:
    """Return the rebased channel group reduced to the state and secondary channels the device confirms."""
    cg = profile_config.channel_group
    state_channel = channel_group.state_channel
    if state_channel is not None and not _channel_fits(
        channel_types=channel_types,
        channel_no=state_channel,
        accepted_types=cg.state_channel_types,
    ):
        state_channel = None
    return RebasedChannelGroupConfig(
        primary_channel=channel_group.primary_channel,
        secondary_channels=tuple(
            sec_channel
            for sec_channel in channel_group.secondary_channels
            if _channel_fits(
                channel_types=channel_types,
                channel_no=sec_channel,
                accepted_types=cg.secondary_channel_types,
            )
        ),
        state_channel=state_channel,
        allow_undefined_generic_data_points=channel_group.allow_undefined_generic_data_points,
        fields=channel_group.fields,
        channel_fields=channel_group.channel_fields,
        fixed_channel_fields=channel_group.fixed_channel_fields,
    )


def _rebase_device_config_channels(
    *,
    profile_config: ProfileConfig,
    device_config: DeviceConfig,
) -> DeviceConfig:
    """Rebase device config channels with the primary channel offset."""
    if (primary_channel := profile_config.channel_group.primary_channel) is None:
        return device_config

    rebased_channels = tuple(ch + primary_channel for ch in device_config.channels if ch is not None)

    return DeviceConfig(
        data_point_class=device_config.data_point_class,
        profile_type=device_config.profile_type,
        channels=rebased_channels or device_config.channels,
        extended=device_config.extended,
        schedule_channel_no=device_config.schedule_channel_no,
    )


def _rebase_additional_data_points(
    *,
    profile_config: ProfileConfig,
    group_no: int | None,
) -> Mapping[int | tuple[int, ...], tuple[Parameter, ...]]:
    """Rebase additional data points with the group offset."""
    additional_dps = profile_config.additional_data_points
    if not group_no:
        # Cast is safe: Mapping[int, T] is a subtype of Mapping[int | tuple[int, ...], T]
        return cast(Mapping[int | tuple[int, ...], tuple[Parameter, ...]], additional_dps)

    new_dps: dict[int | tuple[int, ...], tuple[Parameter, ...]] = {}
    for channel_no, params in additional_dps.items():
        new_dps[channel_no + group_no] = params

    return new_dps


# =============================================================================
# Public API functions
# =============================================================================


def create_custom_data_points(*, channel: ChannelProtocol) -> None:
    """
    Create custom data points for a channel.

    Queries the DeviceProfileRegistry for configurations matching the device model
    and creates custom data points for each configuration.

    Args:
        channel: The channel to create data points for.

    """
    device_configs = DeviceProfileRegistry.get_configs(model=channel.device.model)
    for device_config in device_configs:
        create_custom_data_point(channel=channel, device_config=device_config)


def data_point_definition_exists(*, model: str) -> bool:
    """Check if a device definition exists for the model."""
    return len(DeviceProfileRegistry.get_configs(model=model)) > 0


def get_default_data_points() -> Mapping[int | tuple[int, ...], tuple[Parameter, ...]]:
    """Return the default data points configuration."""
    return DEFAULT_DATA_POINTS


def get_include_default_data_points(*, device_profile: DeviceProfile) -> bool:
    """Return if default data points should be included for this profile."""
    return get_profile_config(profile_type=device_profile).include_default_data_points


def get_required_parameters() -> tuple[Parameter, ...]:
    """Return all required parameters for custom data points."""
    required_parameters: list[Parameter] = []

    # Add default data points
    for params in DEFAULT_DATA_POINTS.values():
        required_parameters.extend(params)

    # Add parameters from profile configurations
    for profile_config in PROFILE_CONFIGS.values():
        group = profile_config.channel_group
        required_parameters.extend(_extract_parameters(field_values=group.fields.values()))
        for field_map in group.channel_fields.values():
            required_parameters.extend(_extract_parameters(field_values=field_map.values()))
        for field_map in group.fixed_channel_fields.values():
            required_parameters.extend(_extract_parameters(field_values=field_map.values()))
        for params in profile_config.additional_data_points.values():
            required_parameters.extend(params)

    # Add required parameters from DeviceProfileRegistry extended configs
    for extended_config in DeviceProfileRegistry.get_all_extended_configs():
        required_parameters.extend(extended_config.required_parameters)

    return tuple(sorted(set(required_parameters)))


def is_multi_channel_device(*, device: DeviceProtocol, category: DataPointCategory) -> bool:
    """
    Return true if device has multiple channels for the given category.

    Only registered channels that exist on the device are counted, so a model
    registered for more channels than a variant provides keeps single-channel naming.
    """
    device_configs = DeviceProfileRegistry.get_configs(model=device.model, category=category)
    existing_channel_nos = {channel.no for channel in device.channels.values()}
    channels: list[int | None] = []
    for config in device_configs:
        channels.extend(
            channel_no for channel_no in config.channels if channel_no is None or channel_no in existing_channel_nos
        )
    return len(channels) > 1
