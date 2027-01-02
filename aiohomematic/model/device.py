# SPDX-License-Identifier: MIT
# Copyright (c) 2021-2026
"""
Device and channel model for AioHomematic.

This module implements the runtime representation of a Homematic device and its
channels, including creation and lookup of data points/events, firmware and
availability handling, link management, value caching, and exporting of device
definitions for diagnostics.

Key classes
-----------
- Device: Encapsulates metadata, channels, and operations for a single device.
- Channel: Represents a functional channel with its data points and events.

Other components
----------------
- _DeviceAvailability: Availability state management (UN_REACH, forced availability).
- _DeviceFirmware: Firmware version tracking and update operations.
- _ValueCache: Lazy loading and caching of parameter values to minimize RPCs.
  Accessed externally via ``device.value_cache``.
- _DefinitionExporter: Internal utility to export device and paramset descriptions.

Architecture notes
------------------
Device acts as a **Facade** aggregating 15+ protocol interfaces injected via
constructor. This design enables:
- Centralized access to all protocol interfaces for DataPoints
- Single instantiation point in DeviceCoordinator.create_devices()
- Full Protocol-based dependency injection (no direct CentralUnit reference)

Device responsibilities are organized into 7 areas:
1. **Metadata & Identity**: Address, model, name, manufacturer, firmware version
2. **Channel Hierarchy**: Channel management, grouping, data point access
3. **Value Caching**: Lazy loading and caching of parameter values
4. **Availability & State**: Device availability, config pending status
5. **Firmware Management**: Firmware updates, available updates, update state
6. **Links & Export**: Central link management, device definition export
7. **Week Profile**: Schedule/time program support

The Device/Channel classes are the anchor used by generic, custom, calculated,
and hub model code to attach data points and events.
"""

import asyncio
from collections.abc import Mapping
from datetime import datetime
from functools import partial
import logging
from pathlib import Path
from typing import Any, BinaryIO, Final, cast
import zipfile

from aiohomematic import ccu_translations, compat, i18n
from aiohomematic.async_support import loop_check
from aiohomematic.central.events import DeviceLifecycleEvent, DeviceLifecycleEventType
from aiohomematic.central.events.internal import (
    DeviceStateChangedEvent,
    FirmwareStateChangedEvent,
    LinkPeerChangedEvent,
)
from aiohomematic.const import (
    ADDRESS_SEPARATOR,
    CLICK_EVENTS,
    DEVICE_DESCRIPTIONS_ZIP_DIR,
    IDENTIFIER_SEPARATOR,
    INIT_DATETIME,
    INTERFACES_SKIPPING_INIT_GETVALUE_FALLBACK,
    NO_CACHE_ENTRY,
    PARAMSET_DESCRIPTIONS_ZIP_DIR,
    RELEVANT_INIT_PARAMETERS,
    REPORT_VALUE_USAGE_DATA,
    REPORT_VALUE_USAGE_VALUE_ID,
    VIRTUAL_REMOTE_MODELS,
    WEEK_PROFILE_PATTERN,
    CalculatedParameter,
    CallSource,
    DataPointCategory,
    DataPointKey,
    DataPointUsage,
    DeviceDescription,
    DeviceFirmwareState,
    DeviceTriggerEventType,
    ForcedDeviceAvailability,
    Interface,
    Manufacturer,
    Parameter,
    ParameterData,
    ParamsetKey,
    ProductGroup,
    RxMode,
    ServiceScope,
    check_ignore_model_on_initial_load,
    get_link_source_categories,
    get_link_target_categories,
)
from aiohomematic.decorators import inspector
from aiohomematic.exceptions import (
    AioHomematicException,
    BaseHomematicException,
    ClientException,
    DescriptionNotFoundException,
)
from aiohomematic.interfaces import (
    BaseParameterDataPointProtocol,
    CalculatedDataPointProtocol,
    CallbackDataPointProtocol,
    CentralInfoProtocol,
    ChannelLookupProtocol,
    ChannelProtocol,
    ClientProtocol,
    CombinedDataPointProtocol,
    ConfigProviderProtocol,
    CustomDataPointProtocol,
    DataCacheProviderProtocol,
    DataPointProviderProtocol,
    DeviceDescriptionProviderProtocol,
    DeviceDetailsProviderProtocol,
    DeviceProtocol,
    EventBusProviderProtocol,
    EventPublisherProtocol,
    EventSubscriptionManagerProtocol,
    GenericDataPointProtocol,
    GenericDataPointProtocolAny,
    GenericEventProtocol,
    GenericEventProtocolAny,
    ParameterVisibilityProviderProtocol,
    ParamsetDescriptionProviderProtocol,
    ScheduleChannelSwitchProtocol,
    TaskSchedulerProtocol,
    WeekProfileDataPointProtocol,
)
from aiohomematic.interfaces.central import FirmwareDataRefresherProtocol
from aiohomematic.model import event as hmev, week_profile as wp, week_profile_data_point as wps
from aiohomematic.model.availability import AvailabilityInfo
from aiohomematic.model.custom import data_point as hmce, definition as hmed
from aiohomematic.model.custom.profile import RebasedChannelGroupConfig
from aiohomematic.model.device_context import DeviceContext
from aiohomematic.model.generic import DpBinarySensor
from aiohomematic.model.support import (
    ChannelNameData,
    generate_channel_unique_id,
    get_channel_name_data,
    get_device_name,
)
from aiohomematic.model.update import DpUpdate
from aiohomematic.property_decorators import DelegatedProperty, hm_property
from aiohomematic.support import CacheEntry, extract_exc_args, get_rx_modes
from aiohomematic.support.address import AddressRandomizer, get_channel_address, get_channel_no
from aiohomematic.support.file_ops import create_safe_file_name, write_file_atomic
from aiohomematic.support.mixins import LogContextMixin
from aiohomematic.type_aliases import (
    DeviceUpdatedHandler,
    FirmwareUpdateHandler,
    LinkPeerChangedHandler,
    UnsubscribeCallback,
)

__all__ = ["Channel", "Device"]

_LOGGER: Final = logging.getLogger(__name__)


def _is_word_char(*, char: str) -> bool:
    """Return if the character is a word character (alphanumeric or underscore)."""
    return char.isalnum() or char == "_"


def _contains_word(*, text: str, word: str) -> bool:
    """Check if word appears as a standalone token in text (bounded by non-word characters)."""
    start = 0
    while (idx := text.find(word, start)) >= 0:
        before_ok = idx == 0 or not _is_word_char(char=text[idx - 1])
        end = idx + len(word)
        after_ok = end >= len(text) or not _is_word_char(char=text[end])
        if before_ok and after_ok:
            return True
        start = idx + 1
    return False


