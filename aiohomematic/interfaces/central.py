# SPDX-License-Identifier: MIT
# Copyright (c) 2021-2026
"""
Central unit protocol interfaces.

This module defines protocol interfaces for CentralUnit operations,
allowing components to depend on central functionality without coupling
to the full CentralUnit implementation.
"""

from abc import abstractmethod
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, Protocol, Unpack, runtime_checkable

from aiohttp import ClientSession

from aiohomematic.const import (
    BackupData,
    CentralState,
    ClientState,
    DataPointCategory,
    DataPointType,
    DescriptionMarker,
    DeviceFirmwareState,
    DeviceTriggerEventType,
    EventData,
    FailureReason,
    Interface,
    Operations,
    OptionalSettings,
    ParameterData,
    ParamsetKey,
    ScheduleTimerConfig,
    SystemEventType,
    SystemInformation,
    SysvarValueChange,
    TimeoutConfig,
)
from aiohomematic.metrics._protocols import DeviceProviderForMetricsProtocol, HubDataPointManagerForMetricsProtocol

if TYPE_CHECKING:
    from aiohomematic.central.coordinators import (
        CacheCoordinator,
        ClientCoordinator,
        DeviceCoordinator,
        EventCoordinator,
        SystemEventArgs,
    )
    from aiohomematic.central.coordinators.configuration import (
        ConfigurableChannel,
        ConfigurableDevice,
        CopyParamsetResult,
        PutParamsetResult,
    )
    from aiohomematic.central.coordinators.link import DeviceLink, LinkableChannel
    from aiohomematic.central.events import EventBus
    from aiohomematic.central.feature_overview import FeatureOverview
    from aiohomematic.client import InterfaceConfig
    from aiohomematic.interfaces import (
        CallbackDataPointProtocol,
        ChannelEventGroupProtocol,
        ChannelProtocol,
        CustomDataPointProtocol,
        DeviceProtocol,
        GenericDataPointProtocolAny,
        GenericEventProtocolAny,
        GenericSysvarDataPointProtocol,
    )
    from aiohomematic.metrics import MetricsObserver
    from aiohomematic.model.hub import ProgramDpType
    from aiohomematic.store import StorageFactoryProtocol


