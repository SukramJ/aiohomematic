# SPDX-License-Identifier: MIT
# Copyright (c) 2021-2026
"""
Event coordinator for managing event subscriptions and handling.

This module provides centralized event subscription management and coordinates
event handling between data points, system variables, and the EventBus.

The EventCoordinator provides:
- Data point event subscription management
- System variable event subscription management
- Event routing and coordination
- Integration with EventBus for modern event handling
"""

from collections.abc import Callable, Mapping
from datetime import datetime
from functools import partial
import logging
import time
from typing import Any, Final, TypedDict, Unpack

from aiohomematic.async_support import loop_check
from aiohomematic.central.decorators import callback_event
from aiohomematic.central.events import (
    DataPointsCreatedEvent,
    DeviceLifecycleEvent,
    DeviceLifecycleEventType,
    DeviceTriggerEvent,
    EventBus,
    RpcParameterReceivedEvent,
)
from aiohomematic.central.events.internal import DataPointStatusReceivedEvent, DataPointValueReceivedEvent
from aiohomematic.const import (
    DataPointCategory,
    DataPointKey,
    DeviceTriggerEventType,
    EventData,
    Parameter,
    ParamsetKey,
    SystemEventType,
)
from aiohomematic.interfaces import (
    ClientProviderProtocol,
    EventBusProviderProtocol,
    EventPublisherProtocol,
    EventSubscriptionManagerProtocol,
    GenericDataPointProtocol,
    GenericEventProtocol,
    LastEventTrackerProtocol,
    TaskSchedulerProtocol,
)
from aiohomematic.interfaces.central import HealthTrackerProtocol
from aiohomematic.interfaces.model import BaseParameterDataPointProtocolAny
from aiohomematic.property_decorators import DelegatedProperty

_LOGGER: Final = logging.getLogger(__name__)
_LOGGER_EVENT: Final = logging.getLogger(f"{__package__}.event")


class SystemEventArgs(TypedDict, total=False):
    """Arguments for all system events (DEVICES_CREATED, DELETE_DEVICES, HUB_REFRESHED)."""

    # DEVICES_CREATED / HUB_REFRESHED - accepts various mapping types with different value types
    new_data_points: Any

    # DELETE_DEVICES / DEVICES_DELAYED
    addresses: tuple[str, ...]
    new_addresses: tuple[str, ...]

    # Additional fields used by various event callers
    source: Any
    interface_id: str


# Type aliases for specific event argument types (for internal documentation)
DevicesCreatedEventArgs = SystemEventArgs
DeviceRemovedEventArgs = SystemEventArgs
HubRefreshedEventArgs = SystemEventArgs