class Device(DeviceProtocol, LogContextMixin):
    """
    Represent a Homematic device with channels and data points.

    Device is the central runtime model for a physical Homematic device. It acts
    as a **Facade** that aggregates 15+ protocol interfaces (injected via constructor)
    and provides unified access for all DataPoint classes.

    Responsibilities
    ----------------
    1. **Metadata & Identity**: Device address, model, name, manufacturer, interface.
    2. **Channel Hierarchy**: Channel creation, grouping, data point lookup.
    3. **Value Caching**: Lazy loading via ``_ValueCache`` (accessed via ``value_cache``).
    4. **Availability & State**: Delegates to ``_DeviceAvailability`` helper.
    5. **Firmware Management**: Delegates to ``_DeviceFirmware`` helper.
    6. **Links & Export**: Central link management for press events, definition export.
    7. **Week Profile**: Schedule support for climate devices.

    Instantiation
    -------------
    Devices are created exclusively by ``DeviceCoordinator.create_devices()``. All
    dependencies are injected as protocol interfaces, enabling full dependency
    injection without direct CentralUnit references.

    Protocol compliance
    -------------------
    Implements ``DeviceProtocol``, a flat composite built from:

    - ``DeviceIdentityProtocol``: Basic identification (address, name, model, manufacturer)
    - ``DeviceChannelAccessProtocol``: Channel and DataPoint access methods

    ``DeviceIdentityProtocol`` and ``DeviceChannelAccessProtocol`` remain separate protocols
    because ``DeviceRemovalInfoProtocol`` depends on them independently of ``DeviceProtocol``.
    All other members (availability, firmware, central link management, channel group
    management, device configuration and metadata, week profile support, protocol interface
    providers, lifecycle) are declared directly on ``DeviceProtocol`` since no consumer needs
    them independent of the composite.
    """

    __slots__ = (
        "_address",
        "_availability",
        "_cached_allow_undefined_generic_data_points",
        "_cached_has_sub_devices",
        "_cached_relevant_for_central_link_management",
        "_central_info",
        "_channel_lookup",
        "_channel_to_group",
        "_channels",
        "_client",
        "_client_provider",
        "_climate_week_profile",
        "_climate_week_profile_data_point",
        "_config_provider",
        "_context",
        "_data_cache_provider",
        "_data_point_provider",
        "_default_week_profile",
        "_default_week_profile_data_point",
        "_device_data_refresher",
        "_device_description",
        "_device_description_provider",
        "_device_details_provider",
        "_event_bus_provider",
        "_event_publisher",
        "_event_subscription_manager",
        "_file_operations",
        "_firmware",
        "_group_channels",
        "_has_custom_data_point_definition",
        "_icon",
        "_ignore_for_custom_data_point",
        "_ignore_on_initial_load",
        "_interface",
        "_interface_id",
        "_is_updatable",
        "_ise_id",
        "_manufacturer",
        "_model",
        "_model_description",
        "_modified_at",
        "_name",
        "_parameter_visibility_provider",
        "_paramset_description_provider",
        "_product_group",
        "_rooms",
        "_rx_modes",
        "_schedule_channel_switches",
        "_sub_model",
        "_task_scheduler",
        "_update_data_point",
        "_value_cache",
    )

    def __init__(self, *, context: DeviceContext) -> None:
        """
        Initialize the device object.

        Args:
            context: DeviceContext containing all required dependencies.

        """
        # Store context for potential future access
        self._context: Final = context

        # Extract identity
        self._interface_id: Final = context.interface_id
        self._address: Final = context.device_address

        # Extract all protocol interfaces from context
        self._central_info: Final = context.central_info
        self._config_provider: Final = context.config_provider
        self._file_operations: Final = context.file_operations
        self._device_data_refresher: Final = context.device_data_refresher
        self._device_description_provider: Final = context.device_description_provider
        self._device_details_provider: Final = context.device_details_provider
        self._paramset_description_provider: Final = context.paramset_description_provider
        self._parameter_visibility_provider: Final = context.parameter_visibility_provider
        self._event_bus_provider: Final = context.event_bus_provider
        self._event_publisher: Final = context.event_publisher
        self._event_subscription_manager: Final = context.event_subscription_manager
        self._task_scheduler: Final = context.task_scheduler
        self._client_provider: Final = context.client_provider
        self._data_cache_provider: Final = context.data_cache_provider
        self._data_point_provider: Final = context.data_point_provider
        self._channel_lookup: Final = context.channel_lookup
        self._channel_to_group: Final[dict[int | None, int]] = {}
        self._group_channels: Final[dict[int, set[int | None]]] = {}
        self._ise_id: Final = self._device_details_provider.get_address_id(address=self._address)
        self._interface: Final = self._device_details_provider.get_interface(address=self._address)
        self._client: Final = self._client_provider.get_client(interface_id=self._interface_id)
        self._device_description = self._device_description_provider.get_device_description(
            interface_id=self._interface_id, address=self._address
        )
        _LOGGER.debug(
            "__INIT__: Initializing device: %s, %s",
            self._interface_id,
            self._address,
        )

        self._modified_at: datetime = INIT_DATETIME
        self._model: Final[str] = self._device_description["TYPE"]
        self._ignore_on_initial_load: Final[bool] = check_ignore_model_on_initial_load(model=self._model)
        self._is_updatable: Final = self._device_description.get("UPDATABLE") or False
        self._rx_modes: Final = get_rx_modes(mode=self._device_description.get("RX_MODE", 0))
        self._sub_model: Final[str | None] = self._device_description.get("SUBTYPE")
        self._ignore_for_custom_data_point: Final[bool] = self._parameter_visibility_provider.model_is_ignored(
            model=self._model
        )
        self._manufacturer = self._identify_manufacturer()
        self._product_group: Final[ProductGroup] = self._client.get_product_group(model=self._model)
        # marker if device will be created as custom data_point
        self._has_custom_data_point_definition: Final = (
            hmed.data_point_definition_exists(model=self._model) and not self._ignore_for_custom_data_point
        )
        self._name: Final = get_device_name(
            device_details_provider=self._device_details_provider,
            device_address=self._address,
            model=self._model,
        )
        self._model_description: Final = (
            ccu_translations.get_device_model_description(
                model=self._model,
                sub_model=self._sub_model,
                locale=self._config_provider.config.locale,
            )
            or self._name
        )
        self._icon: Final[str | None] = ccu_translations.get_device_icon(model=self._model)
        channel_addresses = tuple(
            [self._address] + [address for address in self._device_description.get("CHILDREN", []) if address != ""]
        )
        self._channels: Final[dict[str, ChannelProtocol]] = {}
        for address in channel_addresses:
            try:
                self._channels[address] = Channel(device=self, channel_address=address)
            except DescriptionNotFoundException:
                _LOGGER.warning(i18n.tr(key="log.model.device.channel_description_not_found", address=address))
        self._value_cache: Final[_ValueCache] = _ValueCache(device=self)
        self._availability: Final[_DeviceAvailability] = _DeviceAvailability(device=self)
        self._firmware: Final[_DeviceFirmware] = _DeviceFirmware(
            device=self, device_description=self._device_description
        )
        self._rooms: Final = self._device_details_provider.get_device_rooms(device_address=self._address)
        self._update_data_point: Final = DpUpdate(device=self) if self.is_updatable else None
        self._climate_week_profile: wp.ClimateWeekProfile | None = None
        self._climate_week_profile_data_point: wps.ClimateWeekProfileDataPoint | None = None
        self._default_week_profile: wp.DefaultWeekProfile | None = None
        self._default_week_profile_data_point: wps.WeekProfileDataPoint | None = None
        self._schedule_channel_switches: tuple[wps.ScheduleChannelSwitch, ...] = ()
        _LOGGER.debug(
            "__INIT__: Initialized device: %s, %s, %s, %s",
            self._interface_id,
            self._address,
            self._model,
            self._name,
        )

    def __str__(self) -> str:
        """Provide some useful information."""
        return (
            f"address: {self._address}, "
            f"model: {self._model}, "
            f"name: {self._name}, "
            f"generic dps: {len(self.generic_data_points)}, "
            f"calculated dps: {len(self.calculated_data_points)}, "
            f"custom dps: {len(self.custom_data_points)}, "
            f"events: {len(self.generic_events)}"
        )

    address: Final = DelegatedProperty[str](path="_address", log_context=True)
    central_info: Final = DelegatedProperty[CentralInfoProtocol](path="_central_info")
    channel_lookup: Final = DelegatedProperty[ChannelLookupProtocol](path="_channel_lookup")
    channels: Final = DelegatedProperty[Mapping[str, ChannelProtocol]](path="_channels")
    client: Final = DelegatedProperty[ClientProtocol](path="_client")
    climate_week_profile: Final = DelegatedProperty[wp.ClimateWeekProfile | None](path="_climate_week_profile")
    climate_week_profile_data_point: Final = DelegatedProperty[wps.ClimateWeekProfileDataPoint | None](
        path="_climate_week_profile_data_point"
    )
    config_provider: Final = DelegatedProperty[ConfigProviderProtocol](path="_config_provider")
    context: Final = DelegatedProperty[DeviceContext](path="_context")
    data_cache_provider: Final = DelegatedProperty[DataCacheProviderProtocol](path="_data_cache_provider")
    data_point_provider: Final = DelegatedProperty[DataPointProviderProtocol](path="_data_point_provider")
    device_data_refresher: Final = DelegatedProperty[FirmwareDataRefresherProtocol](path="_device_data_refresher")
    device_description_provider: Final = DelegatedProperty[DeviceDescriptionProviderProtocol](
        path="_device_description_provider"
    )
    device_details_provider: Final = DelegatedProperty[DeviceDetailsProviderProtocol](path="_device_details_provider")
    event_bus_provider: Final = DelegatedProperty[EventBusProviderProtocol](path="_event_bus_provider")
    event_publisher: Final = DelegatedProperty[EventPublisherProtocol](path="_event_publisher")
    event_subscription_manager: Final = DelegatedProperty[EventSubscriptionManagerProtocol](
        path="_event_subscription_manager"
    )
    has_custom_data_point_definition: Final = DelegatedProperty[bool](path="_has_custom_data_point_definition")
    icon: Final = DelegatedProperty[str | None](path="_icon")
    ignore_for_custom_data_point: Final = DelegatedProperty[bool](path="_ignore_for_custom_data_point")
    ignore_on_initial_load: Final = DelegatedProperty[bool](path="_ignore_on_initial_load")
    interface: Final = DelegatedProperty[Interface](path="_interface")
    interface_id: Final = DelegatedProperty[str](path="_interface_id", log_context=True)
    is_updatable: Final = DelegatedProperty[bool](path="_is_updatable")
    ise_id: Final = DelegatedProperty[int](path="_ise_id")
    manufacturer: Final = DelegatedProperty[str](path="_manufacturer")
    model: Final = DelegatedProperty[str](path="_model", log_context=True)
    model_description: Final = DelegatedProperty[str](path="_model_description")
    name: Final = DelegatedProperty[str](path="_name")
    parameter_visibility_provider: Final = DelegatedProperty[ParameterVisibilityProviderProtocol](
        path="_parameter_visibility_provider"
    )
    paramset_description_provider: Final = DelegatedProperty[ParamsetDescriptionProviderProtocol](
        path="_paramset_description_provider"
    )
    product_group: Final = DelegatedProperty[ProductGroup](path="_product_group")
    rooms: Final = DelegatedProperty[set[str]](path="_rooms")
    rx_modes: Final = DelegatedProperty[tuple[RxMode, ...]](path="_rx_modes")
    sub_model: Final = DelegatedProperty[str | None](path="_sub_model")
    task_scheduler: Final = DelegatedProperty[TaskSchedulerProtocol](path="_task_scheduler")
    update_data_point: Final = DelegatedProperty[DpUpdate | None](path="_update_data_point")
    value_cache: Final = DelegatedProperty["_ValueCache"](path="_value_cache")

    @property
    def availability(self) -> AvailabilityInfo:
        """Return bundled availability information for the device."""
        return self._availability.get_availability_info()

    @property
    def available(self) -> bool:
        """Return the availability of the device."""
        return self._availability.is_reachable()

    @property
    def available_firmware(self) -> str | None:
        """Return the available firmware of the device."""
        return self._firmware.available_firmware

    @property
    def calculated_data_points(self) -> tuple[CalculatedDataPointProtocol, ...]:
        """Return the calculated data points."""
        data_points: list[CalculatedDataPointProtocol] = []
        for channel in self._channels.values():
            data_points.extend(channel.calculated_data_points)
        return tuple(data_points)

    @property
    def channel_groups(self) -> Mapping[int, RebasedChannelGroupConfig]:
        """Return the channel group configurations keyed by group number."""
        result: dict[int, RebasedChannelGroupConfig] = {}
        for channel in self._channels.values():
            if (
                (cdp := channel.custom_data_point) is not None
                and cdp.group_no is not None
                and cdp.group_no not in result
            ):
                result[cdp.group_no] = cdp.channel_group
        return result

    @property
    def combined_data_points(self) -> tuple[CombinedDataPointProtocol, ...]:
        """Return the combined data points."""
        data_points: list[CombinedDataPointProtocol] = []
        for channel in self._channels.values():
            data_points.extend(channel.combined_data_points)
        return tuple(data_points)

    @property
    def config_pending(self) -> bool:
        """Return if a config change of the device is pending."""
        return self._availability.is_config_pending()

    @property
    def custom_data_points(self) -> tuple[hmce.CustomDataPoint, ...]:
        """Return the custom data points."""
        return tuple(
            cast(hmce.CustomDataPoint, channel.custom_data_point)
            for channel in self._channels.values()
            if channel.custom_data_point is not None
        )

    @property
    def data_point_paths(self) -> tuple[str, ...]:
        """Return the data point paths."""
        data_point_paths: list[str] = []
        for channel in self._channels.values():
            data_point_paths.extend(channel.data_point_paths)
        return tuple(data_point_paths)

    @property
    def default_schedule_channel(self) -> ChannelProtocol | None:
        """Return the schedule channel address."""
        for channel in self._channels.values():
            if channel.is_schedule_channel:
                return channel
        return None

    @property
    def firmware(self) -> str:
        """Return the firmware of the device."""
        return self._firmware.firmware

    @property
    def firmware_updatable(self) -> bool:
        """Return the firmware update state of the device."""
        return self._firmware.firmware_updatable

    @property
    def firmware_update_state(self) -> DeviceFirmwareState:
        """Return the firmware update state of the device."""
        return self._firmware.firmware_update_state

    @property
    def generic_data_points(self) -> tuple[GenericDataPointProtocolAny, ...]:
        """Return the generic data points."""
        data_points: list[GenericDataPointProtocolAny] = []
        for channel in self._channels.values():
            data_points.extend(channel.generic_data_points)
        return tuple(data_points)

    @property
    def generic_events(self) -> tuple[GenericEventProtocolAny, ...]:
        """Return the generic events."""
        events: list[GenericEventProtocolAny] = []
        for channel in self._channels.values():
            events.extend(channel.generic_events)
        return tuple(events)

    @property
    def has_week_profile(self) -> bool:
        """Return if the device supports week profiles."""
        return any(week_profile.has_schedule for week_profile in self.week_profiles)

    @property
    def identifier(self) -> str:
        """Return the identifier of the device."""
        return f"{self._address}{IDENTIFIER_SEPARATOR}{self._interface_id}"

    @property
    def link_peer_channels(self) -> Mapping[ChannelProtocol, tuple[ChannelProtocol, ...]]:
        """Return the link peer channels."""
        return {
            channel: channel.link_peer_channels for channel in self._channels.values() if channel.link_peer_channels
        }

    @property
    def room(self) -> str | None:
        """Return the room of the device, if only one assigned in the backend."""
        if self._rooms and len(self._rooms) == 1:
            return list(self._rooms)[0]
        if (maintenance_channel := self.get_channel(channel_address=f"{self._address}:0")) is not None:
            return maintenance_channel.room
        return None

    @property
    def week_profile(self) -> wp.ClimateWeekProfile | wp.DefaultWeekProfile | None:
        """Return the schedule of the WEEK_PROFILE channel, else the climate schedule."""
        return self._default_week_profile if self._default_week_profile is not None else self._climate_week_profile

    @property
    def week_profile_data_point(self) -> wps.WeekProfileDataPoint | None:
        """Return the data point of week_profile."""
        if self._default_week_profile_data_point is not None:
            return self._default_week_profile_data_point
        return self._climate_week_profile_data_point

    @property
    def week_profile_data_points(self) -> tuple[wps.WeekProfileDataPoint, ...]:
        """Return the data points of all schedules of the device."""
        return tuple(
            data_point
            for data_point in (self._default_week_profile_data_point, self._climate_week_profile_data_point)
            if data_point is not None
        )

    @property
    def week_profiles(self) -> tuple[wp.ClimateWeekProfile | wp.DefaultWeekProfile, ...]:
        """Return all schedules of the device."""
        return tuple(
            week_profile
            for week_profile in (self._default_week_profile, self._climate_week_profile)
            if week_profile is not None
        )

    @hm_property(cached=True)
    def allow_undefined_generic_data_points(self) -> bool:
        """Return if undefined generic data points of this device are allowed."""
        return bool(
            all(
                channel.custom_data_point.allow_undefined_generic_data_points
                for channel in self._channels.values()
                if channel.custom_data_point is not None
            )
        )

    @hm_property(cached=True)
    def has_sub_devices(self) -> bool:
        """Return if device has multiple sub device channels."""
        # If there is only one channel group, no sub devices are needed
        if len(self._group_channels) <= 1:
            return False
        count = 0
        # If there are multiple channel groups with more than one channel, there are sub devices
        for gcs in self._group_channels.values():
            if len(gcs) > 1:
                count += 1
            if count > 1:
                return True

        return False

    @hm_property(cached=True)
    def relevant_for_central_link_management(self) -> bool:
        """Return if channel is relevant for central link management."""
        return (
            self._interface in (Interface.BIDCOS_RF, Interface.BIDCOS_WIRED, Interface.HMIP_RF)
            and self._model not in VIRTUAL_REMOTE_MODELS
        )

    def add_channel_to_group(self, *, group_no: int, channel_no: int | None) -> None:
        """Add channel to group."""
        if group_no not in self._group_channels:
            self._group_channels[group_no] = set()
        self._group_channels[group_no].add(channel_no)

        if group_no not in self._channel_to_group:
            self._channel_to_group[group_no] = group_no
        if channel_no not in self._channel_to_group:
            self._channel_to_group[channel_no] = group_no

    @inspector
    async def create_central_links(self) -> None:
        """Create a central links to support press events on all channels with click events."""
        if self.relevant_for_central_link_management:
            for channel in self._channels.values():
                await channel.create_central_link()

    @inspector
    async def export_device_definition(self) -> None:
        """Export the device definition for current device."""
        try:
            device_exporter = _DefinitionExporter(device=self)
            await device_exporter.export_data()
        except Exception as exc:
            raise AioHomematicException(
                i18n.tr(
                    key="exception.model.device.export_device_definition.failed",
                    reason=extract_exc_args(exc=exc),
                )
            ) from exc

    async def finalize_init(self) -> None:
        """Finalize the device init action after model setup."""
        await self.load_value_cache()
        for channel in self._channels.values():
            await channel.finalize_init()

    def get_calculated_data_point(self, *, channel_address: str, parameter: str) -> CalculatedDataPointProtocol | None:
        """Return a calculated data_point from device."""
        if channel := self.get_channel(channel_address=channel_address):
            return channel.get_calculated_data_point(parameter=parameter)
        return None

    def get_channel(self, *, channel_address: str) -> ChannelProtocol | None:
        """Get channel of device."""
        return self._channels.get(channel_address)

    def get_channel_group_no(self, *, channel_no: int | None) -> int | None:
        """Return the group no of the channel."""
        return self._channel_to_group.get(channel_no)

    def get_custom_data_point(self, *, channel_no: int) -> hmce.CustomDataPoint | None:
        """Return a custom data_point from device."""
        if channel := self.get_channel(
            channel_address=get_channel_address(device_address=self._address, channel_no=channel_no)
        ):
            return cast(hmce.CustomDataPoint | None, channel.custom_data_point)
        return None

    def get_data_points(
        self,
        *,
        category: DataPointCategory | None = None,
        exclude_no_create: bool = True,
        registered: bool | None = None,
    ) -> tuple[CallbackDataPointProtocol, ...]:
        """Get all data points of the device."""
        device_level_dps: list[CallbackDataPointProtocol | None] = [
            self._update_data_point,
            *self.week_profile_data_points,
            *self._schedule_channel_switches,
        ]
        all_data_points: list[CallbackDataPointProtocol] = [
            device_dp
            for device_dp in device_level_dps
            if device_dp
            and (category is None or device_dp.category == category)
            and ((exclude_no_create and device_dp.usage != DataPointUsage.NO_CREATE) or exclude_no_create is False)
            and (registered is None or device_dp.is_registered == registered)
        ]
        for channel in self._channels.values():
            all_data_points.extend(
                channel.get_data_points(category=category, exclude_no_create=exclude_no_create, registered=registered)
            )
        return tuple(all_data_points)

    def get_events(
        self, *, event_type: DeviceTriggerEventType, registered: bool | None = None
    ) -> Mapping[int | None, tuple[GenericEventProtocolAny, ...]]:
        """Return a list of specific events of a channel."""
        events: dict[int | None, tuple[GenericEventProtocolAny, ...]] = {}
        for channel in self._channels.values():
            if (values := channel.get_events(event_type=event_type, registered=registered)) and len(values) > 0:
                events[channel.no] = values
        return events

    def get_generic_data_point(
        self,
        *,
        channel_address: str | None = None,
        parameter: str | None = None,
        paramset_key: ParamsetKey | None = None,
        state_path: str | None = None,
    ) -> GenericDataPointProtocolAny | None:
        """Return a generic data_point from device."""
        if channel_address is None:
            for ch in self._channels.values():
                if dp := ch.get_generic_data_point(
                    parameter=parameter, paramset_key=paramset_key, state_path=state_path
                ):
                    return dp
            return None

        if channel := self.get_channel(channel_address=channel_address):
            return channel.get_generic_data_point(parameter=parameter, paramset_key=paramset_key, state_path=state_path)
        return None

    def get_generic_event(
        self, *, channel_address: str | None = None, parameter: str | None = None, state_path: str | None = None
    ) -> GenericEventProtocolAny | None:
        """Return a generic event from device."""
        if channel_address is None:
            for ch in self._channels.values():
                if event := ch.get_generic_event(parameter=parameter, state_path=state_path):
                    return event
            return None

        if channel := self.get_channel(channel_address=channel_address):
            return channel.get_generic_event(parameter=parameter, state_path=state_path)
        return None

    def get_readable_data_points(self, *, paramset_key: ParamsetKey) -> tuple[GenericDataPointProtocolAny, ...]:
        """Return the list of readable master data points."""
        data_points: list[GenericDataPointProtocolAny] = []
        for channel in self._channels.values():
            data_points.extend(channel.get_readable_data_points(paramset_key=paramset_key))
        return tuple(data_points)

    def identify_channel(self, *, text: str) -> ChannelProtocol | None:
        """Identify channel within a text."""
        for channel_address, channel in self._channels.items():
            if text.endswith(channel_address):
                return channel
            if _contains_word(text=text, word=str(channel.ise_id)):
                return channel
            if _contains_word(text=text, word=str(channel.device.ise_id)):
                return channel

        return None

    def init_week_profile(self, *, data_point: CustomDataPointProtocol) -> None:
        """Initialize the device schedule."""
        # The first custom data point with a schedule owns the profile of its kind.
        if isinstance(week_profile := wp.create_week_profile(data_point=data_point), wp.ClimateWeekProfile):
            if self._climate_week_profile is None and week_profile.has_schedule:
                self._climate_week_profile = week_profile
        elif self._default_week_profile is None and week_profile.has_schedule:
            self._default_week_profile = week_profile

    def is_in_multi_channel_group(self, *, channel_no: int | None) -> bool:
        """Return if multiple channels are in the group."""
        if channel_no is None:
            return False

        if (group_id := self._channel_to_group.get(channel_no)) is None:
            return False
        return sum(1 for m in self._channel_to_group.values() if m == group_id) > 1

    @inspector(scope=ServiceScope.INTERNAL)
    async def load_value_cache(self) -> None:
        """Initialize the parameter cache."""
        if len(self.generic_data_points) > 0:
            await self._value_cache.init_base_data_points()
        if len(self.generic_events) > 0:
            await self._value_cache.init_readable_events()

    async def on_config_changed(self) -> None:
        """Do what is needed on device config change."""
        for channel in self._channels.values():
            await channel.on_config_changed()
        if self._update_data_point:
            await self._update_data_point.on_config_changed()

        for week_profile in self.week_profiles:
            await week_profile.reload_and_cache_schedule()

        await self._file_operations.save_files(save_paramset_descriptions=True)
        self.publish_device_updated_event()

    @loop_check
    def publish_device_updated_event(self, *, notify_data_points: bool = False) -> None:
        """
        Do what is needed when the state of the device has been updated.

        Args:
            notify_data_points: If True, also notify all data points so entities
                refresh their state. This is needed for availability changes where
                UN_REACH on channel :0 affects entities on other channels.

        """
        self._set_modified_at()

        # Notify all data points so entities refresh their availability state.
        # Entities subscribe to their own data point's updated event, not to device events.
        if notify_data_points:
            for dp in self.generic_data_points:
                dp.publish_data_point_updated_event()

        # Publish to EventBus asynchronously
        async def _publish_device_updated() -> None:
            await self._event_bus_provider.event_bus.publish(
                event=DeviceStateChangedEvent(
                    timestamp=datetime.now(),
                    device_address=self._address,
                )
            )

        self._task_scheduler.create_task(
            target=_publish_device_updated,
            name=f"device-updated-{self._address}",
        )

    def refresh_firmware_data(self) -> None:
        """Refresh firmware data of the device."""
        self._firmware.refresh_data()
        # Keep _device_description in sync for on_config_changed and other methods
        self._device_description = self._device_description_provider.get_device_description(
            interface_id=self._interface_id, address=self._address
        )

    @inspector(scope=ServiceScope.INTERNAL)
    async def reload_availability_state(self) -> None:
        """
        Re-read the availability parameters of channel 0 from the backend.

        The backend announces UN_REACH only when the value changes. A transition
        that happens while the connection is down is therefore never delivered,
        and the device keeps the stale value for as long as the central runs.
        Re-reading channel 0 after a reconnect closes that gap.

        Values are applied through the regular event path, so a change reaches
        every data point of the device. A read that fails, or a paramset that
        does not carry the parameter, leaves the data point untouched: an
        unavailable device must never become available by falling back to a
        default.
        """
        if (channel := self.get_channel(channel_address=f"{self._address}{ADDRESS_SEPARATOR}0")) is None:
            return
        data_points = {
            parameter: data_point
            for parameter in RELEVANT_INIT_PARAMETERS
            if (data_point := channel.get_generic_data_point(parameter=parameter, paramset_key=ParamsetKey.VALUES))
            is not None
        }
        if not data_points:
            return

        try:
            values = await self._client.get_paramset(channel_address=channel.address, paramset_key=ParamsetKey.VALUES)
        except BaseHomematicException as bhexc:
            _LOGGER.debug(
                "RELOAD_AVAILABILITY_STATE: Failed to read %s for %s [%s]",
                channel.address,
                self._name,
                extract_exc_args(exc=bhexc),
            )
            return

        received_at = datetime.now()
        for parameter, data_point in data_points.items():
            if (value := values.get(parameter)) is not None:
                await data_point.event(value=value, received_at=received_at)

    @inspector
    async def reload_device_config(self) -> None:
        """
        Reload device configuration and master parameter values.

        This method is intended for external/manual calls to force a reload of device
        configuration data. It updates paramset descriptions, link peers, and reloads
        all master parameter values from the backend.

        Typical use cases:
        - After changing master parameters on BidCos devices (CONFIG_PENDING unreliable)
        - Manual refresh of device configuration
        - Forcing cache updates for debugging

        Internally calls on_config_changed() which handles the actual reload logic.
        """
        await self.on_config_changed()

    def remove(self) -> None:
        """Remove data points from collections and central."""
        for channel in self._channels.values():
            channel.remove()
        # The data points of the device itself: nothing else ends their subscriptions.
        for data_point in (self._update_data_point, *self.week_profile_data_points, *self._schedule_channel_switches):
            if data_point is not None:
                data_point.publish_device_removed_event()

    @inspector
    async def remove_central_links(self) -> None:
        """Remove central links."""
        if self.relevant_for_central_link_management:
            for channel in self._channels.values():
                await channel.remove_central_link()

    @inspector
    async def rename(self, *, new_name: str) -> bool:
        """Rename the device on the CCU."""
        return await self._client.rename_device(ise_id=self._ise_id, new_name=new_name)

    def set_forced_availability(self, *, forced_availability: ForcedDeviceAvailability) -> None:
        """Set the availability of the device."""
        if self._availability.forced_availability == forced_availability:
            return

        availability_changed = self._availability.set_forced(forced_availability=forced_availability)

        # Always refresh data points when forced_availability value changes
        for dp in self.generic_data_points:
            dp.publish_data_point_updated_event()

        # Only publish lifecycle event if availability actually changed
        if availability_changed:
            new_available = self.available

            async def _publish_availability_event() -> None:
                await self._event_bus_provider.event_bus.publish(
                    event=DeviceLifecycleEvent(
                        timestamp=datetime.now(),
                        event_type=DeviceLifecycleEventType.AVAILABILITY_CHANGED,
                        availability_changes=((self._address, new_available),),
                        device_names=(self._name,),
                    )
                )

            self._task_scheduler.create_task(
                target=_publish_availability_event,
                name=f"availability-forced-{self._address}",
            )

    def set_schedule_channel_switches(self, *, switches: tuple[ScheduleChannelSwitchProtocol, ...]) -> None:
        """Set the schedule channel switch data points."""
        self._schedule_channel_switches = switches  # type: ignore[assignment]

    def set_week_profile_data_point(self, *, week_profile_data_point: WeekProfileDataPointProtocol) -> None:
        """Set the week profile data point reference."""
        if isinstance(week_profile_data_point, wps.ClimateWeekProfileDataPoint):
            self._climate_week_profile_data_point = week_profile_data_point
        else:
            self._default_week_profile_data_point = week_profile_data_point  # type: ignore[assignment]

    def subscribe_to_device_updated(self, *, handler: DeviceUpdatedHandler) -> UnsubscribeCallback:
        """Subscribe update handler."""

        # Create adapter that filters for this device's events
        def event_handler(*, event: DeviceStateChangedEvent) -> None:
            if event.device_address == self._address:
                handler()

        return self._event_bus_provider.event_bus.subscribe(
            event_type=DeviceStateChangedEvent,
            event_key=self._address,
            handler=event_handler,
        )

    def subscribe_to_firmware_updated(self, *, handler: FirmwareUpdateHandler) -> UnsubscribeCallback:
        """Subscribe firmware update handler."""
        return self._firmware.subscribe_to_updated(handler=handler)

    @inspector
    async def update_firmware(self, *, refresh_after_update_intervals: tuple[int, ...]) -> bool:
        """Update the firmware of the Homematic device."""
        return await self._firmware.update(refresh_after_update_intervals=refresh_after_update_intervals)

    def _identify_manufacturer(self) -> Manufacturer:
        """Identify the manufacturer of a device."""
        if self._model.lower().startswith("hb"):
            return Manufacturer.HB
        if self._model.lower().startswith("alpha"):
            return Manufacturer.MOEHLENHOFF
        return Manufacturer.EQ3

    def _set_modified_at(self) -> None:
        self._modified_at = datetime.now()


