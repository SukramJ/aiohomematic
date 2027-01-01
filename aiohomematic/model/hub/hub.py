# SPDX-License-Identifier: MIT
# Copyright (c) 2021-2026
"""
Hub orchestration for AioHomematic.

This module provides the Hub class that orchestrates scanning and synchronization
of hub-level data points representing backend state (programs, system variables,
install mode, metrics, inbox, and system updates).

Public API
----------
- Hub: Main orchestrator for hub-level data point lifecycle.
- ProgramDpType: Named tuple grouping button and switch for a program.
- MetricsDpType: Named tuple grouping system health, latency, and event age sensors.

Key responsibilities
--------------------
- Fetch and synchronize programs from CCU backend
- Fetch and synchronize system variables with type-appropriate data points
- Manage install mode data points per interface
- Create and refresh metrics sensors (system health, connection latency, event age)
- Track inbox devices pending adoption
- Monitor system update availability (OpenCCU)

Data flow
---------
1. Hub.fetch_*_data methods retrieve data from the primary client
2. Existing data points are updated or new ones created as needed
3. Removed items are cleaned up from the data point manager
4. HUB_REFRESHED events notify consumers of new data points

Concurrency
-----------
Fetch operations are protected by semaphores to prevent concurrent updates
of the same data category.
"""

import asyncio
from collections.abc import Callable, Collection, Mapping, Set as AbstractSet
from datetime import datetime
import logging
from time import monotonic
from typing import Final, NamedTuple

from aiohomematic.central.events.types import ClientStateChangedEvent
from aiohomematic.const import (
    HUB_CATEGORIES,
    Backend,
    DataPointCategory,
    HubValueType,
    InstallModeData,
    Interface,
    ProgramData,
    ServiceScope,
    SystemEventType,
    SystemVariableData,
    SysvarValueChange,
)
from aiohomematic.decorators import inspector
from aiohomematic.interfaces.central import (
    CentralInfoProtocol,
    ChannelLookupProtocol,
    ConfigProviderProtocol,
    EventBusProviderProtocol,
    EventPublisherProtocol,
    HealthTrackerProtocol,
    HubDataFetcherProtocol,
    HubDataPointManagerProtocol,
    MetricsProviderProtocol,
)
from aiohomematic.interfaces.client import ClientProviderProtocol, PrimaryClientProviderProtocol
from aiohomematic.interfaces.model import GenericHubDataPointProtocol, HubProtocol
from aiohomematic.interfaces.operations import (
    ParameterVisibilityProviderProtocol,
    ParamsetDescriptionProviderProtocol,
    TaskSchedulerProtocol,
)
from aiohomematic.model.hub.alarm_messages import HmAlarmMessagesSensor
from aiohomematic.model.hub.binary_sensor import SysvarDpBinarySensor
from aiohomematic.model.hub.button import ProgramDpButton
from aiohomematic.model.hub.connectivity import HmInterfaceConnectivitySensor
from aiohomematic.model.hub.data_point import GenericProgramDataPoint, GenericSysvarDataPoint
from aiohomematic.model.hub.inbox import HmInboxSensor
from aiohomematic.model.hub.install_mode import InstallModeDpButton, InstallModeDpSensor, InstallModeDpType
from aiohomematic.model.hub.metrics import HmConnectionLatencySensor, HmLastEventAgeSensor, HmSystemHealthSensor
from aiohomematic.model.hub.number import SysvarDpNumber
from aiohomematic.model.hub.select import SysvarDpSelect
from aiohomematic.model.hub.sensor import SysvarDpSensor
from aiohomematic.model.hub.service_messages import HmServiceMessagesSensor
from aiohomematic.model.hub.switch import ProgramDpSwitch, SysvarDpSwitch
from aiohomematic.model.hub.text import SysvarDpText
from aiohomematic.model.hub.update import HmUpdate
from aiohomematic.property_decorators import DelegatedProperty

_LOGGER: Final = logging.getLogger(__name__)

_EXCLUDED: Final = [
    "OldVal",
    "pcCCUID",
]


class ProgramDpType(NamedTuple):
    """Key for data points."""

    pid: str
    button: ProgramDpButton
    switch: ProgramDpSwitch


class MetricsDpType(NamedTuple):
    """Container for metrics hub sensors."""

    system_health: HmSystemHealthSensor
    connection_latency: HmConnectionLatencySensor
    last_event_age: HmLastEventAgeSensor


class ConnectivityDpType(NamedTuple):
    """Container for interface connectivity sensors."""

    interface_id: str
    interface: Interface
    sensor: HmInterfaceConnectivitySensor