class EventCoordinator(
    EventBusProviderProtocol, EventPublisherProtocol, EventSubscriptionManagerProtocol, LastEventTrackerProtocol
):
    """Coordinator for event subscription and handling."""

    __slots__ = (
        "_client_provider",
        "_data_point_unsubscribes",
        "_device_name_resolver",
        "_event_bus",
        "_health_tracker",
        "_last_event_seen_for_interface",
        "_task_scheduler",
    )

    def __init__(
        self,
        *,
        client_provider: ClientProviderProtocol,
        device_name_resolver: Callable[..., str | None],
        event_bus: EventBus,
        health_tracker: HealthTrackerProtocol,
        task_scheduler: TaskSchedulerProtocol,
    ) -> None:
        """
        Initialize the event coordinator.

        Args:
        ----
            client_provider: Provider for client access
            device_name_resolver: Resolve device address to human-readable name
            event_bus: EventBus for event subscription and publishing
            health_tracker: Health tracker for recording events
            task_scheduler: Provider for task scheduling

        """
        self._client_provider: Final = client_provider
        self._device_name_resolver: Final = device_name_resolver
        self._event_bus: Final = event_bus
        self._health_tracker: Final = health_tracker
        self._task_scheduler: Final = task_scheduler

        # Store last event seen datetime by interface_id
        self._last_event_seen_for_interface: Final[dict[str, datetime]] = {}
        # Store last event seen monotonic timestamp by interface_id (DST-safe)
        self._last_event_monotonic_for_interface: Final[dict[str, float]] = {}

        # Unsubscribe callbacks by the id() of the data point, whose handlers keep it alive meanwhile.
        # Its dpk is no key: a data point and an event can have the same one.
        self._data_point_unsubscribes: Final[dict[int, list[Callable[[], None]]]] = {}

    event_bus: Final = DelegatedProperty[EventBus](path="_event_bus")

    def add_data_point_subscription(self, *, data_point: BaseParameterDataPointProtocolAny) -> None:
        """
        Add data point to event subscription.

        This method subscribes the data point's event handler to the EventBus.

        Args:
        ----
            data_point: Data point to subscribe to events for

        """
        if isinstance(data_point, GenericDataPointProtocol | GenericEventProtocol) and (
            data_point.is_readable or data_point.has_events
        ):
            # Subscribe data point's event method to EventBus with filtering

            async def event_handler(*, event: DataPointValueReceivedEvent) -> None:
                """Filter and handle data point events."""
                if event.dpk == data_point.dpk:
                    await data_point.event(value=event.value, received_at=event.received_at)

            self._data_point_unsubscribes.setdefault(id(data_point), []).append(
                self._event_bus.subscribe(
                    event_type=DataPointValueReceivedEvent, event_key=data_point.dpk, handler=event_handler
                )
            )

        # Also subscribe for status events if applicable
        self._add_status_subscription(data_point=data_point)

    def clear(self) -> None:
        """Clear all event subscriptions created by this coordinator."""
        for unsubscribes in self._data_point_unsubscribes.values():
            for unsubscribe in unsubscribes:
                unsubscribe()
        self._data_point_unsubscribes.clear()

    @callback_event
    async def data_point_event(self, *, interface_id: str, channel_address: str, parameter: str, value: Any) -> None:
        """
        Handle data point event from backend.

        Args:
        ----
            interface_id: Interface identifier
            channel_address: Channel address
            parameter: Parameter name
            value: New value

        """
        _LOGGER_EVENT.debug(
            "EVENT: interface_id = %s, channel_address = %s, parameter = %s, value = %s",
            interface_id,
            channel_address,
            parameter,
            # A text can be a code or the id of a registration
            value if isinstance(value, bool | int | float) else "***",
        )

        if not self._client_provider.has_client(interface_id=interface_id):
            return

        # Handle PONG response
        if parameter == Parameter.PONG:
            self._handle_pong(interface_id=interface_id, value=value)
            return

        self.set_last_event_seen_for_interface(interface_id=interface_id)

        received_at = datetime.now()

        # Check if this is a STATUS parameter (e.g., LEVEL_STATUS)
        # If so, also publish a status event to the main parameter
        if parameter.endswith("_STATUS"):
            main_param = parameter[:-7]  # Remove "_STATUS" suffix
            main_dpk = DataPointKey(
                interface_id=interface_id,
                channel_address=channel_address,
                paramset_key=ParamsetKey.VALUES,
                parameter=main_param,
            )
            # Publish status update event to main parameter (if subscribed)
            await self._event_bus.publish(
                event=DataPointStatusReceivedEvent(
                    timestamp=datetime.now(),
                    dpk=main_dpk,
                    status_value=value,
                    received_at=received_at,
                )
            )

        # Always publish normal parameter event (for the parameter itself)
        dpk = DataPointKey(
            interface_id=interface_id,
            channel_address=channel_address,
            paramset_key=ParamsetKey.VALUES,
            parameter=parameter,
        )

        # Publish to EventBus (await directly for synchronous event processing)
        await self._event_bus.publish(
            event=DataPointValueReceivedEvent(
                timestamp=datetime.now(),
                dpk=dpk,
                value=value,
                received_at=received_at,
            )
        )

    def get_last_event_monotonic_for_interface(self, *, interface_id: str) -> float | None:
        """
        Return the last event monotonic timestamp for an interface.

        Uses time.monotonic() which is immune to DST and wall-clock adjustments.

        Args:
        ----
            interface_id: Interface identifier

        Returns:
        -------
            Monotonic timestamp of last event or None if no event seen yet

        """
        return self._last_event_monotonic_for_interface.get(interface_id)

    def get_last_event_seen_for_interface(self, *, interface_id: str) -> datetime | None:
        """
        Return the last event seen for an interface.

        Args:
        ----
            interface_id: Interface identifier

        Returns:
        -------
            Datetime of last event or None if no event seen yet

        """
        return self._last_event_seen_for_interface.get(interface_id)

    def publish_backend_parameter_event(
        self, *, interface_id: str, channel_address: str, parameter: str, value: Any
    ) -> None:
        """
        Publish backend parameter callback.

        Re-published events from the backend for parameter updates.

        Args:
        ----
            interface_id: Interface identifier
            channel_address: Channel address
            parameter: Parameter name
            value: New value

        """

        async def _publish_backend_parameter_event() -> None:
            """Publish a backend parameter event to the event bus."""
            await self._event_bus.publish(
                event=RpcParameterReceivedEvent(
                    timestamp=datetime.now(),
                    interface_id=interface_id,
                    channel_address=channel_address,
                    parameter=parameter,
                    value=value,
                )
            )

        # Publish to EventBus asynchronously using partial to defer coroutine creation
        # and avoid lambda closure capturing variables
        self._task_scheduler.create_task(
            target=partial(_publish_backend_parameter_event),
            name=f"event-bus-backend-param-{channel_address}-{parameter}",
        )

    @loop_check
    def publish_device_trigger_event(self, *, trigger_type: DeviceTriggerEventType, event_data: EventData) -> None:
        """
        Publish device trigger event for Homematic callbacks.

        Events like KEYPRESS, IMPULSE, etc. are converted to DeviceTriggerEvent.

        Args:
        ----
            trigger_type: Type of Homematic event
            event_data: Typed event data containing interface_id, address, parameter, value

        """
        timestamp = datetime.now()

        if not (event_data.interface_id and event_data.device_address and event_data.parameter):
            return

        async def _publish_device_trigger_event() -> None:
            """Publish a device trigger event to the event bus."""
            await self._event_bus.publish(
                event=DeviceTriggerEvent(
                    timestamp=timestamp,
                    trigger_type=trigger_type,
                    model=event_data.model,
                    interface_id=event_data.interface_id,
                    device_address=event_data.device_address,
                    channel_no=event_data.channel_no,
                    parameter=event_data.parameter,
                    value=event_data.value,
                    device_name=self._device_name_resolver(device_address=event_data.device_address),
                )
            )

        # Publish to EventBus using partial to defer coroutine creation
        # and avoid lambda closure capturing variables
        self._task_scheduler.create_task(
            target=partial(_publish_device_trigger_event),
            name=f"event-bus-device-trigger-{event_data.device_address}-{event_data.channel_no}-{event_data.parameter}",
        )

    @loop_check
    def publish_system_event(self, *, system_event: SystemEventType, **kwargs: Unpack[SystemEventArgs]) -> None:
        """
        Publish system event handlers.

        System-level events like DEVICES_CREATED, HUB_REFRESHED, etc.
        Converts legacy system events to focused integration events.

        Args:
        ----
            system_event: Type of system event
            **kwargs: Additional event data

        """
        timestamp = datetime.now()

        # Handle device lifecycle events
        if system_event == SystemEventType.DEVICES_CREATED:
            self._emit_devices_created_events(timestamp=timestamp, **kwargs)
        elif system_event == SystemEventType.DEVICES_DELAYED:
            self._emit_devices_delayed_event(timestamp=timestamp, **kwargs)
        elif system_event == SystemEventType.DELETE_DEVICES:
            self._emit_device_removed_event(timestamp=timestamp, **kwargs)
        elif system_event == SystemEventType.HUB_REFRESHED:
            self._emit_hub_refreshed_event(timestamp=timestamp, **kwargs)

    def remove_data_point_subscription(self, *, data_point: BaseParameterDataPointProtocolAny) -> None:
        """End the event subscriptions of a removed data point."""
        for unsubscribe in self._data_point_unsubscribes.pop(id(data_point), ()):
            unsubscribe()

    def set_last_event_seen_for_interface(self, *, interface_id: str) -> None:
        """
        Set the last event seen timestamp for an interface.

        Args:
        ----
            interface_id: Interface identifier

        """
        self._last_event_seen_for_interface[interface_id] = datetime.now()
        self._last_event_monotonic_for_interface[interface_id] = time.monotonic()

        # Update health tracker with event received
        self._health_tracker.record_event_received(interface_id=interface_id)

    def _add_status_subscription(self, *, data_point: BaseParameterDataPointProtocolAny) -> None:
        """
        Add status parameter event subscription for a data point.

        This method subscribes the data point to receive STATUS parameter events
        if the data point has a paired STATUS parameter.

        Args:
        ----
            data_point: Data point to subscribe for status events

        """
        if not hasattr(data_point, "status_dpk") or data_point.status_dpk is None:
            return

        async def status_event_handler(*, event: DataPointStatusReceivedEvent) -> None:
            """Filter and handle status events."""
            if event.dpk == data_point.dpk:
                data_point.update_status(status_value=event.status_value)

        self._data_point_unsubscribes.setdefault(id(data_point), []).append(
            self._event_bus.subscribe(
                event_type=DataPointStatusReceivedEvent,
                event_key=data_point.dpk,
                handler=status_event_handler,
            )
        )

    def _emit_device_removed_event(self, *, timestamp: datetime, **kwargs: Unpack[DeviceRemovedEventArgs]) -> None:
        """Emit DeviceLifecycleEvent for DELETE_DEVICES."""
        if not (device_addresses := kwargs.get("addresses", ())):
            return

        device_names = tuple(self._device_name_resolver(device_address=addr) or "" for addr in device_addresses)

        async def _publish_event() -> None:
            """Publish device removed event."""
            await self._event_bus.publish(
                event=DeviceLifecycleEvent(
                    timestamp=timestamp,
                    event_type=DeviceLifecycleEventType.REMOVED,
                    device_addresses=device_addresses,
                    device_names=device_names,
                )
            )

        self._task_scheduler.create_task(
            target=partial(_publish_event),
            name="event-bus-devices-removed",
        )

    def _emit_devices_created_events(self, *, timestamp: datetime, **kwargs: Unpack[DevicesCreatedEventArgs]) -> None:
        """Emit DeviceLifecycleEvent and DataPointsCreatedEvent for DEVICES_CREATED."""
        new_data_points: Mapping[DataPointCategory, Any] = kwargs.get("new_data_points", {})

        # Extract device addresses and names from data points
        device_address_names: dict[str, str] = {}

        for category, data_points in new_data_points.items():
            if category in (DataPointCategory.EVENT, DataPointCategory.EVENT_GROUP):
                continue
            for dp in data_points:
                if dp.device.address not in device_address_names:
                    device_address_names[dp.device.address] = dp.device.name

        async def _publish_events() -> None:
            """Publish device lifecycle and data points created events."""
            # Emit DeviceLifecycleEvent for device creation
            if device_address_names:
                sorted_addresses = tuple(sorted(device_address_names))
                await self._event_bus.publish(
                    event=DeviceLifecycleEvent(
                        timestamp=timestamp,
                        event_type=DeviceLifecycleEventType.CREATED,
                        device_addresses=sorted_addresses,
                        device_names=tuple(device_address_names[a] for a in sorted_addresses),
                    )
                )

            # Emit DataPointsCreatedEvent for data point discovery
            if new_data_points:
                await self._event_bus.publish(
                    event=DataPointsCreatedEvent(
                        timestamp=timestamp,
                        new_data_points=new_data_points,
                    )
                )

        self._task_scheduler.create_task(
            target=partial(_publish_events),
            name="event-bus-devices-created",
        )

    def _emit_devices_delayed_event(self, *, timestamp: datetime, **kwargs: Unpack[SystemEventArgs]) -> None:
        """Emit DeviceLifecycleEvent for DEVICES_DELAYED."""
        if not (new_addresses := kwargs.get("new_addresses", ())):
            return

        interface_id = kwargs.get("interface_id")

        async def _publish_event() -> None:
            """Publish devices delayed event."""
            await self._event_bus.publish(
                event=DeviceLifecycleEvent(
                    timestamp=timestamp,
                    event_type=DeviceLifecycleEventType.DELAYED,
                    device_addresses=new_addresses,
                    interface_id=interface_id,
                )
            )

        self._task_scheduler.create_task(
            target=partial(_publish_event),
            name="event-bus-devices-delayed",
        )

    def _emit_hub_refreshed_event(self, *, timestamp: datetime, **kwargs: Unpack[HubRefreshedEventArgs]) -> None:
        """Emit DataPointsCreatedEvent for HUB_REFRESHED."""
        new_data_points: Any
        if not (new_data_points := kwargs.get("new_data_points", {})):
            return

        async def _publish_event() -> None:
            """Publish data points created event."""
            await self._event_bus.publish(
                event=DataPointsCreatedEvent(
                    timestamp=timestamp,
                    new_data_points=new_data_points,
                )
            )

        self._task_scheduler.create_task(
            target=partial(_publish_event),
            name="event-bus-hub-refreshed",
        )

    def _handle_pong(self, *, interface_id: str, value: Any) -> None:
        """
        Handle the answer to a ping.

        The backend sends the PONG of every client to all of them. Only one that answers a
        ping of this client shows that its callback works.
        """
        if not isinstance(value, str):
            return
        caller_id, separator, token = value.partition("#")
        if (
            separator
            and caller_id == interface_id
            and (client := self._client_provider.get_client(interface_id=interface_id))
            and client.capabilities.ping_pong
            and client.ping_pong_tracker.handle_received_pong(pong_token=token)
        ):
            self.set_last_event_seen_for_interface(interface_id=interface_id)