@runtime_checkable
class CentralConfigProtocol(Protocol):
    """
    Protocol for CentralConfig interface.

    This protocol defines the configuration interface required by CentralUnit,
    enabling dependency inversion to eliminate circular imports between
    config.py and central_unit.py.

    Implemented by CentralConfig.
    """

    @property
    @abstractmethod
    def callback_host(self) -> str | None:
        """Return the callback host address."""

    @property
    @abstractmethod
    def callback_port_xml_rpc(self) -> int | None:
        """Return the callback port for XML-RPC."""

    @property
    @abstractmethod
    def central_id(self) -> str:
        """Return the central ID."""

    @property
    @abstractmethod
    def client_session(self) -> ClientSession | None:
        """Return the aiohttp client session."""

    @property
    @abstractmethod
    def connection_check_port(self) -> int:
        """Return the connection check port."""

    @property
    @abstractmethod
    def default_callback_port_xml_rpc(self) -> int:
        """Return the default callback port for XML-RPC."""

    @property
    @abstractmethod
    def delay_new_device_creation(self) -> bool:
        """Return if new device creation should be delayed."""

    @property
    @abstractmethod
    def enable_device_firmware_check(self) -> bool:
        """Return if device firmware check is enabled."""

    @property
    @abstractmethod
    def enable_program_scan(self) -> bool:
        """Return if program scanning is enabled."""

    @property
    @abstractmethod
    def enable_sysvar_scan(self) -> bool:
        """Return if system variable scanning is enabled."""

    @property
    @abstractmethod
    def enable_xml_rpc_server(self) -> bool:
        """Return if XML-RPC server should be enabled."""

    @property
    @abstractmethod
    def enabled_interface_configs(self) -> frozenset[InterfaceConfig]:
        """Return the enabled interface configurations."""

    @property
    @abstractmethod
    def host(self) -> str:
        """Return the host address."""

    @property
    @abstractmethod
    def ignore_custom_device_definition_models(self) -> frozenset[str]:
        """Return the set of device models to ignore for custom definitions."""

    @property
    @abstractmethod
    def interfaces_requiring_periodic_refresh(self) -> frozenset[Interface]:
        """Return the set of interfaces requiring periodic refresh."""

    @property
    @abstractmethod
    def json_port(self) -> int | None:
        """Return the JSON-RPC port."""

    @property
    @abstractmethod
    def listen_ip_addr(self) -> str | None:
        """Return the listen IP address."""

    @property
    @abstractmethod
    def listen_port_xml_rpc(self) -> int | None:
        """Return the listen port for XML-RPC."""

    @property
    @abstractmethod
    def locale(self) -> str:
        """Return the locale setting."""

    @property
    @abstractmethod
    def max_read_workers(self) -> int:
        """Return the maximum number of read workers."""

    @property
    @abstractmethod
    def name(self) -> str:
        """Return the central name."""

    @property
    @abstractmethod
    def optional_settings(self) -> frozenset[OptionalSettings | str]:
        """Return the optional settings."""

    @property
    @abstractmethod
    def password(self) -> str:
        """Return the password."""

    @property
    @abstractmethod
    def program_markers(self) -> tuple[DescriptionMarker | str, ...]:
        """Return the program markers for filtering."""

    @property
    @abstractmethod
    def schedule_timer_config(self) -> ScheduleTimerConfig:
        """Return the schedule timer configuration."""

    @property
    @abstractmethod
    def session_recorder_randomize_output(self) -> bool:
        """Return if session recorder should randomize output."""

    @property
    @abstractmethod
    def session_recorder_start(self) -> bool:
        """Return if session recorder should start."""

    @property
    @abstractmethod
    def session_recorder_start_for_seconds(self) -> int:
        """Return the session recorder start duration in seconds."""

    @property
    @abstractmethod
    def start_direct(self) -> bool:
        """Return if direct start mode is enabled."""

    @property
    @abstractmethod
    def storage_directory(self) -> str:
        """Return the storage directory path."""

    @property
    @abstractmethod
    def storage_factory(self) -> StorageFactoryProtocol | None:
        """Return the storage factory."""

    @property
    @abstractmethod
    def sysvar_markers(self) -> tuple[DescriptionMarker | str, ...]:
        """Return the system variable markers for filtering."""

    @property
    @abstractmethod
    def sysvar_value_change_enabled(self) -> bool:
        """Return if system variable values are received through ValueChange long polling."""

    @property
    @abstractmethod
    def timeout_config(self) -> TimeoutConfig:
        """Return the timeout configuration."""

    @property
    @abstractmethod
    def tls(self) -> bool:
        """Return if TLS is enabled."""

    @property
    @abstractmethod
    def un_ignore_list(self) -> frozenset[str]:
        """Return the un-ignore list."""

    @property
    @abstractmethod
    def use_caches(self) -> bool:
        """Return if caches should be used."""

    @property
    @abstractmethod
    def use_group_channel_for_cover_state(self) -> bool:
        """Return if group channel should be used for cover state."""

    @property
    @abstractmethod
    def username(self) -> str:
        """Return the username."""

    @property
    @abstractmethod
    def verify_tls(self) -> bool:
        """Return if TLS verification is enabled."""

    @abstractmethod
    def create_central_url(self) -> str:
        """Create and return the central URL."""


@runtime_checkable
class CentralInfoProtocol(Protocol):
    """
    Protocol for accessing central system information.

    Implemented by CentralUnit.
    """

    @property
    @abstractmethod
    def available(self) -> bool:
        """Check if the backend is available: its primary client, which serves the hub data."""

    @property
    @abstractmethod
    def config(self) -> CentralConfigProtocol:
        """Get central configuration."""

    @property
    @abstractmethod
    def model(self) -> str | None:
        """Get backend model."""

    @property
    @abstractmethod
    def name(self) -> str:
        """Get central name."""

    @property
    @abstractmethod
    def state(self) -> CentralState:
        """Return the current central state from the state machine."""


@runtime_checkable
class ConfigProviderProtocol(Protocol):
    """
    Protocol for accessing configuration.

    Implemented by CentralUnit.
    """

    @property
    @abstractmethod
    def config(self) -> CentralConfigProtocol:
        """Get central configuration."""


@runtime_checkable
class SystemInfoProviderProtocol(Protocol):
    """
    Protocol for accessing system information.

    Implemented by CentralUnit.
    """

    @property
    @abstractmethod
    def system_information(self) -> SystemInformation:
        """Get system information."""