class Hub(HubProtocol):
    """The Homematic hub."""

    __slots__ = (
        "_alarm_messages_dp",
        "_central_info",
        "_channel_lookup",
        "_client_provider",
        "_config_provider",
        "_connectivity_dps",
        "_event_bus_provider",
        "_event_publisher",
        "_health_tracker",
        "_hub_data_fetcher",
        "_hub_data_point_manager",
        "_inbox_dp",
        "_install_mode_dps",
        "_is_connectivity_subscribed",
        "_metrics_dps",
        "_metrics_provider",
        "_parameter_visibility_provider",
        "_paramset_description_provider",
        "_primary_client_provider",
        "_sema_fetch_alarm_messages",
        "_sema_fetch_inbox",
        "_sema_fetch_programs",
        "_sema_fetch_service_messages",
        "_sema_fetch_sysvars",
        "_sema_fetch_update",
        "_service_messages_dp",
        "_sysvar_scan_generation",
        "_sysvar_value_change_applied_at",
        "_task_scheduler",
        "_unsubscribers",
        "_update_dp",
    )

    def __init__(
        self,
        *,
        config_provider: ConfigProviderProtocol,
        central_info: CentralInfoProtocol,
        client_provider: ClientProviderProtocol,
        hub_data_point_manager: HubDataPointManagerProtocol,
        primary_client_provider: PrimaryClientProviderProtocol,
        event_publisher: EventPublisherProtocol,
        event_bus_provider: EventBusProviderProtocol,
        task_scheduler: TaskSchedulerProtocol,
        paramset_description_provider: ParamsetDescriptionProviderProtocol,
        parameter_visibility_provider: ParameterVisibilityProviderProtocol,
        channel_lookup: ChannelLookupProtocol,
        hub_data_fetcher: HubDataFetcherProtocol,
        metrics_provider: MetricsProviderProtocol,
        health_tracker: HealthTrackerProtocol,
    ) -> None:
        """Initialize Homematic hub."""
        self._sema_fetch_sysvars: Final = asyncio.Semaphore()
        self._sema_fetch_programs: Final = asyncio.Semaphore()
        self._sema_fetch_update: Final = asyncio.Semaphore()
        self._sema_fetch_inbox: Final = asyncio.Semaphore()
        self._sema_fetch_service_messages: Final = asyncio.Semaphore()
        self._sema_fetch_alarm_messages: Final = asyncio.Semaphore()
        self._config_provider: Final = config_provider
        self._central_info: Final = central_info
        self._client_provider: Final = client_provider
        self._hub_data_point_manager: Final = hub_data_point_manager
        self._primary_client_provider: Final = primary_client_provider
        self._event_publisher: Final = event_publisher
        self._event_bus_provider: Final = event_bus_provider
        self._task_scheduler: Final = task_scheduler
        self._paramset_description_provider: Final = paramset_description_provider
        self._parameter_visibility_provider: Final = parameter_visibility_provider
        self._channel_lookup: Final = channel_lookup
        self._hub_data_fetcher: Final = hub_data_fetcher
        self._metrics_provider: Final = metrics_provider
        self._health_tracker: Final = health_tracker
        self._update_dp: HmUpdate | None = None
        self._inbox_dp: HmInboxSensor | None = None
        self._service_messages_dp: HmServiceMessagesSensor | None = None
        self._alarm_messages_dp: HmAlarmMessagesSensor | None = None
        self._install_mode_dps: dict[Interface, InstallModeDpType] = {}
        self._metrics_dps: MetricsDpType | None = None
        self._connectivity_dps: dict[str, ConnectivityDpType] = {}
        self._unsubscribers: list[Callable[[], None]] = []
        self._is_connectivity_subscribed: bool = False
        self._sysvar_scan_generation: int = 0
        # monotonic time of the last pushed value per sysvar id, so a slower scan does not overwrite it
        self._sysvar_value_change_applied_at: Final[dict[str, float]] = {}

    alarm_messages_dp: Final = DelegatedProperty[HmAlarmMessagesSensor | None](path="_alarm_messages_dp")
    connectivity_dps: Final = DelegatedProperty[Mapping[str, ConnectivityDpType]](path="_connectivity_dps")
    inbox_dp: Final = DelegatedProperty[HmInboxSensor | None](path="_inbox_dp")
    install_mode_dps: Final = DelegatedProperty[Mapping[Interface, InstallModeDpType]](path="_install_mode_dps")
    metrics_dps: Final = DelegatedProperty[MetricsDpType | None](path="_metrics_dps")
    service_messages_dp: Final = DelegatedProperty[HmServiceMessagesSensor | None](path="_service_messages_dp")
    sysvar_scan_generation: Final = DelegatedProperty[int](path="_sysvar_scan_generation")
    update_dp: Final = DelegatedProperty[HmUpdate | None](path="_update_dp")

    def apply_sysvar_value_changes(self, *, changes: tuple[SysvarValueChange, ...]) -> frozenset[str]:
        """Write pushed values to their data points; return the ids without a data point."""
        unknown: set[str] = set()
        write_at = datetime.now()
        applied_at = monotonic()
        for change in changes:
            if (dp := self._hub_data_point_manager.get_sysvar_data_point(vid=change.vid)) is None:
                unknown.add(change.vid)
                continue
            try:
                dp.write_value(value=change.value, write_at=write_at)
            except (TypeError, ValueError) as exc:
                _LOGGER.debug("APPLY_SYSVAR_VALUE_CHANGES: %s not convertible: %s", change.vid, exc)
                continue
            self._sysvar_value_change_applied_at[change.vid] = applied_at
        return frozenset(unknown)

    def create_connectivity_dps(self) -> Mapping[str, ConnectivityDpType]:
        """
        Create connectivity binary sensors for all interfaces that have none yet.

        Returns a dict of ConnectivityDpType by interface_id.
        """
        for client in self._client_provider.clients:
            if client.interface_id in self._connectivity_dps:
                continue
            connectivity_dp = ConnectivityDpType(
                interface_id=client.interface_id,
                interface=client.interface,
                sensor=HmInterfaceConnectivitySensor(
                    interface_id=client.interface_id,
                    interface=client.interface,
                    health_tracker=self._health_tracker,
                    config_provider=self._config_provider,
                    central_info=self._central_info,
                    event_bus_provider=self._event_bus_provider,
                    event_publisher=self._event_publisher,
                    task_scheduler=self._task_scheduler,
                    paramset_description_provider=self._paramset_description_provider,
                    parameter_visibility_provider=self._parameter_visibility_provider,
                ),
            )
            self._connectivity_dps[client.interface_id] = connectivity_dp
            _LOGGER.debug(
                "CREATE_CONNECTIVITY_DPS: Created connectivity sensor for %s",
                client.interface_id,
            )

        return self._connectivity_dps

    def create_install_mode_dps(self) -> Mapping[Interface, InstallModeDpType]:
        """
        Create install mode data points for all supported interfaces that have none yet.

        Returns a dict of InstallModeDpType by Interface.
        """
        # Check which interfaces support install mode
        for interface in (Interface.BIDCOS_RF, Interface.HMIP_RF):
            if interface not in self._install_mode_dps and self._create_install_mode_dp_for_interface(
                interface=interface
            ):
                _LOGGER.debug(
                    "CREATE_INSTALL_MODE_DPS: Created install mode data points for %s",
                    interface,
                )

        return self._install_mode_dps

    def create_metrics_dps(self) -> MetricsDpType | None:
        """
        Create metrics hub sensors.

        Returns MetricsDpType containing all three metrics sensors.
        """
        if self._metrics_dps is not None:
            return self._metrics_dps

        self._metrics_dps = MetricsDpType(
            system_health=HmSystemHealthSensor(
                metrics_observer=self._metrics_provider.metrics,
                config_provider=self._config_provider,
                central_info=self._central_info,
                event_bus_provider=self._event_bus_provider,
                event_publisher=self._event_publisher,
                task_scheduler=self._task_scheduler,
                paramset_description_provider=self._paramset_description_provider,
                parameter_visibility_provider=self._parameter_visibility_provider,
            ),
            connection_latency=HmConnectionLatencySensor(
                metrics_observer=self._metrics_provider.metrics,
                config_provider=self._config_provider,
                central_info=self._central_info,
                event_bus_provider=self._event_bus_provider,
                event_publisher=self._event_publisher,
                task_scheduler=self._task_scheduler,
                paramset_description_provider=self._paramset_description_provider,
                parameter_visibility_provider=self._parameter_visibility_provider,
            ),
            last_event_age=HmLastEventAgeSensor(
                metrics_observer=self._metrics_provider.metrics,
                config_provider=self._config_provider,
                central_info=self._central_info,
                event_bus_provider=self._event_bus_provider,
                event_publisher=self._event_publisher,
                task_scheduler=self._task_scheduler,
                paramset_description_provider=self._paramset_description_provider,
                parameter_visibility_provider=self._parameter_visibility_provider,
            ),
        )

        _LOGGER.debug(
            "CREATE_METRICS_DPS: Created metrics hub sensors for %s",
            self._central_info.name,
        )

        return self._metrics_dps

    @inspector(re_raise=False, scope=ServiceScope.INTERNAL)
    async def fetch_alarm_messages_data(self, *, scheduled: bool) -> None:
        """Fetch alarm messages data for the hub."""
        if self._central_info.model is not Backend.CCU:
            return
        _LOGGER.debug(
            "FETCH_ALARM_MESSAGES_DATA: %s fetching of alarm messages for %s",
            "Scheduled" if scheduled else "Manual",
            self._central_info.name,
        )
        async with self._sema_fetch_alarm_messages:
            if self._central_info.available:
                await self._update_alarm_messages_data_point()

    def fetch_connectivity_data(self, *, scheduled: bool) -> None:
        """
        Refresh connectivity binary sensors with current values.

        This is a synchronous method as connectivity is read directly from the
        HealthTracker without backend calls.
        """
        if not self._connectivity_dps:
            return
        _LOGGER.debug(
            "FETCH_CONNECTIVITY_DATA: %s refreshing of connectivity for %s",
            "Scheduled" if scheduled else "Manual",
            self._central_info.name,
        )
        write_at = datetime.now()
        for connectivity_dp in self._connectivity_dps.values():
            connectivity_dp.sensor.refresh(write_at=write_at)

    @inspector(re_raise=False, scope=ServiceScope.INTERNAL)
    async def fetch_inbox_data(self, *, scheduled: bool) -> None:
        """Fetch inbox data for the hub."""
        if self._central_info.model is not Backend.CCU:
            return
        _LOGGER.debug(
            "FETCH_INBOX_DATA: %s fetching of inbox for %s",
            "Scheduled" if scheduled else "Manual",
            self._central_info.name,
        )
        async with self._sema_fetch_inbox:
            if self._central_info.available:
                await self._update_inbox_data_point()

    @inspector(re_raise=False, scope=ServiceScope.INTERNAL)
    async def fetch_install_mode_data(self, *, scheduled: bool) -> None:
        """Fetch install mode data from the backend for all interfaces."""
        if not self._install_mode_dps:
            return
        _LOGGER.debug(
            "FETCH_INSTALL_MODE_DATA: %s fetching of install mode for %s",
            "Scheduled" if scheduled else "Manual",
            self._central_info.name,
        )
        # Fetch install mode for each interface using the appropriate client
        for interface, install_mode_dp in self._install_mode_dps.items():
            try:
                client = self._client_provider.get_client(interface=interface)
                remaining_seconds = await client.get_install_mode()
                install_mode_dp.sensor.sync_from_backend(remaining_seconds=remaining_seconds)
            except Exception:  # noqa: BLE001 - per-interface fetch; failure must not abort hub refresh
                _LOGGER.debug(
                    "FETCH_INSTALL_MODE_DATA: No client available for interface %s",
                    interface,
                )

    def fetch_metrics_data(self, *, scheduled: bool) -> None:
        """
        Refresh metrics hub sensors with current values.

        This is a synchronous method as metrics are read directly from the
        MetricsObserver without backend calls.
        """
        if self._metrics_dps is None:
            return
        _LOGGER.debug(
            "FETCH_METRICS_DATA: %s refreshing of metrics for %s",
            "Scheduled" if scheduled else "Manual",
            self._central_info.name,
        )
        write_at = datetime.now()
        self._metrics_dps.system_health.refresh(write_at=write_at)
        self._metrics_dps.connection_latency.refresh(write_at=write_at)
        self._metrics_dps.last_event_age.refresh(write_at=write_at)

    @inspector(re_raise=False)
    async def fetch_program_data(self, *, scheduled: bool) -> None:
        """Fetch program data for the hub."""
        if self._config_provider.config.enable_program_scan:
            _LOGGER.debug(
                "FETCH_PROGRAM_DATA: %s fetching of programs for %s",
                "Scheduled" if scheduled else "Manual",
                self._central_info.name,
            )
            async with self._sema_fetch_programs:
                # Check primary client availability instead of central availability
                # to allow hub operations when secondary clients (e.g., CUxD) fail
                if (client := self._primary_client_provider.primary_client) and client.available:
                    await self._update_program_data_points()

    @inspector(re_raise=False, scope=ServiceScope.INTERNAL)
    async def fetch_service_messages_data(self, *, scheduled: bool) -> None:
        """Fetch service messages data for the hub."""
        if self._central_info.model is not Backend.CCU:
            return
        _LOGGER.debug(
            "FETCH_SERVICE_MESSAGES_DATA: %s fetching of service messages for %s",
            "Scheduled" if scheduled else "Manual",
            self._central_info.name,
        )
        async with self._sema_fetch_service_messages:
            if self._central_info.available:
                await self._update_service_messages_data_point()

    @inspector(re_raise=False, scope=ServiceScope.INTERNAL)
    async def fetch_system_update_data(self, *, scheduled: bool) -> None:
        """Fetch system update data for the hub."""
        if self._central_info.model is not Backend.CCU:
            return
        _LOGGER.debug(
            "FETCH_SYSTEM_UPDATE_DATA: %s fetching of system update info for %s",
            "Scheduled" if scheduled else "Manual",
            self._central_info.name,
        )
        async with self._sema_fetch_update:
            if self._central_info.available:
                await self._update_system_update_data_point()

    @inspector(re_raise=False)
    async def fetch_sysvar_data(self, *, scheduled: bool) -> None:
        """Fetch sysvar data for the hub."""
        if self._config_provider.config.enable_sysvar_scan:
            _LOGGER.debug(
                "FETCH_SYSVAR_DATA: %s fetching of system variables for %s",
                "Scheduled" if scheduled else "Manual",
                self._central_info.name,
            )
            async with self._sema_fetch_sysvars:
                # Check primary client availability instead of central availability
                # to allow hub operations when secondary clients (e.g., CUxD) fail
                if (client := self._primary_client_provider.primary_client) and client.available:
                    await self._update_sysvar_data_points()

    def init_connectivity(self) -> Mapping[str, ConnectivityDpType]:
        """
        Initialize connectivity binary sensors.

        Creates sensors, fetches initial values, subscribes to client state events,
        and publishes refresh event.
        Returns dict of ConnectivityDpType by interface_id.
        """
        if not (connectivity_dps := self.create_connectivity_dps()):
            return {}

        # Subscribe to client state changes for reactive updates
        if not self._is_connectivity_subscribed:
            self._is_connectivity_subscribed = True
            self._unsubscribers.append(
                self._event_bus_provider.event_bus.subscribe(
                    event_type=ClientStateChangedEvent,
                    event_key=None,  # Subscribe to all interfaces
                    handler=self._on_client_state_changed,
                )
            )

        # Fetch initial values
        self.fetch_connectivity_data(scheduled=False)

        # Publish refresh event to notify consumers
        self.publish_connectivity_refreshed()

        return connectivity_dps

    async def init_install_mode(self) -> Mapping[Interface, InstallModeDpType]:
        """
        Initialize install mode data points for all supported interfaces.

        Creates data points, fetches initial state from backend, and publishes refresh event.
        Returns a dict of InstallModeDpType by Interface.
        """
        if not (install_mode_dps := self.create_install_mode_dps()):
            return {}

        # Fetch initial state from backend
        await self.fetch_install_mode_data(scheduled=False)

        # Publish refresh event to notify consumers
        self.publish_install_mode_refreshed()

        return install_mode_dps

    def init_metrics(self) -> MetricsDpType | None:
        """
        Initialize metrics hub sensors.

        Creates sensors, fetches initial values, and publishes refresh event.
        Returns MetricsDpType or None if creation failed.
        """
        if not (metrics_dps := self.create_metrics_dps()):
            return None

        # Fetch initial values
        self.fetch_metrics_data(scheduled=False)

        # Publish refresh event to notify consumers
        self.publish_metrics_refreshed()

        return metrics_dps

    def publish_connectivity_refreshed(self) -> None:
        """Publish HUB_REFRESHED event for connectivity binary sensors."""
        if not self._connectivity_dps:
            return
        data_points: list[GenericHubDataPointProtocol] = [
            connectivity_dp.sensor for connectivity_dp in self._connectivity_dps.values()
        ]
        self._event_publisher.publish_system_event(
            system_event=SystemEventType.HUB_REFRESHED,
            new_data_points=_get_new_hub_data_points(data_points=data_points),
        )

    def publish_install_mode_refreshed(self) -> None:
        """Publish HUB_REFRESHED event for install mode data points."""
        if not self._install_mode_dps:
            return
        data_points: list[GenericHubDataPointProtocol] = []
        for install_mode_dp in self._install_mode_dps.values():
            data_points.append(install_mode_dp.button)
            data_points.append(install_mode_dp.sensor)

        self._event_publisher.publish_system_event(
            system_event=SystemEventType.HUB_REFRESHED,
            new_data_points=_get_new_hub_data_points(data_points=data_points),
        )

    def publish_metrics_refreshed(self) -> None:
        """Publish HUB_REFRESHED event for metrics hub sensors."""
        if self._metrics_dps is None:
            return
        data_points: list[GenericHubDataPointProtocol] = [
            self._metrics_dps.system_health,
            self._metrics_dps.connection_latency,
            self._metrics_dps.last_event_age,
        ]
        self._event_publisher.publish_system_event(
            system_event=SystemEventType.HUB_REFRESHED,
            new_data_points=_get_new_hub_data_points(data_points=data_points),
        )

    def _create_install_mode_dp_for_interface(self, *, interface: Interface) -> InstallModeDpType | None:
        """Create install mode data points for a specific interface."""
        if interface in self._install_mode_dps:
            return self._install_mode_dps[interface]

        # Check if a client exists for this specific interface and supports install mode
        client = next(
            (c for c in self._client_provider.clients if c.interface == interface and c.capabilities.install_mode),
            None,
        )
        if not client:
            return None

        # Create interface-specific parameter names (used for unique_id generation)
        # The unique_id will be: install_mode_<suffix> where INSTALL_MODE_ADDRESS is the base
        interface_suffix = "hmip" if interface == Interface.HMIP_RF else "bidcos"
        sensor_parameter = interface_suffix
        button_parameter = f"{interface_suffix}_button"

        sensor = InstallModeDpSensor(
            data=InstallModeData(name=sensor_parameter, interface=interface),
            central_info=self._central_info,
            channel_lookup=self._channel_lookup,
            client_provider=self._client_provider,
            config_provider=self._config_provider,
            event_bus_provider=self._event_bus_provider,
            event_publisher=self._event_publisher,
            parameter_visibility_provider=self._parameter_visibility_provider,
            paramset_description_provider=self._paramset_description_provider,
            task_scheduler=self._task_scheduler,
        )
        button = InstallModeDpButton(
            sensor=sensor,
            data=InstallModeData(name=button_parameter, interface=interface),
            central_info=self._central_info,
            channel_lookup=self._channel_lookup,
            client_provider=self._client_provider,
            config_provider=self._config_provider,
            event_bus_provider=self._event_bus_provider,
            event_publisher=self._event_publisher,
            parameter_visibility_provider=self._parameter_visibility_provider,
            paramset_description_provider=self._paramset_description_provider,
            task_scheduler=self._task_scheduler,
        )

        install_mode_dp = InstallModeDpType(button=button, sensor=sensor)
        self._install_mode_dps[interface] = install_mode_dp
        return install_mode_dp

    def _create_program_dp(self, *, data: ProgramData) -> ProgramDpType:
        """Create program as data_point."""
        program_dp = ProgramDpType(
            pid=data.pid,
            button=ProgramDpButton(
                config_provider=self._config_provider,
                central_info=self._central_info,
                event_bus_provider=self._event_bus_provider,
                event_publisher=self._event_publisher,
                task_scheduler=self._task_scheduler,
                paramset_description_provider=self._paramset_description_provider,
                parameter_visibility_provider=self._parameter_visibility_provider,
                channel_lookup=self._channel_lookup,
                primary_client_provider=self._primary_client_provider,
                hub_data_fetcher=self._hub_data_fetcher,
                data=data,
            ),
            switch=ProgramDpSwitch(
                config_provider=self._config_provider,
                central_info=self._central_info,
                event_bus_provider=self._event_bus_provider,
                event_publisher=self._event_publisher,
                task_scheduler=self._task_scheduler,
                paramset_description_provider=self._paramset_description_provider,
                parameter_visibility_provider=self._parameter_visibility_provider,
                channel_lookup=self._channel_lookup,
                primary_client_provider=self._primary_client_provider,
                hub_data_fetcher=self._hub_data_fetcher,
                data=data,
            ),
        )
        self._hub_data_point_manager.add_program_data_point(program_dp=program_dp)
        return program_dp

    def _create_system_variable(self, *, data: SystemVariableData) -> GenericSysvarDataPoint:
        """Create system variable as data_point."""
        sysvar_dp = self._create_sysvar_data_point(data=data)
        self._hub_data_point_manager.add_sysvar_data_point(sysvar_data_point=sysvar_dp)
        return sysvar_dp

    def _create_sysvar_data_point(self, *, data: SystemVariableData) -> GenericSysvarDataPoint:
        """Create sysvar data_point."""
        data_type = data.data_type
        extended_sysvar = data.extended_sysvar
        # Common protocol interfaces for all sysvar data points
        protocols = {
            "config_provider": self._config_provider,
            "central_info": self._central_info,
            "event_bus_provider": self._event_bus_provider,
            "event_publisher": self._event_publisher,
            "task_scheduler": self._task_scheduler,
            "paramset_description_provider": self._paramset_description_provider,
            "parameter_visibility_provider": self._parameter_visibility_provider,
            "channel_lookup": self._channel_lookup,
            "primary_client_provider": self._primary_client_provider,
            "data": data,
        }
        if data_type:
            if data_type in (HubValueType.ALARM, HubValueType.LOGIC):
                if extended_sysvar:
                    return SysvarDpSwitch(**protocols)  # type: ignore[arg-type]
                return SysvarDpBinarySensor(**protocols)  # type: ignore[arg-type]
            if data_type == HubValueType.LIST and extended_sysvar:
                return SysvarDpSelect(**protocols)  # type: ignore[arg-type]
            if data_type in (HubValueType.FLOAT, HubValueType.INTEGER) and extended_sysvar:
                return SysvarDpNumber(**protocols)  # type: ignore[arg-type]
            if data_type == HubValueType.STRING and extended_sysvar:
                return SysvarDpText(**protocols)  # type: ignore[arg-type]

        return SysvarDpSensor(**protocols)  # type: ignore[arg-type]

    def _identify_missing_program_ids(self, *, programs: tuple[ProgramData, ...]) -> set[str]:
        """Identify missing programs."""
        program_ids = {program.pid for program in programs}
        return {dp.pid for dp in self._hub_data_point_manager.program_data_points if dp.pid not in program_ids}

    def _identify_missing_variable_ids(self, *, variables: tuple[SystemVariableData, ...]) -> set[str]:
        """Identify missing variables."""
        variable_ids: dict[str, bool] = {x.vid: x.extended_sysvar for x in variables}
        missing_variable_ids: list[str] = []
        for dp in self._hub_data_point_manager.sysvar_data_points:
            if dp.data_type == HubValueType.STRING:
                continue
            if (vid := dp.vid) is not None and (
                vid not in variable_ids or (dp.is_extended is not variable_ids.get(vid))
            ):
                missing_variable_ids.append(vid)
        return set(missing_variable_ids)

    async def _on_client_state_changed(self, *, event: ClientStateChangedEvent) -> None:
        """Handle client state change event for reactive connectivity updates."""
        if not self._connectivity_dps:
            return

        # Find the connectivity sensor for this interface
        if (connectivity_dp := self._connectivity_dps.get(event.interface_id)) is None:
            return

        # Refresh the sensor to reflect the new state
        connectivity_dp.sensor.refresh(write_at=event.timestamp)
        _LOGGER.debug(
            "ON_CLIENT_STATE_CHANGED: Updated connectivity sensor for %s (%s -> %s)",
            event.interface_id,
            event.old_state.name,
            event.new_state.name,
        )

    def _remove_program_data_point(self, *, ids: set[str]) -> None:
        """Remove sysvar data_point from hub."""
        for pid in ids:
            self._hub_data_point_manager.remove_program_button(pid=pid)

    def _remove_sysvar_data_point(self, *, del_data_point_ids: set[str]) -> None:
        """Remove sysvar data_point from hub."""
        for vid in del_data_point_ids:
            self._hub_data_point_manager.remove_sysvar_data_point(vid=vid)

    async def _update_alarm_messages_data_point(self) -> None:
        """Retrieve alarm messages and update the data point."""
        if not (client := self._primary_client_provider.primary_client):
            return

        alarms = await client.get_alarm_messages()
        is_new = False

        if self._alarm_messages_dp is None:
            self._alarm_messages_dp = HmAlarmMessagesSensor(
                config_provider=self._config_provider,
                central_info=self._central_info,
                event_bus_provider=self._event_bus_provider,
                event_publisher=self._event_publisher,
                task_scheduler=self._task_scheduler,
                paramset_description_provider=self._paramset_description_provider,
                parameter_visibility_provider=self._parameter_visibility_provider,
            )
            is_new = True

        self._alarm_messages_dp.update_data(alarms=alarms, write_at=datetime.now())

        if is_new:
            self._event_publisher.publish_system_event(
                system_event=SystemEventType.HUB_REFRESHED,
                new_data_points=_get_new_hub_data_points(data_points=[self._alarm_messages_dp]),
            )

    async def _update_inbox_data_point(self) -> None:
        """Retrieve inbox devices and update the data point."""
        if not (client := self._primary_client_provider.primary_client):
            return

        devices = await client.get_inbox_devices()
        is_new = False

        if self._inbox_dp is None:
            self._inbox_dp = HmInboxSensor(
                config_provider=self._config_provider,
                central_info=self._central_info,
                event_bus_provider=self._event_bus_provider,
                event_publisher=self._event_publisher,
                task_scheduler=self._task_scheduler,
                paramset_description_provider=self._paramset_description_provider,
                parameter_visibility_provider=self._parameter_visibility_provider,
            )
            is_new = True

        self._inbox_dp.update_data(devices=devices, write_at=datetime.now())

        if is_new:
            self._event_publisher.publish_system_event(
                system_event=SystemEventType.HUB_REFRESHED,
                new_data_points=_get_new_hub_data_points(data_points=[self._inbox_dp]),
            )

    async def _update_program_data_points(self) -> None:
        """Retrieve all program data and update program values."""
        if not (client := self._primary_client_provider.primary_client):
            return
        if not (programs := await client.get_all_programs(markers=self._config_provider.config.program_markers)):
            _LOGGER.debug("UPDATE_PROGRAM_DATA_POINTS: Unable to retrieve programs for %s", self._central_info.name)
            return

        _LOGGER.debug(
            "UPDATE_PROGRAM_DATA_POINTS: %i programs received for %s",
            len(programs),
            self._central_info.name,
        )

        if missing_program_ids := self._identify_missing_program_ids(programs=programs):
            self._remove_program_data_point(ids=missing_program_ids)

        new_programs: list[GenericProgramDataPoint] = []

        for program_data in programs:
            if program_dp := self._hub_data_point_manager.get_program_data_point(pid=program_data.pid):
                program_dp.button.update_data(data=program_data)
                program_dp.switch.update_data(data=program_data)
            else:
                program_dp = self._create_program_dp(data=program_data)
                new_programs.append(program_dp.button)
                new_programs.append(program_dp.switch)

        if new_programs:
            self._event_publisher.publish_system_event(
                system_event=SystemEventType.HUB_REFRESHED,
                new_data_points=_get_new_hub_data_points(data_points=new_programs),
            )

    async def _update_service_messages_data_point(self) -> None:
        """Retrieve service messages and update the data point."""
        if not (client := self._primary_client_provider.primary_client):
            return

        messages = await client.get_service_messages()
        is_new = False

        if self._service_messages_dp is None:
            self._service_messages_dp = HmServiceMessagesSensor(
                config_provider=self._config_provider,
                central_info=self._central_info,
                event_bus_provider=self._event_bus_provider,
                event_publisher=self._event_publisher,
                task_scheduler=self._task_scheduler,
                paramset_description_provider=self._paramset_description_provider,
                parameter_visibility_provider=self._parameter_visibility_provider,
            )
            is_new = True

        self._service_messages_dp.update_data(messages=messages, write_at=datetime.now())

        if is_new:
            self._event_publisher.publish_system_event(
                system_event=SystemEventType.HUB_REFRESHED,
                new_data_points=_get_new_hub_data_points(data_points=[self._service_messages_dp]),
            )

    async def _update_system_update_data_point(self) -> None:
        """
        Retrieve system update info and update the data point.

        Only supported on OpenCCU.
        """
        if not (client := self._primary_client_provider.primary_client):
            return

        # Only supported on standalone OpenCCU (not HA-App)
        if not client.system_information.has_system_update:
            return

        if (update_data := await client.get_system_update_info()) is None:
            _LOGGER.debug(
                "UPDATE_SYSTEM_UPDATE_DATA_POINT: Unable to retrieve system update info for %s",
                self._central_info.name,
            )
            return

        is_new = False

        if self._update_dp is None:
            self._update_dp = HmUpdate(
                config_provider=self._config_provider,
                central_info=self._central_info,
                event_bus_provider=self._event_bus_provider,
                event_publisher=self._event_publisher,
                task_scheduler=self._task_scheduler,
                paramset_description_provider=self._paramset_description_provider,
                parameter_visibility_provider=self._parameter_visibility_provider,
                primary_client_provider=self._primary_client_provider,
            )
            is_new = True

        self._update_dp.update_data(data=update_data, write_at=datetime.now())

        if is_new:
            self._event_publisher.publish_system_event(
                system_event=SystemEventType.HUB_REFRESHED,
                new_data_points=_get_new_hub_data_points(data_points=[self._update_dp]),
            )

    async def _update_sysvar_data_points(self) -> None:
        """Retrieve all variable data and update hmvariable values."""
        scan_started_at = monotonic()
        if not (client := self._primary_client_provider.primary_client):
            return
        if (
            variables := await client.get_all_system_variables(markers=self._config_provider.config.sysvar_markers)
        ) is None:
            _LOGGER.debug("UPDATE_SYSVAR_DATA_POINTS: Unable to retrieve sysvars for %s", self._central_info.name)
            return

        _LOGGER.debug(
            "UPDATE_SYSVAR_DATA_POINTS: %i sysvars received for %s",
            len(variables),
            self._central_info.name,
        )

        # remove some variables in case of CCU backend
        # - OldValue(s) are for internal calculations
        if self._central_info.model is Backend.CCU:
            variables = _clean_variables(variables=variables)

        if missing_variable_ids := self._identify_missing_variable_ids(variables=variables):
            self._remove_sysvar_data_point(del_data_point_ids=missing_variable_ids)
            for vid in missing_variable_ids:
                self._sysvar_value_change_applied_at.pop(vid, None)

        new_sysvars: list[GenericSysvarDataPoint] = []

        for sysvar in variables:
            if dp := self._hub_data_point_manager.get_sysvar_data_point(vid=sysvar.vid):
                # a value pushed after this scan was requested is newer than the scan's value
                if self._sysvar_value_change_applied_at.get(sysvar.vid, 0.0) <= scan_started_at:
                    dp.write_value(value=sysvar.value, write_at=datetime.now())
            else:
                new_sysvars.append(self._create_system_variable(data=sysvar))

        if new_sysvars:
            self._event_publisher.publish_system_event(
                system_event=SystemEventType.HUB_REFRESHED,
                new_data_points=_get_new_hub_data_points(data_points=new_sysvars),
            )
        self._sysvar_scan_generation += 1


def _is_excluded(*, variable: str, excludes: list[str]) -> bool:
    """Check if variable is excluded by exclude_list."""
    return any(marker in variable for marker in excludes)


def _clean_variables(*, variables: tuple[SystemVariableData, ...]) -> tuple[SystemVariableData, ...]:
    """Clean variables by removing excluded."""
    return tuple(sv for sv in variables if not _is_excluded(variable=sv.legacy_name, excludes=_EXCLUDED))


def _get_new_hub_data_points(
    *,
    data_points: Collection[GenericHubDataPointProtocol],
) -> Mapping[DataPointCategory, AbstractSet[GenericHubDataPointProtocol]]:
    """Return data points as category dict."""
    hub_data_points: dict[DataPointCategory, set[GenericHubDataPointProtocol]] = {}
    for hub_category in HUB_CATEGORIES:
        hub_data_points[hub_category] = set()

    for dp in data_points:
        if dp.is_registered is False:
            hub_data_points[dp.category].add(dp)

    return hub_data_points