class Channel(ChannelProtocol, LogContextMixin):
    """
    Represent a device channel containing data points and events.

    Channels group related parameters and provide the organizational structure
    for data points within a device. Each channel has a unique address (e.g.,
    ``VCU0000001:1``) and contains generic, custom, and calculated data points.

    Responsibilities
    ----------------
    1. **Data Point Storage**: Stores generic, custom, and calculated data points.
    2. **Event Storage**: Stores generic events (KEYPRESS, MOTION, etc.).
    3. **Grouping**: Multi-channel grouping support (e.g., for multi-gang switches).
    4. **Link Peers**: Link partner management for peer-to-peer communication.
    5. **Paramset Access**: Access to VALUES and MASTER paramset descriptions.

    Access pattern
    --------------
    Channels access protocol interfaces through their parent device:
    ``self._device.event_bus_provider``, ``self._device.client``, etc.

    Protocol compliance
    -------------------
    Implements ``ChannelProtocol``, a flat composite declaring all members directly:

    - Identification (address, name, no, type_name)
    - DataPoint and event access methods
    - Channel group management (group_master, link_peer_channels)
    - Additional metadata (device, function, room, paramset_descriptions)
    - Central link operations
    - Lifecycle methods (finalize_init, on_config_changed, remove)
    """

    __slots__ = (
        "_address",
        "_cached_group_master",
        "_cached_group_no",
        "_cached_is_in_multi_group",
        "_calculated_data_points",
        "_channel_description",
        "_combined_data_points",
        "_custom_data_point",
        "_device",
        "_event_groups",
        "_function",
        "_generic_data_points",
        "_generic_events",
        "_is_schedule_channel",
        "_ise_id",
        "_link_peer_addresses",
        "_link_source_categories",
        "_link_source_roles",
        "_link_target_categories",
        "_link_target_roles",
        "_modified_at",
        "_name_data",
        "_no",
        "_paramset_keys",
        "_rooms",
        "_state_path_to_dpk",
        "_type_name",
        "_type_translation",
        "_unique_id",
    )

    def __init__(self, *, device: DeviceProtocol, channel_address: str) -> None:
        """Initialize the channel object."""
        self._device: Final = device
        self._address: Final = channel_address
        self._ise_id: Final = self._device.device_details_provider.get_address_id(address=channel_address)
        self._no: Final[int | None] = get_channel_no(address=channel_address)
        self._name_data: Final = get_channel_name_data(channel=self)
        self._channel_description: DeviceDescription = self._device.device_description_provider.get_device_description(
            interface_id=self._device.interface_id, address=channel_address
        )
        self._type_name: Final[str] = self._channel_description["TYPE"]
        self._type_translation: Final = (
            ccu_translations.get_channel_type_translation(
                channel_type=self._type_name,
                locale=self._device.config_provider.config.locale,
            )
            or self._name_data.channel_name
        )
        self._is_schedule_channel: Final[bool] = WEEK_PROFILE_PATTERN.match(self._type_name) is not None
        self._paramset_keys: Final = tuple(
            ParamsetKey(paramset_key) for paramset_key in self._channel_description["PARAMSETS"]
        )

        self._unique_id: Final = generate_channel_unique_id(
            config_provider=self._device.config_provider, address=channel_address
        )
        self._calculated_data_points: Final[dict[DataPointKey, CalculatedDataPointProtocol]] = {}
        self._combined_data_points: Final[dict[DataPointKey, CombinedDataPointProtocol]] = {}
        self._custom_data_point: hmce.CustomDataPoint | None = None
        self._event_groups: Final[dict[DeviceTriggerEventType, hmev.ChannelEventGroup]] = {}
        self._generic_data_points: Final[dict[DataPointKey, GenericDataPointProtocolAny]] = {}
        self._generic_events: Final[dict[DataPointKey, GenericEventProtocolAny]] = {}
        self._state_path_to_dpk: Final[dict[str, DataPointKey]] = {}
        self._link_peer_addresses: tuple[str, ...] = ()
        self._link_source_roles: tuple[str, ...] = (
            tuple(source_roles.split(" "))
            if (source_roles := self._channel_description.get("LINK_SOURCE_ROLES"))
            else ()
        )
        self._link_source_categories: Final = get_link_source_categories(
            source_roles=self._link_source_roles, channel_type_name=self._type_name
        )
        self._link_target_roles: tuple[str, ...] = (
            tuple(target_roles.split(" "))
            if (target_roles := self._channel_description.get("LINK_TARGET_ROLES"))
            else ()
        )
        self._link_target_categories: Final = get_link_target_categories(
            target_roles=self._link_target_roles, channel_type_name=self._type_name
        )
        self._modified_at: datetime = INIT_DATETIME
        self._rooms: Final = self._device.device_details_provider.get_channel_rooms(channel_address=channel_address)
        self._function: Final = self._device.device_details_provider.get_function_text(address=self._address)
        self.init_channel()

    def __str__(self) -> str:
        """Provide some useful information."""
        return (
            f"address: {self._address}, "
            f"type: {self._type_name}, "
            f"generic dps: {len(self._generic_data_points)}, "
            f"calculated dps: {len(self._calculated_data_points)}, "
            f"custom dp: {self._custom_data_point is not None}, "
            f"events: {len(self._generic_events)}"
        )

    address: Final = DelegatedProperty[str](path="_address")
    custom_data_point: Final = DelegatedProperty[hmce.CustomDataPoint | None](path="_custom_data_point")
    description: Final = DelegatedProperty[DeviceDescription](path="_channel_description")
    device: Final = DelegatedProperty[DeviceProtocol](path="_device", log_context=True)
    event_groups: Final = DelegatedProperty[dict[DeviceTriggerEventType, hmev.ChannelEventGroup]](path="_event_groups")
    full_name: Final = DelegatedProperty[str](path="_name_data.full_name")
    function: Final = DelegatedProperty[str | None](path="_function")
    is_schedule_channel: Final = DelegatedProperty[bool](path="_is_schedule_channel")
    ise_id: Final = DelegatedProperty[int](path="_ise_id")
    link_peer_addresses: Final = DelegatedProperty[tuple[str, ...]](path="_link_peer_addresses")
    link_peer_source_categories: Final = DelegatedProperty[tuple[str, ...]](path="_link_source_categories")
    link_peer_target_categories: Final = DelegatedProperty[tuple[str, ...]](path="_link_target_categories")
    name: Final = DelegatedProperty[str](path="_name_data.channel_name")
    name_data: Final = DelegatedProperty[ChannelNameData](path="_name_data")
    no: Final = DelegatedProperty[int | None](path="_no", log_context=True)
    paramset_keys: Final = DelegatedProperty[tuple[ParamsetKey, ...]](path="_paramset_keys")
    rooms: Final = DelegatedProperty[set[str]](path="_rooms")
    type_name: Final = DelegatedProperty[str](path="_type_name")
    type_translation: Final = DelegatedProperty[str](path="_type_translation")
    unique_id: Final = DelegatedProperty[str](path="_unique_id")

    @property
    def _has_key_press_events(self) -> bool:
        """Return if channel has KEYPRESS events."""
        return any(event for event in self.generic_events if event.event_type is DeviceTriggerEventType.KEYPRESS)

    @property
    def calculated_data_points(self) -> tuple[CalculatedDataPointProtocol, ...]:
        """Return the calculated data points."""
        return tuple(self._calculated_data_points.values())

    @property
    def combined_data_points(self) -> tuple[CombinedDataPointProtocol, ...]:
        """Return the combined data points."""
        return tuple(self._combined_data_points.values())

    @property
    def data_point_paths(self) -> tuple[str, ...]:
        """Return the data point paths."""
        return tuple(self._state_path_to_dpk.keys())

    @property
    def generic_data_points(self) -> tuple[GenericDataPointProtocolAny, ...]:
        """Return the generic data points."""
        return tuple(self._generic_data_points.values())

    @property
    def generic_events(self) -> tuple[GenericEventProtocolAny, ...]:
        """Return the generic events."""
        return tuple(self._generic_events.values())

    @property
    def is_group_master(self) -> bool:
        """Return if group master of channel."""
        return self.group_no == self._no

    @property
    def link_peer_channels(self) -> tuple[ChannelProtocol, ...]:
        """Return the link peer channel."""
        return tuple(
            channel
            for address in self._link_peer_addresses
            if self._link_peer_addresses
            and (channel := self._device.channel_lookup.get_channel(channel_address=address)) is not None
        )

    @property
    def operation_mode(self) -> str | None:
        """Return the channel operation mode if available."""
        if (
            cop := self.get_generic_data_point(parameter=Parameter.CHANNEL_OPERATION_MODE)
        ) is not None and cop.value is not None:
            return str(cop.value)
        return None

    @property
    def paramset_descriptions(self) -> Mapping[ParamsetKey, Mapping[str, ParameterData]]:
        """Return the paramset descriptions of the channel."""
        return self._device.paramset_description_provider.get_channel_paramset_descriptions(
            interface_id=self._device.interface_id, channel_address=self._address
        )

    @property
    def room(self) -> str | None:
        """Return the room of the device, if only one assigned in the backend."""
        if self._rooms and len(self._rooms) == 1:
            return list(self._rooms)[0]
        if self.is_group_master:
            return None
        if (master_channel := self.group_master) is not None:
            return master_channel.room
        return None

    @hm_property(cached=True)
    def group_master(self) -> ChannelProtocol | None:
        """Return the master channel of the group."""
        if self.group_no is None:
            return None
        return (
            self
            if self.is_group_master
            else self._device.get_channel(channel_address=f"{self._device.address}:{self.group_no}")
        )

    @hm_property(cached=True)
    def group_no(self) -> int | None:
        """Return the no of the channel group."""
        return self._device.get_channel_group_no(channel_no=self._no)

    @hm_property(cached=True)
    def is_in_multi_group(self) -> bool:
        """Return if multiple channels are in the group."""
        return self._device.is_in_multi_channel_group(channel_no=self._no)

    def add_data_point(self, *, data_point: CallbackDataPointProtocol) -> None:
        """Add a data_point to a channel."""
        if isinstance(data_point, BaseParameterDataPointProtocol):
            self._device.event_subscription_manager.add_data_point_subscription(data_point=data_point)
            self._state_path_to_dpk[data_point.state_path] = data_point.dpk
        if isinstance(data_point, CalculatedDataPointProtocol):
            self._calculated_data_points[data_point.dpk] = data_point
        if isinstance(data_point, CombinedDataPointProtocol):
            self._combined_data_points[data_point.dpk] = data_point
        if isinstance(data_point, GenericDataPointProtocol):
            self._generic_data_points[data_point.dpk] = data_point
        if isinstance(data_point, hmce.CustomDataPoint):
            self._custom_data_point = data_point
        if isinstance(data_point, GenericEventProtocol):
            self._generic_events[data_point.dpk] = data_point

    @inspector(scope=ServiceScope.INTERNAL)
    async def cleanup_central_link_metadata(self) -> None:
        """Cleanup the metadata for central links."""
        if metadata := await self._device.client.get_metadata(address=self._address, data_id=REPORT_VALUE_USAGE_DATA):
            await self._device.client.set_metadata(
                address=self._address,
                data_id=REPORT_VALUE_USAGE_DATA,
                value={key: value for key, value in metadata.items() if key in CLICK_EVENTS},
            )

    @inspector(scope=ServiceScope.INTERNAL)
    async def create_central_link(self) -> None:
        """Create a central link to support press events."""
        if self._has_key_press_events and not await self._has_central_link():
            await self._device.client.report_value_usage(
                channel_address=self._address, value_id=REPORT_VALUE_USAGE_VALUE_ID, ref_counter=1
            )

    async def finalize_init(self) -> None:
        """Finalize the channel init action after model setup."""
        for ge in self._generic_data_points.values():
            await ge.finalize_init()
        for gev in self._generic_events.values():
            await gev.finalize_init()
        for cdp in self._calculated_data_points.values():
            await cdp.finalize_init()
        for cbdp in self._combined_data_points.values():
            await cbdp.finalize_init()
        if self._custom_data_point:
            await self._custom_data_point.finalize_init()
        # Create event groups by DeviceTriggerEventType
        if self._generic_events:
            # Group events by their event_type
            events_by_type: dict[DeviceTriggerEventType, list[GenericEventProtocolAny]] = {}
            for event in self._generic_events.values():
                events_by_type.setdefault(event.event_type, []).append(event)

            # Create one ChannelEventGroup per DeviceTriggerEventType
            for event_type, events in events_by_type.items():
                event_group = hmev.ChannelEventGroup(
                    channel=self,
                    device_trigger_event_type=event_type,
                    events=tuple(events),
                )
                self._event_groups[event_type] = event_group
                await event_group.finalize_init()

    def get_calculated_data_point(self, *, parameter: str) -> CalculatedDataPointProtocol | None:
        """Return a calculated data_point from device."""
        return self._calculated_data_points.get(
            DataPointKey(
                interface_id=self._device.interface_id,
                channel_address=self._address,
                paramset_key=ParamsetKey.CALCULATED,
                parameter=parameter,
            )
        )

    def get_data_points(
        self,
        *,
        category: DataPointCategory | None = None,
        exclude_no_create: bool = True,
        registered: bool | None = None,
    ) -> tuple[CallbackDataPointProtocol, ...]:
        """Get all data points of the device."""
        all_data_points: list[CallbackDataPointProtocol] = (
            list(self._generic_data_points.values())
            + list(self._calculated_data_points.values())
            + list(self._combined_data_points.values())
        )
        if self._custom_data_point:
            all_data_points.append(self._custom_data_point)

        return tuple(
            dp
            for dp in all_data_points
            if dp is not None
            and (category is None or dp.category == category)
            and ((exclude_no_create and dp.usage != DataPointUsage.NO_CREATE) or exclude_no_create is False)
            and (registered is None or dp.is_registered == registered)
        )

    def get_events(
        self, *, event_type: DeviceTriggerEventType, registered: bool | None = None
    ) -> tuple[GenericEventProtocolAny, ...]:
        """Return a list of specific events of a channel."""
        return tuple(
            event
            for event in self._generic_events.values()
            if (event.event_type == event_type and (registered is None or event.is_registered == registered))
        )

    def get_generic_data_point(
        self, *, parameter: str | None = None, paramset_key: ParamsetKey | None = None, state_path: str | None = None
    ) -> GenericDataPointProtocolAny | None:
        """Return a generic data_point from device."""
        if state_path is not None and (dpk := self._state_path_to_dpk.get(state_path)) is not None:
            return self._generic_data_points.get(dpk)
        if parameter is None:
            return None
        if paramset_key:
            return self._generic_data_points.get(
                DataPointKey(
                    interface_id=self._device.interface_id,
                    channel_address=self._address,
                    paramset_key=paramset_key,
                    parameter=parameter,
                )
            )

        if dp := self._generic_data_points.get(
            DataPointKey(
                interface_id=self._device.interface_id,
                channel_address=self._address,
                paramset_key=ParamsetKey.VALUES,
                parameter=parameter,
            )
        ):
            return dp
        return self._generic_data_points.get(
            DataPointKey(
                interface_id=self._device.interface_id,
                channel_address=self._address,
                paramset_key=ParamsetKey.MASTER,
                parameter=parameter,
            )
        )

    def get_generic_event(
        self, *, parameter: str | None = None, state_path: str | None = None
    ) -> GenericEventProtocolAny | None:
        """Return a generic event from device."""
        if state_path is not None and (dpk := self._state_path_to_dpk.get(state_path)) is not None:
            return self._generic_events.get(dpk)
        if parameter is None:
            return None

        return self._generic_events.get(
            DataPointKey(
                interface_id=self._device.interface_id,
                channel_address=self._address,
                paramset_key=ParamsetKey.VALUES,
                parameter=parameter,
            )
        )

    def get_readable_data_points(self, *, paramset_key: ParamsetKey) -> tuple[GenericDataPointProtocolAny, ...]:
        """Return the list of readable master data points."""
        return tuple(
            ge for ge in self._generic_data_points.values() if ge.is_readable and ge.paramset_key == paramset_key
        )

    def has_link_source_category(self, *, category: DataPointCategory) -> bool:
        """Return if channel is receiver."""
        return category in self._link_source_categories

    def has_link_target_category(self, *, category: DataPointCategory) -> bool:
        """Return if channel is transmitter."""
        return category in self._link_target_categories

    def init_channel(self) -> None:
        """Initialize the channel."""
        self._device.task_scheduler.create_task(target=self.init_link_peer(), name=f"init_channel_{self._address}")

    async def init_link_peer(self) -> None:
        """Initialize the link partners."""
        if self._link_source_categories and self._device.model not in VIRTUAL_REMOTE_MODELS:
            try:
                link_peer_addresses = await self._device.client.get_link_peers(channel_address=self._address)
            except ClientException:
                # Device may have been deleted or is temporarily unavailable
                _LOGGER.debug("INIT_LINK_PEER: Failed to get link peers for %s", self._address)
                return
            if self._link_peer_addresses != link_peer_addresses:
                self._link_peer_addresses = link_peer_addresses
                self.publish_link_peer_changed_event()

    async def load_values(self, *, call_source: CallSource, direct_call: bool = False) -> None:
        """Load data for the channel."""
        for ge in self._generic_data_points.values():
            await ge.load_data_point_value(call_source=call_source, direct_call=direct_call)
        for gev in self._generic_events.values():
            await gev.load_data_point_value(call_source=call_source, direct_call=direct_call)
        for cdp in self._calculated_data_points.values():
            await cdp.load_data_point_value(call_source=call_source, direct_call=direct_call)
        for cbdp in self._combined_data_points.values():
            await cbdp.load_data_point_value(call_source=call_source, direct_call=direct_call)
        if self._custom_data_point:
            await self._custom_data_point.load_data_point_value(call_source=call_source, direct_call=direct_call)

    async def on_config_changed(self) -> None:
        """Do what is needed on device config change."""
        # reload paramset_descriptions
        await self._reload_paramset_descriptions()

        # re init link peers
        await self.init_link_peer()

        for ge in self._generic_data_points.values():
            await ge.on_config_changed()
        for gev in self._generic_events.values():
            await gev.on_config_changed()
        for cdp in self._calculated_data_points.values():
            await cdp.on_config_changed()
        for cbdp in self._combined_data_points.values():
            await cbdp.on_config_changed()
        if self._custom_data_point:
            await self._custom_data_point.on_config_changed()

    @loop_check
    def publish_link_peer_changed_event(self) -> None:
        """Do what is needed when the link peer has been changed for the device."""

        # Publish to EventBus asynchronously
        async def _publish_link_peer_changed() -> None:
            await self._device.event_bus_provider.event_bus.publish(
                event=LinkPeerChangedEvent(
                    timestamp=datetime.now(),
                    channel_address=self._address,
                )
            )

        self._device.task_scheduler.create_task(
            target=_publish_link_peer_changed,
            name=f"link-peer-changed-{self._address}",
        )

    @inspector
    async def reload_channel_config(self) -> None:
        """
        Reload channel configuration and master parameter values.

        This method is intended for external/manual calls to force a reload of channel
        configuration data. It updates paramset descriptions, link peers, and reloads
        all master parameter values for this channel from the backend.

        Typical use cases:
        - After changing master parameters on BidCos channels (CONFIG_PENDING unreliable)
        - Manual refresh of channel configuration
        - Forcing cache updates for debugging

        Internally calls on_config_changed() which handles the actual reload logic.
        """
        await self.on_config_changed()

    def remove(self) -> None:
        """Remove data points from collections and central."""
        # Clean up event groups first
        for event_group in self._event_groups.values():
            event_group.cleanup_subscriptions()
            event_group.publish_device_removed_event()
        self._event_groups.clear()

        for event in self.generic_events:
            self._remove_data_point(data_point=event)
        self._generic_events.clear()

        for ccdp in self.calculated_data_points:
            self._remove_data_point(data_point=ccdp)
        self._calculated_data_points.clear()

        for cbdp in tuple(self._combined_data_points.values()):
            self._remove_data_point(data_point=cbdp)
        self._combined_data_points.clear()

        for gdp in self.generic_data_points:
            self._remove_data_point(data_point=gdp)
        self._generic_data_points.clear()

        if self._custom_data_point:
            self._remove_data_point(data_point=self._custom_data_point)
        self._state_path_to_dpk.clear()

        # Clean up channel-level EventBus subscriptions (e.g., LinkPeerChangedEvent)
        self._device.event_bus_provider.event_bus.clear_subscriptions_by_key(event_key=self._address)

    @inspector(scope=ServiceScope.INTERNAL)
    async def remove_central_link(self) -> None:
        """Remove a central link."""
        if not self._has_key_press_events:
            return
        has_link, has_programs = await asyncio.gather(self._has_central_link(), self._has_program_ids())
        if has_link and not has_programs:
            await self._device.client.report_value_usage(
                channel_address=self._address, value_id=REPORT_VALUE_USAGE_VALUE_ID, ref_counter=0
            )

    @inspector
    async def rename(self, *, new_name: str) -> bool:
        """Rename the channel on the CCU."""
        return await self._device.client.rename_channel(ise_id=self._ise_id, new_name=new_name)

    def subscribe_to_link_peer_changed(self, *, handler: LinkPeerChangedHandler) -> UnsubscribeCallback:
        """Subscribe to the link peer changed event."""

        # Create adapter that filters for this channel's events
        def event_handler(*, event: LinkPeerChangedEvent) -> None:
            if event.channel_address == self._address:
                handler()

        return self._device.event_bus_provider.event_bus.subscribe(
            event_type=LinkPeerChangedEvent,
            event_key=self._address,
            handler=event_handler,
        )

    async def _has_central_link(self) -> bool:
        """Check if central link exists."""
        try:
            if metadata := await self._device.client.get_metadata(
                address=self._address, data_id=REPORT_VALUE_USAGE_DATA
            ):
                return any(
                    key
                    for key, value in metadata.items()
                    if isinstance(key, str)
                    and isinstance(value, int)
                    and key == REPORT_VALUE_USAGE_VALUE_ID
                    and value > 0
                )
        except BaseHomematicException as bhexc:
            _LOGGER.debug("HAS_CENTRAL_LINK failed: %s", extract_exc_args(exc=bhexc))
        return False

    async def _has_program_ids(self) -> bool:
        """Return if a channel has program ids."""
        return bool(await self._device.client.has_program_ids(ise_id=self._ise_id))

    @inspector(scope=ServiceScope.INTERNAL)
    async def _reload_paramset_descriptions(self) -> None:
        """
        Reload paramset for channel.

        LINK paramsets are skipped as they are only relevant for device linking
        and are fetched dynamically when links are configured.
        """
        for paramset_key in self._paramset_keys:
            # Skip LINK paramsets - they are only relevant for device linking
            if paramset_key == ParamsetKey.LINK:
                continue
            await self._device.client.fetch_paramset_description(
                channel_address=self._address,
                paramset_key=paramset_key,
                device_type=self._device.model,
            )

    def _remove_data_point(self, *, data_point: CallbackDataPointProtocol) -> None:
        """Remove a data_point from a channel."""
        # Clean up internal subscriptions for custom/calculated data points
        if isinstance(data_point, (hmce.CustomDataPoint, CalculatedDataPointProtocol, CombinedDataPointProtocol)):
            data_point.unsubscribe_from_data_point_updated()

        # Remove from collections
        if isinstance(data_point, BaseParameterDataPointProtocol):
            self._device.event_subscription_manager.remove_data_point_subscription(data_point=data_point)
            self._state_path_to_dpk.pop(data_point.state_path, None)
        if isinstance(data_point, CalculatedDataPointProtocol):
            self._calculated_data_points.pop(data_point.dpk, None)
        if isinstance(data_point, CombinedDataPointProtocol):
            self._combined_data_points.pop(data_point.dpk, None)
        if isinstance(data_point, GenericDataPointProtocol):
            self._generic_data_points.pop(data_point.dpk, None)
        if isinstance(data_point, hmce.CustomDataPoint):
            self._custom_data_point = None
        if isinstance(data_point, GenericEventProtocol):
            self._generic_events.pop(data_point.dpk, None)

        # Publish removed event and cleanup subscriptions (async, cleanup after event)
        data_point.publish_device_removed_event()

    def _set_modified_at(self) -> None:
        self._modified_at = datetime.now()