@runtime_checkable
class FeatureOverviewProviderProtocol(Protocol):
    """
    Protocol for accessing the feature overview of the connected backend.

    Implemented by CentralUnit.
    """

    @property
    @abstractmethod
    def feature_overview(self) -> FeatureOverview:
        """Get the backend variant, the runtime state per catalog feature, and the catalog."""


@runtime_checkable
class EventBusProviderProtocol(Protocol):
    """
    Protocol for accessing event bus.

    Implemented by CentralUnit.
    """

    @property
    @abstractmethod
    def event_bus(self) -> EventBus:
        """Get event bus instance."""


@runtime_checkable
class EventPublisherProtocol(Protocol):
    """
    Protocol for publishing events to the system.

    Implemented by EventCoordinator.
    """

    @abstractmethod
    def publish_device_trigger_event(self, *, trigger_type: DeviceTriggerEventType, event_data: EventData) -> None:
        """Publish a Homematic event."""

    @abstractmethod
    def publish_system_event(self, *, system_event: SystemEventType, **kwargs: Unpack[SystemEventArgs]) -> None:
        """Publish a backend system event."""


@runtime_checkable
class DeviceQueryFacadeProtocol(Protocol):
    """
    Protocol for the device query facade.

    Provides read-only lookup methods for devices, data points, and events.
    Implemented by DeviceQueryFacade.
    """

    @abstractmethod
    def get_custom_data_point(self, *, address: str, channel_no: int) -> CustomDataPointProtocol | None:
        """Return the hm custom_data_point."""

    @abstractmethod
    def get_data_points(
        self,
        *,
        category: DataPointCategory | None = None,
        data_point_type: DataPointType | None = None,
        interface: Interface | None = None,
        exclude_no_create: bool = True,
        registered: bool | None = None,
    ) -> tuple[CallbackDataPointProtocol, ...]:
        """Return all externally registered data points."""

    @abstractmethod
    def get_data_points_by_type(
        self,
        *,
        data_point_class: type[Any],
        category: DataPointCategory | None = None,
        interface: Interface | None = None,
        exclude_no_create: bool = True,
        registered: bool | None = None,
    ) -> tuple[Any, ...]:
        """Return data points filtered by concrete class, with precise return type."""

    @abstractmethod
    def get_devices(
        self,
        *,
        interface: Interface | None = None,
        available: bool | None = None,
    ) -> tuple[DeviceProtocol, ...]:
        """Return devices matching the given filters."""

    @abstractmethod
    def get_event(
        self, *, channel_address: str | None = None, parameter: str | None = None, state_path: str | None = None
    ) -> GenericEventProtocolAny | None:
        """Return the hm event."""

    @abstractmethod
    def get_event_groups(
        self,
        *,
        event_type: DeviceTriggerEventType,
        registered: bool | None = None,
    ) -> tuple[ChannelEventGroupProtocol, ...]:
        """Return all channel event groups for the given event type."""

    @abstractmethod
    def get_events(
        self, *, event_type: DeviceTriggerEventType, registered: bool | None = None
    ) -> tuple[tuple[GenericEventProtocolAny, ...], ...]:
        """Return all channel event data points."""

    @abstractmethod
    def get_generic_data_point(
        self,
        *,
        channel_address: str | None = None,
        parameter: str | None = None,
        paramset_key: ParamsetKey | None = None,
        state_path: str | None = None,
    ) -> GenericDataPointProtocolAny | None:
        """Get data_point by channel_address and parameter."""

    @abstractmethod
    async def get_install_mode(self, *, interface: Interface) -> int:
        """Return the remaining time in install mode for an interface."""

    @abstractmethod
    def get_parameters(
        self,
        *,
        paramset_key: ParamsetKey,
        operations: tuple[Operations, ...],
        full_format: bool = False,
        un_ignore_candidates_only: bool = False,
        use_channel_wildcard: bool = False,
    ) -> tuple[str, ...]:
        """Return all parameters from VALUES paramset."""

    @abstractmethod
    def get_readable_generic_data_points(
        self, *, paramset_key: ParamsetKey | None = None, interface: Interface | None = None
    ) -> tuple[GenericDataPointProtocolAny, ...]:
        """Return the readable generic data points."""

    @abstractmethod
    def get_state_paths(self, *, rpc_callback_supported: bool | None = None) -> tuple[str, ...]:
        """Return the data point paths."""

    @abstractmethod
    def get_un_ignore_candidates(self, *, include_master: bool = False) -> list[str]:
        """Return the candidates for un_ignore."""