class _DeviceAvailability:
    """
    Availability state management for a device.

    Compute device reachability from UN_REACH/STICKY_UN_REACH parameters,
    battery level, low battery indicator, signal strength, and last update
    timestamp. Support forced availability overrides.

    External access
    ---------------
    Used internally by ``Device.availability``, ``Device.available``, and
    ``Device.set_forced_availability()``.
    """

    __slots__ = (
        "_device",
        "_forced_availability",
    )

    def __init__(self, *, device: DeviceProtocol) -> None:
        """Initialize availability state."""
        self._device: Final = device
        self._forced_availability: ForcedDeviceAvailability = ForcedDeviceAvailability.NOT_SET

    @property
    def _dp_config_pending(self) -> DpBinarySensor | None:
        """Return the CONFIG_PENDING data point."""
        return cast(
            DpBinarySensor | None,
            self._device.get_generic_data_point(
                channel_address=f"{self._device.address}:0", parameter=Parameter.CONFIG_PENDING
            ),
        )

    @property
    def _dp_sticky_un_reach(self) -> DpBinarySensor | None:
        """Return the STICKY_UN_REACH data point."""
        return cast(
            DpBinarySensor | None,
            self._device.get_generic_data_point(
                channel_address=f"{self._device.address}:0", parameter=Parameter.STICKY_UN_REACH
            ),
        )

    @property
    def _dp_un_reach(self) -> DpBinarySensor | None:
        """Return the UN_REACH data point."""
        return cast(
            DpBinarySensor | None,
            self._device.get_generic_data_point(
                channel_address=f"{self._device.address}:0", parameter=Parameter.UN_REACH
            ),
        )

    @property
    def forced_availability(self) -> ForcedDeviceAvailability:
        """Return the forced availability state."""
        return self._forced_availability

    def get_availability_info(self) -> AvailabilityInfo:
        """Return bundled availability information."""
        return AvailabilityInfo(
            is_reachable=self.is_reachable(),
            last_updated=self._get_last_updated(),
            battery_level=self._get_battery_level(),
            low_battery=self._get_low_battery(),
            signal_strength=self._get_signal_strength(),
        )

    def is_config_pending(self) -> bool:
        """Return if a config change of the device is pending."""
        if (dp := self._dp_config_pending) is not None and dp.value is not None:
            return dp.value is True
        return False

    def is_reachable(self) -> bool:
        """Return if device is reachable."""
        if self._forced_availability != ForcedDeviceAvailability.NOT_SET:
            return self._forced_availability == ForcedDeviceAvailability.FORCE_TRUE
        if (un_reach := self._dp_un_reach) is None:
            un_reach = self._dp_sticky_un_reach
        if un_reach is not None and un_reach.value is not None:
            return not un_reach.value
        return True

    def set_forced(self, *, forced_availability: ForcedDeviceAvailability) -> bool:
        """
        Set forced availability. Return True if availability actually changed.

        The caller (Device) is responsible for publishing events if True is returned.
        """
        if self._forced_availability == forced_availability:
            return False
        old_available = self.is_reachable()
        self._forced_availability = forced_availability
        return old_available != self.is_reachable()

    def _get_battery_level(self) -> int | None:
        """Return battery level percentage (0-100)."""
        # First try OperatingVoltageLevel calculated data point on channel 0
        ch0_address = f"{self._device.address}:0"
        if (
            (ch0 := self._device.get_channel(channel_address=ch0_address)) is not None
            and (
                ovl := ch0.get_calculated_data_point(
                    parameter=CalculatedParameter.OPERATING_VOLTAGE_LEVEL,
                )
            )
            is not None
            and ovl.value is not None
        ):
            return int(ovl.value)

        # Fallback to BATTERY_STATE if available (channel 0)
        # BATTERY_STATE is typically 0-100 percentage or voltage
        # If value > 10, assume it's already a percentage
        # If value <= 10, assume it's voltage and can't be converted without battery info
        if (
            (
                dp := self._device.get_generic_data_point(
                    channel_address=f"{self._device.address}:0",
                    parameter=Parameter.BATTERY_STATE,
                )
            )
            is not None
            and dp.value is not None
            and (value := float(dp.value)) > 10
        ):
            return int(value)
        return None

    def _get_last_updated(self) -> datetime | None:
        """Return the most recent data point modification time."""
        latest = INIT_DATETIME
        for channel in self._device.channels.values():
            for dp in channel.get_data_points(exclude_no_create=False):
                latest = max(latest, dp.modified_at)
        return latest if latest > INIT_DATETIME else None

    def _get_low_battery(self) -> bool | None:
        """Return low battery indicator from LOW_BAT or LOWBAT parameter."""
        # Check channels 0, 1, 2 for LOW_BAT (different devices use different channels).
        # Classic BidCos-RF devices report LOWBAT instead of LOW_BAT.
        for channel_no in (0, 1, 2):
            for parameter in (Parameter.LOW_BAT, Parameter.LOWBAT):
                if (
                    dp := self._device.get_generic_data_point(
                        channel_address=f"{self._device.address}:{channel_no}",
                        parameter=parameter,
                    )
                ) is not None and dp.value is not None:
                    return dp.value is True
        return None

    def _get_signal_strength(self) -> int | None:
        """Return signal strength in dBm from RSSI_DEVICE."""
        if (
            dp := self._device.get_generic_data_point(
                channel_address=f"{self._device.address}:0",
                parameter=Parameter.RSSI_DEVICE,
            )
        ) is not None and dp.value is not None:
            return int(dp.value)
        return None


class _DeviceFirmware:
    """
    Firmware management for a device.

    Handle firmware version tracking, update state monitoring, and
    firmware update operations. Publish FirmwareStateChangedEvent
    when firmware state changes.

    External access
    ---------------
    Used internally by ``Device.refresh_firmware_data()``,
    ``Device.update_firmware()``, and ``Device.subscribe_to_firmware_updated()``.
    """

    __slots__ = (
        "_device",
        "_device_description",
    )

    def __init__(self, *, device: DeviceProtocol, device_description: DeviceDescription) -> None:
        """Initialize firmware management."""
        self._device: Final = device
        self._device_description: DeviceDescription = device_description

    @property
    def available_firmware(self) -> str | None:
        """Return the available firmware of the device."""
        return str(self._device_description.get("AVAILABLE_FIRMWARE", ""))

    @property
    def firmware(self) -> str:
        """Return the firmware of the device."""
        return self._device_description.get("FIRMWARE") or "0.0"

    @property
    def firmware_updatable(self) -> bool:
        """Return the firmware update state of the device."""
        return self._device_description.get("FIRMWARE_UPDATABLE") or False

    @property
    def firmware_update_state(self) -> DeviceFirmwareState:
        """Return the firmware update state of the device."""
        return DeviceFirmwareState(self._device_description.get("FIRMWARE_UPDATE_STATE") or DeviceFirmwareState.UNKNOWN)

    def refresh_data(self) -> None:
        """Refresh firmware data from device description provider."""
        old_available_firmware = self.available_firmware
        old_firmware = self.firmware
        old_firmware_update_state = self.firmware_update_state
        old_firmware_updatable = self.firmware_updatable
        self._device_description = self._device.device_description_provider.get_device_description(
            interface_id=self._device.interface_id, address=self._device.address
        )
        if (
            old_available_firmware != self.available_firmware
            or old_firmware != self.firmware
            or old_firmware_update_state != self.firmware_update_state
            or old_firmware_updatable != self.firmware_updatable
        ):
            self._publish_firmware_changed()

    def subscribe_to_updated(self, *, handler: FirmwareUpdateHandler) -> UnsubscribeCallback:
        """Subscribe firmware update handler."""

        # Create adapter that filters for this device's events
        def event_handler(*, event: FirmwareStateChangedEvent) -> None:
            if event.device_address == self._device.address:
                handler()

        return self._device.event_bus_provider.event_bus.subscribe(
            event_type=FirmwareStateChangedEvent,
            event_key=self._device.address,
            handler=event_handler,
        )

    async def update(self, *, refresh_after_update_intervals: tuple[int, ...]) -> bool:
        """Update the firmware of the Homematic device."""
        update_result = await self._device.client.update_device_firmware(device_address=self._device.address)

        async def refresh_data() -> None:
            for refresh_interval in refresh_after_update_intervals:
                await asyncio.sleep(refresh_interval)
                await self._device.device_data_refresher.refresh_firmware_data(device_address=self._device.address)

        if refresh_after_update_intervals:
            self._device.task_scheduler.create_task(target=refresh_data, name="refresh_firmware_data")

        return update_result

    def _publish_firmware_changed(self) -> None:
        """Publish firmware state changed event."""

        async def _publish() -> None:
            await self._device.event_bus_provider.event_bus.publish(
                event=FirmwareStateChangedEvent(
                    timestamp=datetime.now(),
                    device_address=self._device.address,
                )
            )

        self._device.task_scheduler.create_task(target=_publish, name=f"firmware-updated-{self._device.address}")