@runtime_checkable
class DataPointProviderProtocol(Protocol):
    """
    Protocol for accessing data points.

    Implemented by CentralUnit.
    """

    @abstractmethod
    def get_readable_generic_data_points(
        self,
        *,
        paramset_key: ParamsetKey | None = None,
        interface: Interface | None = None,
    ) -> tuple[GenericDataPointProtocolAny, ...]:
        """Get readable generic data points."""


@runtime_checkable
class DeviceProviderProtocol(DeviceProviderForMetricsProtocol, Protocol):
    """
    Protocol for accessing devices.

    Extends DeviceProviderForMetricsProtocol with additional properties.
    Implemented by CentralUnit.
    """

    @property
    @abstractmethod
    def interfaces(self) -> frozenset[Interface]:
        """Get all interfaces."""


@runtime_checkable
class ChannelLookupProtocol(Protocol):
    """
    Protocol for looking up channels.

    Implemented by CentralUnit.
    """

    @abstractmethod
    def get_channel(self, *, channel_address: str) -> ChannelProtocol | None:
        """Get channel by address."""

    @abstractmethod
    def identify_channel(self, *, text: str) -> ChannelProtocol | None:
        """Identify a channel within a text string."""


@runtime_checkable
class FileOperationsProtocol(Protocol):
    """
    Protocol for file save operations.

    Implemented by CentralUnit.
    """

    @abstractmethod
    async def save_files(
        self, *, save_device_descriptions: bool = False, save_paramset_descriptions: bool = False
    ) -> None:
        """Save persistent files to disk."""


@runtime_checkable
class FirmwareDataRefresherProtocol(Protocol):
    """
    Protocol for refreshing firmware data.

    Implemented by DeviceCoordinator.
    """

    @abstractmethod
    async def refresh_firmware_data(self, *, device_address: str | None = None) -> None:
        """Refresh device firmware data."""

    @abstractmethod
    async def refresh_firmware_data_by_state(
        self,
        *,
        device_firmware_states: tuple[DeviceFirmwareState, ...],
    ) -> None:
        """Refresh device firmware data for devices in specific states."""


class DeviceDataRefresherProtocol(Protocol):
    """
    Protocol for refreshing device data.

    Implemented by CentralUnit.
    """

    @abstractmethod
    async def load_and_refresh_data_point_data(self, *, interface: Interface) -> None:
        """Load and refresh data point data for an interface."""


@runtime_checkable
class DataCacheProviderProtocol(Protocol):
    """
    Protocol for accessing data cache.

    Implemented by CentralDataCache.
    """

    @abstractmethod
    def get_data(self, *, interface: Interface, channel_address: str, parameter: str) -> Any:
        """Get cached data for a parameter."""

    @abstractmethod
    async def refresh_if_expired(self, *, interface: Interface) -> bool:
        """Reload the bulk snapshot for an interface if it has expired."""


@runtime_checkable
class SysvarValueChangeSinkProtocol(Protocol):
    """
    Protocol for applying pushed system variable values.

    Implemented by HubCoordinator.
    """

    @property
    @abstractmethod
    def sysvar_scan_generation(self) -> int:
        """Return the number of completed system variable scans."""

    @abstractmethod
    def apply_sysvar_value_changes(self, *, changes: tuple[SysvarValueChange, ...]) -> frozenset[str]:
        """Write the values to their data points; return the ids without a data point."""