class _ValueCache:
    """
    Cache for lazy loading and temporary storage of parameter values.

    This cache minimizes RPC calls by storing fetched parameter values and
    providing them on subsequent requests within a validity period.

    External access
    ---------------
    Accessed via ``device.value_cache`` property. Used by DataPoint classes in
    ``model/data_point.py`` to load values via ``get_value()``.

    Cache strategy
    --------------
    - First checks the central data cache for VALUES paramset
    - Falls back to device-local cache with timestamp-based validity
    - Uses semaphore for thread-safe concurrent access
    """

    __slots__ = (
        "_device",
        "_device_cache",
        "_sema_get_or_load_value",
    )

    _NO_VALUE_CACHE_ENTRY: Final = "NO_VALUE_CACHE_ENTRY"

    def __init__(self, *, device: DeviceProtocol) -> None:
        """Initialize the value cache."""
        self._sema_get_or_load_value: Final = asyncio.Semaphore()
        self._device: Final = device
        # {key, CacheEntry}
        self._device_cache: Final[dict[DataPointKey, CacheEntry]] = {}

    async def get_value(
        self,
        *,
        dpk: DataPointKey,
        call_source: CallSource,
        direct_call: bool = False,
    ) -> Any:
        """Load data."""
        async with self._sema_get_or_load_value:
            if direct_call is False and (cached_value := self._get_value_from_cache(dpk=dpk)) != NO_CACHE_ENTRY:
                return NO_CACHE_ENTRY if cached_value == self._NO_VALUE_CACHE_ENTRY else cached_value

            value_dict: dict[str, Any] = {dpk.parameter: self._NO_VALUE_CACHE_ENTRY}
            try:
                value_dict = await self._get_values_for_cache(dpk=dpk)
            except BaseHomematicException as bhexc:
                _LOGGER.debug(
                    "GET_OR_LOAD_VALUE: Failed to get data for %s, %s, %s, %s: %s",
                    self._device.model,
                    dpk.channel_address,
                    dpk.parameter,
                    call_source,
                    extract_exc_args(exc=bhexc),
                )
            for d_parameter, d_value in value_dict.items():
                self._add_entry_to_device_cache(
                    dpk=DataPointKey(
                        interface_id=dpk.interface_id,
                        channel_address=dpk.channel_address,
                        paramset_key=dpk.paramset_key,
                        parameter=d_parameter,
                    ),
                    value=d_value,
                )
            return (
                NO_CACHE_ENTRY
                if (value := value_dict.get(dpk.parameter)) and value == self._NO_VALUE_CACHE_ENTRY
                else value
            )

    async def init_base_data_points(self) -> None:
        """Load data by get_value."""
        try:
            for dp in self._get_base_data_points():
                await dp.load_data_point_value(call_source=CallSource.HM_INIT)
        except BaseHomematicException as bhexc:
            _LOGGER.debug(
                "init_base_data_points: Failed to init cache for channel0 %s, %s [%s]",
                self._device.model,
                self._device.address,
                extract_exc_args(exc=bhexc),
            )

    async def init_readable_events(self) -> None:
        """Load data by get_value."""
        try:
            for event in self._get_readable_events():
                await event.load_data_point_value(call_source=CallSource.HM_INIT)
        except BaseHomematicException as bhexc:
            _LOGGER.debug(
                "init_base_events: Failed to init cache for channel0 %s, %s [%s]",
                self._device.model,
                self._device.address,
                extract_exc_args(exc=bhexc),
            )

    def _add_entry_to_device_cache(self, *, dpk: DataPointKey, value: Any) -> None:
        """Add value to cache."""
        # write value to cache even if an exception has occurred
        # to avoid repetitive calls to the backend within max_age
        self._device_cache[dpk] = CacheEntry(value=value, refresh_at=datetime.now())

    def _get_base_data_points(self) -> set[GenericDataPointProtocolAny]:
        """Get data points of channel 0 and master."""
        return {
            dp
            for dp in self._device.generic_data_points
            if (
                dp.channel.no == 0
                and dp.paramset_key == ParamsetKey.VALUES
                and dp.parameter in RELEVANT_INIT_PARAMETERS
            )
            or dp.paramset_key == ParamsetKey.MASTER
        }

    def _get_readable_events(self) -> set[GenericEventProtocolAny]:
        """Get readable events."""
        return {event for event in self._device.generic_events if event.is_readable}

    def _get_value_from_cache(
        self,
        *,
        dpk: DataPointKey,
    ) -> Any:
        """Load data from store."""
        # Try to get data from central cache
        if (
            dpk.paramset_key == ParamsetKey.VALUES
            and (
                global_value := self._device.data_cache_provider.get_data(
                    interface=self._device.interface,
                    channel_address=dpk.channel_address,
                    parameter=dpk.parameter,
                )
            )
            != NO_CACHE_ENTRY
        ):
            return global_value

        if (cache_entry := self._device_cache.get(dpk, CacheEntry.empty())) and cache_entry.is_valid:
            return cache_entry.value
        return NO_CACHE_ENTRY

    async def _get_values_for_cache(self, *, dpk: DataPointKey) -> dict[str, Any]:
        """Return a value from the backend to store in cache."""
        if not self._device.available:
            _LOGGER.debug(
                "GET_VALUES_FOR_CACHE failed: device %s (%s) is not available", self._device.name, self._device.address
            )
            return {}
        if dpk.paramset_key == ParamsetKey.VALUES:
            # For some interfaces a per-parameter getValue during init cannot return
            # trustworthy device-fresh data (only a CCU-internal placeholder that would be
            # marked valid), or is actively harmful. The bulk fetch (ReGa /
            # get_all_device_data) plus later events are the reliable sources, so the
            # per-parameter getValue fallback is replaced by a refresh of the bulk
            # snapshot; if that has no value either, the data point keeps its (unset)
            # state until a real value arrives via event. See
            # INTERFACES_SKIPPING_INIT_GETVALUE_FALLBACK for the per-interface rationale
            # (VirtualDevices/BidCos-RF placeholders #3228/#3260; CUxD/CCU-Jack JSON-RPC
            # session flood).
            if self._device.interface in INTERFACES_SKIPPING_INIT_GETVALUE_FALLBACK:
                # The bulk snapshot is taken during start_clients() and expires after
                # MAX_CACHE_AGE, long before Home Assistant adds its entities. Refresh it
                # instead of giving up: without the getValue fallback, a data point that
                # never emits an event on its own (a cover's LEVEL, a switch's STATE)
                # would otherwise stay unset until the device is operated manually
                # (#3398).
                data_cache_provider = self._device.data_cache_provider
                if (
                    await data_cache_provider.refresh_if_expired(interface=self._device.interface)
                    and (
                        cached_value := data_cache_provider.get_data(
                            interface=self._device.interface,
                            channel_address=dpk.channel_address,
                            parameter=dpk.parameter,
                        )
                    )
                    != NO_CACHE_ENTRY
                ):
                    return {dpk.parameter: cached_value}
                return {dpk.parameter: self._NO_VALUE_CACHE_ENTRY}
            return {
                dpk.parameter: await self._device.client.get_value(
                    channel_address=dpk.channel_address,
                    paramset_key=dpk.paramset_key,
                    parameter=dpk.parameter,
                    call_source=CallSource.HM_INIT,
                )
            }
        return await self._device.client.get_paramset(
            channel_address=dpk.channel_address, paramset_key=dpk.paramset_key, call_source=CallSource.HM_INIT
        )