@runtime_checkable
class HubDataFetcherProtocol(Protocol):
    """
    Protocol for fetching hub data.

    Provides the fetch methods for hub-level data (programs, sysvars, inbox, alarm and
    service messages, connectivity, metrics, system update) plus program execution and
    state management.
    Implemented by HubCoordinator.
    """

    @abstractmethod
    async def execute_program(self, *, pid: str) -> bool:
        """Execute a program on the backend."""

    @abstractmethod
    async def fetch_alarm_messages_data(self, *, scheduled: bool) -> None:
        """Fetch alarm messages data from the backend."""

    @abstractmethod
    def fetch_connectivity_data(self, *, scheduled: bool) -> None:
        """Refresh connectivity binary sensors with current values."""

    @abstractmethod
    async def fetch_inbox_data(self, *, scheduled: bool) -> None:
        """Fetch inbox data from the backend."""

    @abstractmethod
    def fetch_metrics_data(self, *, scheduled: bool) -> None:
        """Refresh metrics hub sensors with current values."""

    @abstractmethod
    async def fetch_program_data(self, *, scheduled: bool) -> None:
        """Fetch program data from the backend."""

    @abstractmethod
    async def fetch_service_messages_data(self, *, scheduled: bool) -> None:
        """Fetch service messages data from the backend."""

    @abstractmethod
    async def fetch_system_update_data(self, *, scheduled: bool) -> None:
        """Fetch system update data from the backend."""

    @abstractmethod
    async def fetch_sysvar_data(self, *, scheduled: bool) -> None:
        """Fetch system variable data from the backend."""

    @abstractmethod
    async def set_program_state(self, *, pid: str, state: bool) -> bool:
        """Set program state on the backend."""


@runtime_checkable
class HubDataPointManagerProtocol(HubDataPointManagerForMetricsProtocol, Protocol):
    """
    Protocol for managing hub-level data points (programs/sysvars).

    Extends HubDataPointManagerForMetricsProtocol with management methods.
    Implemented by CentralUnit.
    """

    @abstractmethod
    def add_program_data_point(self, *, program_dp: ProgramDpType) -> None:
        """Add a program data point."""

    @abstractmethod
    def add_sysvar_data_point(self, *, sysvar_data_point: GenericSysvarDataPointProtocol) -> None:
        """Add a system variable data point."""

    @abstractmethod
    def get_program_data_point(self, *, pid: str) -> ProgramDpType | None:
        """Get a program data point by ID."""

    @abstractmethod
    def get_sysvar_data_point(self, *, vid: str) -> GenericSysvarDataPointProtocol | None:
        """Get a system variable data point by ID."""

    @abstractmethod
    def remove_program_button(self, *, pid: str) -> None:
        """Remove a program button."""

    @abstractmethod
    def remove_sysvar_data_point(self, *, vid: str) -> None:
        """Remove a system variable data point."""


@runtime_checkable
class EventSubscriptionManagerProtocol(Protocol):
    """
    Protocol for managing event subscriptions.

    Implemented by EventCoordinator.
    """

    @abstractmethod
    def add_data_point_subscription(self, *, data_point: Any) -> None:
        """Add an event subscription for a data point."""

    @abstractmethod
    def remove_data_point_subscription(self, *, data_point: Any) -> None:
        """End the event subscriptions of a removed data point."""


@runtime_checkable
class RpcServerCentralProtocol(Protocol):
    """
    Protocol for CentralUnit operations required by RpcServer.

    This protocol defines the minimal interface needed by the XML-RPC server
    to interact with a central unit, avoiding direct coupling to CentralUnit.

    Implemented by CentralUnit.
    """

    @property
    @abstractmethod
    def cache_coordinator(self) -> CacheCoordinator:
        """Return the cache coordinator."""

    @property
    @abstractmethod
    def client_coordinator(self) -> ClientCoordinator:
        """Return the client coordinator."""

    @property
    @abstractmethod
    def device_coordinator(self) -> DeviceCoordinator:
        """Return the device coordinator."""

    @property
    @abstractmethod
    def event_coordinator(self) -> EventCoordinator:
        """Return the event coordinator."""

    @property
    @abstractmethod
    def name(self) -> str:
        """Return the central name."""


# =============================================================================
# Central State Machine Protocol
# =============================================================================


@runtime_checkable
class CentralStateMachineProtocol(Protocol):
    """
    Protocol for the central state machine.

    Provides access to the overall system state and state transitions.
    Implemented by CentralStateMachine.
    """

    @property
    @abstractmethod
    def degraded_interfaces(self) -> Mapping[str, FailureReason]:
        """Return the interfaces that are degraded with their failure reasons."""

    @property
    @abstractmethod
    def failure_interface_id(self) -> str | None:
        """Return the interface ID that caused the failure, if applicable."""

    @property
    @abstractmethod
    def failure_message(self) -> str:
        """Return human-readable failure message."""

    @property
    @abstractmethod
    def failure_reason(self) -> FailureReason:
        """Return the reason for the failed state."""

    @property
    @abstractmethod
    def is_degraded(self) -> bool:
        """Return True if system is in degraded state."""

    @property
    @abstractmethod
    def is_failed(self) -> bool:
        """Return True if system is in failed state."""

    @property
    @abstractmethod
    def is_operational(self) -> bool:
        """Return True if system is operational (RUNNING or DEGRADED)."""

    @property
    @abstractmethod
    def is_recovering(self) -> bool:
        """Return True if recovery is in progress."""

    @property
    @abstractmethod
    def is_running(self) -> bool:
        """Return True if system is fully running."""

    @property
    @abstractmethod
    def is_stopped(self) -> bool:
        """Return True if system is stopped."""

    @property
    @abstractmethod
    def state(self) -> CentralState:
        """Return the current state."""

    @abstractmethod
    def can_transition_to(self, *, target: CentralState) -> bool:
        """Check if transition to target state is valid."""

    @abstractmethod
    def transition_to(
        self,
        *,
        target: CentralState,
        reason: str = "",
        force: bool = False,
        failure_reason: FailureReason = FailureReason.NONE,
        failure_interface_id: str | None = None,
        degraded_interfaces: Mapping[str, FailureReason] | None = None,
    ) -> None:
        """Transition to a new state."""


# =============================================================================
# Health Tracking Protocols
# =============================================================================


@runtime_checkable
class ConnectionHealthProtocol(Protocol):
    """
    Protocol for per-client connection health.

    Implemented by ConnectionHealth.
    """

    @property
    @abstractmethod
    def client_state(self) -> ClientState:
        """Return the client state."""

    @property
    @abstractmethod
    def health_score(self) -> float:
        """Calculate a numeric health score (0.0 - 1.0)."""

    @property
    @abstractmethod
    def interface(self) -> Interface:
        """Return the interface type."""

    @property
    @abstractmethod
    def interface_id(self) -> str:
        """Return the interface ID."""

    @property
    @abstractmethod
    def is_available(self) -> bool:
        """Check if client is available for operations."""

    @property
    @abstractmethod
    def is_connected(self) -> bool:
        """Check if client is in connected state."""

    @property
    @abstractmethod
    def is_degraded(self) -> bool:
        """Check if client is in degraded state."""

    @property
    @abstractmethod
    def is_failed(self) -> bool:
        """Check if client is in failed state."""


@runtime_checkable
class CentralHealthProtocol(Protocol):
    """
    Protocol for aggregated central health.

    Implemented by CentralHealth.
    """

    @property
    @abstractmethod
    def all_clients_healthy(self) -> bool:
        """Check if all clients are fully healthy."""

    @property
    @abstractmethod
    def any_client_healthy(self) -> bool:
        """Check if at least one client is healthy."""

    @property
    @abstractmethod
    def degraded_clients(self) -> list[str]:
        """Return list of interface IDs with degraded health."""

    @property
    @abstractmethod
    def failed_clients(self) -> list[str]:
        """Return list of interface IDs that have failed."""

    @property
    @abstractmethod
    def healthy_clients(self) -> list[str]:
        """Return list of healthy interface IDs."""

    @property
    @abstractmethod
    def overall_health_score(self) -> float:
        """Calculate weighted average health score across all clients."""

    @property
    @abstractmethod
    def primary_client_healthy(self) -> bool:
        """Check if the primary client is healthy."""

    @property
    @abstractmethod
    def state(self) -> CentralState:
        """Return current central state."""

    @abstractmethod
    def get_client_health(self, *, interface_id: str) -> ConnectionHealthProtocol | None:
        """Get health for a specific client."""

    @abstractmethod
    def should_be_degraded(self) -> bool:
        """Determine if central should be in DEGRADED state."""

    @abstractmethod
    def should_be_running(self) -> bool:
        """Determine if central should be in RUNNING state."""