class _DefinitionExporter:
    """
    Export device and paramset descriptions for diagnostics.

    This internal utility class exports device definitions to JSON files for
    debugging and issue reporting. Only the fields in ``_EXPORT_FIELDS`` are exported, and
    every address in them is replaced by a random one, one-to-one within an export.

    Internal use only
    -----------------
    Used exclusively by ``Device.export_device_definition()``. Not accessible
    from external code.

    Output files
    ------------
    ``{storage_dir}/{model}.zip`` with

    - ``device_descriptions/{model}.json`` - Device descriptions
    - ``paramset_descriptions/{model}.json`` - Paramset descriptions

    Characters of the model that are not safe in a file name are replaced.
    """

    # Fields of DeviceDescription without INTERFACE (address of the gateway) and RF_ADDRESS.
    # Fields unknown to the library are not exported, because they can hold an address as well.
    _EXPORT_FIELDS: Final = frozenset(DeviceDescription.__annotations__) - {"INTERFACE", "RF_ADDRESS"}
    _ADDRESS_FIELDS: Final = frozenset({"ADDRESS", "CHILDREN", "GROUP", "PARENT", "TEAM", "TEAM_CHANNELS"})

    __slots__ = (
        "_address_randomizer",
        "_client",
        "_device_address",
        "_device_description_provider",
        "_interface_id",
        "_storage_directory",
        "_task_scheduler",
    )

    def __init__(self, *, device: DeviceProtocol) -> None:
        """Initialize the device exporter."""
        self._client: Final = device.client
        self._device_description_provider: Final = device.device_description_provider
        self._task_scheduler: Final = device.task_scheduler
        self._storage_directory: Final = device.config_provider.config.storage_directory
        self._interface_id: Final = device.interface_id
        self._device_address: Final = device.address
        self._address_randomizer: Final = AddressRandomizer(prefix="VCU")

    @inspector(scope=ServiceScope.INTERNAL)
    async def export_data(self) -> None:
        """Export device and paramset descriptions as a single ZIP file."""
        device_descriptions: Mapping[str, DeviceDescription] = (
            self._device_description_provider.get_device_with_channels(
                interface_id=self._interface_id, device_address=self._device_address
            )
        )
        paramset_descriptions: dict[
            str, dict[ParamsetKey, dict[str, ParameterData]]
        ] = await self._client.get_all_paramset_descriptions(device_descriptions=tuple(device_descriptions.values()))
        model = create_safe_file_name(name=device_descriptions[self._device_address]["TYPE"])

        # anonymize device_descriptions (list format of godevccu's device_descriptions files)
        anonymize_device_descriptions = [
            self._anonymize_device_description(device_description=device_description)
            for device_description in device_descriptions.values()
        ]

        # anonymize paramset_descriptions
        anonymize_paramset_descriptions: dict[str, dict[ParamsetKey, dict[str, ParameterData]]] = {}
        for address, paramset_description in paramset_descriptions.items():
            anonymize_paramset_descriptions[self._address_randomizer.replace(address=address)] = paramset_description

        # Write single ZIP file with subdirectories
        if self._task_scheduler:
            await self._task_scheduler.async_add_executor_job(
                partial(
                    self._write_export_zip,
                    model=model,
                    device_descriptions=anonymize_device_descriptions,
                    paramset_descriptions=anonymize_paramset_descriptions,
                ),
                name="export-device-definition",
            )
        else:
            await asyncio.to_thread(
                self._write_export_zip,
                model=model,
                device_descriptions=anonymize_device_descriptions,
                paramset_descriptions=anonymize_paramset_descriptions,
            )

    def _anonymize_device_description(self, *, device_description: DeviceDescription) -> DeviceDescription:
        """Return the exported fields of a device description with all addresses replaced."""
        result: dict[str, Any] = {}
        for key, value in device_description.items():
            if key not in self._EXPORT_FIELDS:
                continue
            if key in self._ADDRESS_FIELDS:
                if isinstance(value, str):
                    result[key] = self._address_randomizer.replace(address=value)
                elif isinstance(value, (list, tuple)):
                    result[key] = [self._address_randomizer.replace(address=address) for address in value]
                else:
                    result[key] = None
            else:
                result[key] = value
        return cast(DeviceDescription, result)

    def _write_export_zip(
        self,
        *,
        model: str,
        device_descriptions: list[DeviceDescription],
        paramset_descriptions: dict[str, dict[ParamsetKey, dict[str, ParameterData]]],
    ) -> None:
        """Write export data to a ZIP file with subdirectories."""
        # Ensure directory exists
        Path(self._storage_directory).mkdir(mode=0o700, exist_ok=True, parents=True)

        # Serialize JSON with formatting
        opts = compat.OPT_INDENT_2 | compat.OPT_NON_STR_KEYS
        device_json = compat.dumps(obj=device_descriptions, option=opts)
        paramset_json = compat.dumps(obj=paramset_descriptions, option=opts)

        def write(file: BinaryIO) -> None:
            """Write the ZIP with subdirectories."""
            with zipfile.ZipFile(file, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.writestr(f"{DEVICE_DESCRIPTIONS_ZIP_DIR}/{model}.json", device_json)
                zf.writestr(f"{PARAMSET_DESCRIPTIONS_ZIP_DIR}/{model}.json", paramset_json)

        write_file_atomic(path=Path(self._storage_directory) / f"{model}.zip", write_func=write)