@runtime_checkable
class HealthTrackerProtocol(Protocol):
    """
    Protocol for the health tracker.

    Implemented by HealthTracker.
    """

    @property
    @abstractmethod
    def health(self) -> CentralHealthProtocol:
        """Return the aggregated central health."""

    @abstractmethod
    def get_client_health(self, *, interface_id: str) -> ConnectionHealthProtocol | None:
        """Get health for a specific client."""

    @abstractmethod
    def record_event_received(self, *, interface_id: str) -> None:
        """Record that an event was received for an interface."""

    @abstractmethod
    def record_failed_request(self, *, interface_id: str) -> None:
        """Record a failed RPC request for an interface."""

    @abstractmethod
    def record_successful_request(self, *, interface_id: str) -> None:
        """Record a successful RPC request for an interface."""

    @abstractmethod
    def register_client(self, *, interface_id: str, interface: Interface) -> ConnectionHealthProtocol:
        """Register a client for health tracking."""

    @abstractmethod
    def set_primary_interface(self, *, interface: Interface) -> None:
        """Set the primary interface for health tracking."""

    @abstractmethod
    def sync_central_state(self) -> None:
        """Synchronize the cached central state from the state machine."""

    @abstractmethod
    def unregister_client(self, *, interface_id: str) -> None:
        """Unregister a client from health tracking."""


@runtime_checkable
class MetricsProviderProtocol(Protocol):
    """
    Protocol for accessing the metrics observer.

    Implemented by CentralUnit.
    """

    @property
    @abstractmethod
    def metrics(self) -> MetricsObserver:
        """Return the metrics observer."""


@runtime_checkable
class ConfigurationFacadeProtocol(Protocol):
    """
    Protocol for the device configuration facade.

    Provides high-level access to paramset descriptions, reading, and writing
    without exposing internal coordinator structure.

    Implemented by ConfigurationCoordinator.
    """

    @abstractmethod
    async def copy_paramset(
        self,
        *,
        source_interface_id: str,
        source_channel_address: str,
        target_interface_id: str,
        target_channel_address: str,
        paramset_key: ParamsetKey,
    ) -> tuple[CopyParamsetResult, dict[str, Any], dict[str, Any]]:
        """Copy writable paramset values from source to target channel."""

    @abstractmethod
    def get_all_paramset_descriptions(
        self,
        *,
        interface_id: str,
        channel_address: str,
    ) -> Mapping[ParamsetKey, Mapping[str, ParameterData]]:
        """Return all paramset descriptions for a channel, keyed by paramset key."""

    @abstractmethod
    def get_configurable_channels(
        self,
        *,
        interface_id: str,
        device_address: str,
    ) -> tuple[ConfigurableChannel, ...]:
        """Return all channels of a device that have configurable paramsets."""

    @abstractmethod
    def get_configurable_devices(self, *, locale: str = "en") -> tuple[ConfigurableDevice, ...]:
        """Return all devices with configurable channels."""

    @abstractmethod
    async def get_link_paramset_description(
        self,
        *,
        interface_id: str,
        channel_address: str,
    ) -> Mapping[str, ParameterData]:
        """Fetch the LINK paramset description for a channel on demand."""

    @abstractmethod
    def get_parameter_data(
        self,
        *,
        interface_id: str,
        channel_address: str,
        paramset_key: ParamsetKey,
        parameter: str,
    ) -> ParameterData | None:
        """Return the parameter description for a single parameter."""

    @abstractmethod
    async def get_paramset(
        self,
        *,
        interface_id: str,
        channel_address: str,
        paramset_key: ParamsetKey,
    ) -> dict[str, Any]:
        """Read the current paramset values from the backend."""

    @abstractmethod
    def get_paramset_description(
        self,
        *,
        interface_id: str,
        channel_address: str,
        paramset_key: ParamsetKey,
    ) -> Mapping[str, ParameterData]:
        """Return the paramset description for a channel."""

    @abstractmethod
    async def put_paramset(
        self,
        *,
        interface_id: str,
        channel_address: str,
        paramset_key: ParamsetKey,
        values: dict[str, Any],
        validate: bool = True,
    ) -> PutParamsetResult:
        """Write paramset values to the backend with optional validation."""


@runtime_checkable
class LinkFacadeProtocol(Protocol):
    """
    Protocol for the device link management facade.

    Provides high-level access to device link listing, linkable channel discovery,
    and link creation/removal without exposing internal coordinator structure.

    Implemented by LinkCoordinator.
    """

    @abstractmethod
    async def add_link(
        self,
        *,
        sender_channel_address: str,
        receiver_channel_address: str,
        name: str = "",
        description: str = "created by HA",
    ) -> bool:
        """Create a direct link between two channels."""

    @abstractmethod
    async def get_device_links(
        self,
        *,
        device_address: str,
        locale: str = "en",
    ) -> tuple[DeviceLink, ...]:
        """Return all enriched direct links for a device."""

    @abstractmethod
    async def get_link_info(
        self,
        *,
        sender_address: str,
        receiver_address: str,
    ) -> dict[str, Any]:
        """Get link info (name and description) for a link between two channels."""

    @abstractmethod
    def get_linkable_channels(
        self,
        *,
        interface_id: str,
        source_channel_address: str,
        role: str,
        locale: str = "en",
    ) -> tuple[LinkableChannel, ...]:
        """Return channels compatible for linking with the given channel."""

    @abstractmethod
    async def remove_link(
        self,
        *,
        sender_channel_address: str,
        receiver_channel_address: str,
    ) -> bool:
        """Remove a direct link between two channels."""

    @abstractmethod
    async def set_link_info(
        self,
        *,
        sender_address: str,
        receiver_address: str,
        name: str,
        description: str,
    ) -> bool:
        """Set link info (name and description) for a link between two channels."""


# =============================================================================
# CentralProtocol Composite
# =============================================================================

# Import protocols from other interface modules for CentralProtocol composition.
# These imports are placed here (after all local protocols are defined) to avoid
# circular import issues while allowing proper inheritance.
from aiohomematic.interfaces.client import (  # noqa: E402
    ClientDependenciesProtocol,
    ClientFactoryProtocol,
    ConnectionStateProviderProtocol,
)
from aiohomematic.interfaces.coordinators import CoordinatorProviderProtocol  # noqa: E402


@runtime_checkable
class CentralProtocol(
    # From interfaces/central.py (this module)
    CentralInfoProtocol,
    ConfigProviderProtocol,
    DataPointProviderProtocol,
    DeviceDataRefresherProtocol,
    DeviceProviderProtocol,
    EventBusProviderProtocol,
    FeatureOverviewProviderProtocol,
    FileOperationsProtocol,
    SystemInfoProviderProtocol,
    # From interfaces/client.py
    ClientDependenciesProtocol,
    ClientFactoryProtocol,
    ConnectionStateProviderProtocol,
    # From interfaces/coordinators.py
    CoordinatorProviderProtocol,
    Protocol,
):
    """
    Composite protocol for CentralUnit.

    Combines all sub-protocols that CentralUnit implements, providing a single
    protocol for complete central unit access while maintaining the ability to
    depend on specific sub-protocols when only partial functionality is needed.

    Sub-protocols are organized into categories:

    **Identity & Configuration:**
        - CentralInfoProtocol: Central system identification (includes state)
        - ConfigProviderProtocol: Configuration access
        - SystemInfoProviderProtocol: Backend system information
        - FeatureOverviewProviderProtocol: Backend variant and runtime feature state

    **Event System:**
        - EventBusProviderProtocol: Access to the central event bus

    **Cache & Data Access:**
        - DataPointProviderProtocol: Find data points
        - DeviceProviderProtocol: Access device registry (internal use)
        - FileOperationsProtocol: File I/O operations

    **Device Operations:**
        - DeviceDataRefresherProtocol: Refresh device data from backend
        - Backup operations (create_backup_and_download) declared directly: the JSON-RPC client
          access, callback address, and backup members formerly provided by separate ISP slices
          (JsonRpcClientProviderProtocol, CallbackAddressProviderProtocol, BackupProviderProtocol)
          are either declared directly on this composite or already covered verbatim by
          ClientDependenciesProtocol (json_rpc_client, callback_ip_addr, listen_port_xml_rpc)

    **Hub Operations:**
        - HubDataFetcherProtocol: Fetch hub data
        - HubDataPointManagerProtocol: Manage hub data points

    **Client Management (via CoordinatorProviderProtocol.client_coordinator):**
        - ClientFactoryProtocol: Create new client instances
        - ClientDependenciesProtocol: Dependencies for clients (includes json_rpc_client,
          callback_ip_addr, listen_port_xml_rpc)
        - ConnectionStateProviderProtocol: Connection state information
        - SessionRecorderProviderProtocol: Session recording access

    **Coordinators:**
        - CoordinatorProviderProtocol: Access to coordinators (client_coordinator, event_coordinator, etc.)
    """

    __slots__ = ()

    @abstractmethod
    async def create_backup_and_download(self) -> BackupData | None:
        """Create a backup on the CCU and download it."""
