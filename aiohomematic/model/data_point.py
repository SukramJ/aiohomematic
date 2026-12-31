# SPDX-License-Identifier: MIT
# Copyright (c) 2021-2026
"""
Core data point model for AioHomematic.

This module defines the abstract base classes and concrete building blocks for
representing Homematic parameters as data points, handling their lifecycle,
I/O, and event propagation.

Class hierarchy
---------------
The data point class hierarchy has **5 levels** for parameter-backed data
points and **2 levels** for calculated data points. Each level adds meaningful
specialization — this is intentional and not an over-abstraction.

**Parameter-backed data points (5 levels)**::

    CallbackDataPoint (ABC)
    │  Subscriptions, timestamps, event publishing
    │
    └── BaseDataPoint
        │  Channel/device context, timer, naming, usage
        │
        └── BaseParameterDataPoint[ParameterT, InputParameterT]
            │  Typed value, unit/multiplier, RPC I/O,
            │  optimistic updates, unconfirmed write buffering
            │
            └── generic.DpSwitch / DpSensor / DpSelect / …
                │  Category-specific value logic (VALUE_LIST, converters)
                │
                └── custom.CustomDpIpBlind / CustomDpIpThermostat / …
                    Composite entity with multiple sub-data-points

**Calculated data points (2 levels)**::

    CallbackDataPoint (ABC)
    │  (same base as above)
    │
    └── CalculatedDataPoint (ABC)
        │  Source subscriptions, no RPC I/O
        │
        └── ApparentTemperature / DewPoint / OperatingVoltageLevel / …

The calculated path is shorter because calculated data points derive values
from other data points (via subscriptions) and never perform RPC calls,
so the BaseParameterDataPoint layer (RPC I/O, optimistic updates) is not needed.

Highlights
----------
- CallbackDataPoint: Base for objects that expose subscriptions and timestamps
  (modified/refreshed) and manage subscription to update and removal events.
- BaseDataPoint / BaseParameterDataPoint: Concrete foundations for channel-bound
  data points, including type/flag handling, unit and multiplier normalization,
  value conversion, unconfirmed write buffering, and path/name metadata.
- CallParameterCollector: Helper to batch multiple set/put operations and wait
  for events, optimizing command dispatch.
- bind_collector: Decorator to bind a collector to service methods conveniently.

The classes here are used by generic, custom, calculated, and hub data point
implementations to provide a uniform API for reading, writing, and observing
parameter values across all supported devices.
"""

from abc import ABC, abstractmethod
from collections.abc import Callable, Collection, Mapping, Sequence
from contextvars import Token
from datetime import datetime, timedelta
from functools import partial, wraps
from inspect import getfullargspec
import logging
from typing import Any, Final, TypeAlias, TypeVar, cast, overload, override

from aiohomematic import ccu_translations, i18n, support as hms
from aiohomematic.async_support import loop_check
from aiohomematic.central.events import DataPointStateChangedEvent, DeviceRemovedEvent, OptimisticRollbackEvent
from aiohomematic.client.command_throttle import CommandPriority
from aiohomematic.const import (
    _CATEGORY_TO_DATA_POINT_TYPE,
    _OPTIONAL_PARAMETERS,
    ACTION_DATA_POINT_CATEGORIES,
    DEFAULT_MULTIPLIER,
    DP_KEY_VALUE,
    INIT_DATETIME,
    KEY_CHANNEL_OPERATION_MODE_VISIBILITY,
    NO_CACHE_ENTRY,
    WAIT_FOR_CALLBACK,
    CallSource,
    DataPointCategory,
    DataPointKey,
    DataPointType,
    DataPointUsage,
    EventData,
    Flag,
    Operations,
    Parameter,
    ParameterData,
    ParameterStatus,
    ParameterType,
    ParamsetKey,
    ProductGroup,
    Quantity,
    ServiceScope,
    ValueBehavior,
    check_ignore_parameter_on_initial_load,
)
from aiohomematic.context import (
    RequestContext,
    get_request_context,
    is_in_service,
    reset_request_context,
    set_request_context,
)
from aiohomematic.converter import CONVERTABLE_PARAMETERS
from aiohomematic.decorators import get_service_calls, inspector
from aiohomematic.exceptions import BaseHomematicException
from aiohomematic.interfaces import (
    BaseDataPointProtocol,
    BaseParameterDataPointProtocol,
    CallbackDataPointProtocol,
    CentralInfoProtocol,
    ChannelProtocol,
    ClientProtocol,
    DeviceProtocol,
    EventBusProviderProtocol,
    EventPublisherProtocol,
    ParameterVisibilityProviderProtocol,
    ParamsetDescriptionProviderProtocol,
    TaskSchedulerProtocol,
)
from aiohomematic.interfaces.client import ValueAndParamsetOperationsProtocol
from aiohomematic.model.data_point_metadata import (
    get_binary_sensor_quantity_by_device_and_param,
    get_binary_sensor_quantity_by_param,
    get_quantity_metadata_by_device_and_param,
    get_quantity_metadata_by_param,
    get_quantity_metadata_by_unit,
)
from aiohomematic.model.optimistic import OptimisticValueTracker
from aiohomematic.model.support import (
    DataPointNameData,
    DataPointPathData,
    PathData,
    convert_value,
    generate_translation_key,
    generate_unique_id,
)
from aiohomematic.property_decorators import DelegatedProperty, _GenericProperty, hm_property
from aiohomematic.support import log_boundary_error
from aiohomematic.support.mixins import LogContextMixin
from aiohomematic.type_aliases import CallableAny, ParamType, ServiceMethodMap

__all__ = [
    "BaseDataPoint",
    "BaseParameterDataPoint",
    "CallParameterCollector",
    "CallbackDataPoint",
    "bind_collector",
]


# Type variable used for decorator typing
CallableT = TypeVar("CallableT", bound=CallableAny)

_LOGGER: Final = logging.getLogger(__name__)

_CONFIGURABLE_CHANNEL: Final[tuple[str, ...]] = (
    "KEY_TRANSCEIVER",
    "MULTI_MODE_INPUT_TRANSMITTER",
)
_COLLECTOR_ARGUMENT_NAME: Final = "collector"
CONTEXT_KEY_PRIORITY: Final = "command_priority"
CONTEXT_KEY_PURGE_ADDRESSES: Final = "purge_addresses"
_FIX_UNIT_REPLACE: Final[Mapping[str, str]] = {
    '"': "",
    "100%": "%",
    "% rF": "%",
    "degree": "°C",
    "Lux": "lx",
    "m3": "m³",
}
_FIX_UNIT_BY_PARAM: Final[Mapping[str, str]] = {
    Parameter.ACTUAL_TEMPERATURE: "°C",
    Parameter.CURRENT_ILLUMINATION: "lx",
    Parameter.HUMIDITY: "%",
    Parameter.ILLUMINATION: "lx",
    Parameter.LEVEL: "%",
    Parameter.MASS_CONCENTRATION_PM_10_24H_AVERAGE: "µg/m³",
    Parameter.MASS_CONCENTRATION_PM_1_24H_AVERAGE: "µg/m³",
    Parameter.MASS_CONCENTRATION_PM_2_5_24H_AVERAGE: "µg/m³",
    Parameter.OPERATING_VOLTAGE: "V",
    Parameter.RSSI_DEVICE: "dBm",
    Parameter.RSSI_PEER: "dBm",
    Parameter.SUNSHINE_DURATION: "min",
    Parameter.WIND_DIRECTION: "°",
    Parameter.WIND_DIRECTION_RANGE: "°",
}
_MULTIPLIER_UNIT: Final[Mapping[str, float]] = {
    "100%": 100.0,
}


class CallbackDataPoint(ABC, CallbackDataPointProtocol, LogContextMixin):
    """
    Base class for data points supporting subscriptions.

    Provides event handling, subscription management, and timestamp tracking
    for data point updates and refreshes.
    """

    __slots__ = (
        "__weakref__",
        "_cached_enabled_default",
        "_cached_service_method_names",
        "_cached_service_methods",
        "_central_info",
        "_event_bus_provider",
        "_event_publisher",
        "_is_registered",
        "_modified_at",
        "_parameter_visibility_provider",
        "_paramset_description_provider",
        "_path_data",
        "_published_event_at",
        "_refreshed_at",
        "_signature",
        "_task_scheduler",
        "_unconfirmed_modified_at",
        "_unconfirmed_refreshed_at",
        "_unique_id",
    )

    _category = DataPointCategory.UNDEFINED

    def __init__(
        self,
        *,
        unique_id: str,
        central_info: CentralInfoProtocol,
        event_bus_provider: EventBusProviderProtocol,
        event_publisher: EventPublisherProtocol,
        task_scheduler: TaskSchedulerProtocol,
        paramset_description_provider: ParamsetDescriptionProviderProtocol,
        parameter_visibility_provider: ParameterVisibilityProviderProtocol,
    ) -> None:
        """Initialize the callback data point."""
        self._central_info: Final = central_info
        self._event_bus_provider: Final = event_bus_provider
        self._event_publisher: Final = event_publisher
        self._task_scheduler: Final = task_scheduler
        self._paramset_description_provider: Final = paramset_description_provider
        self._parameter_visibility_provider: Final = parameter_visibility_provider
        self._unique_id: Final = unique_id
        self._is_registered: bool = False
        self._path_data = self._get_path_data()
        self._published_event_at: datetime = INIT_DATETIME
        self._modified_at: datetime = INIT_DATETIME
        self._refreshed_at: datetime = INIT_DATETIME
        self._signature: Final = self._get_signature()
        self._unconfirmed_modified_at: datetime = INIT_DATETIME
        self._unconfirmed_refreshed_at: datetime = INIT_DATETIME

    def __str__(self) -> str:
        """Provide some useful information."""
        return f"path: {self.state_path}, name: {self.full_name}"

    @classmethod
    def default_category(cls) -> DataPointCategory:
        """Return, the default category of the data_point."""
        return cls._category

    published_event_at: Final = DelegatedProperty[datetime](path="_published_event_at")
    set_path: Final = DelegatedProperty[str](path="_path_data.set_path")
    signature: Final = DelegatedProperty[str](path="_signature")
    state_path: Final = DelegatedProperty[str](path="_path_data.state_path")
    unique_id = DelegatedProperty[str](path="_unique_id")

    @property
    def _should_publish_data_point_updated_callback(self) -> bool:
        """Check if a data point has been updated or refreshed."""
        return True

    @property
    def additional_information(self) -> dict[str, Any]:
        """Return additional information about the data point."""
        return {}

    @property
    @abstractmethod
    def available(self) -> bool:
        """Return the availability of the device."""

    @property
    def category(self) -> DataPointCategory:
        """Return the category of the data_point."""
        return self._category

    @property
    def data_point_type(self) -> DataPointType | None:
        """Return the canonical data point type for downstream consumers."""
        return _CATEGORY_TO_DATA_POINT_TYPE.get(self._category)

    @property
    @abstractmethod
    def full_name(self) -> str:
        """Return the full name of the data_point."""

    @property
    def is_refreshed(self) -> bool:
        """Return if the data_point has been refreshed (received a value)."""
        return self._refreshed_at > INIT_DATETIME

    @property
    def is_registered(self) -> bool:
        """Return if data_point is registered externally."""
        return self._is_registered

    @property
    def is_status_valid(self) -> bool:
        """Return if the status indicates a valid value."""
        return True

    @property
    def is_valid(self) -> bool:
        """
        Return if the data point has a valid value.

        A data point is considered valid if:
        1. It has been refreshed (received at least one value)
        2. The STATUS parameter (if present) indicates a valid state
        3. The current value is valid for the parameter type
        4. The current value is within the allowed range/values

        This property is used by Home Assistant to determine if an entity
        should be marked as available or restored.
        """
        # Must be refreshed first
        if not self.is_refreshed:
            return False

        # STATUS parameter must be OK
        # For base CallbackDataPoint, we don't have type information
        # Subclasses override this for proper validation
        return self.is_status_valid

    @property
    def modified_at(self) -> datetime:
        """Return the last update datetime value."""
        if self._unconfirmed_modified_at > self._modified_at:
            return self._unconfirmed_modified_at
        return self._modified_at

    @property
    def modified_recently(self) -> bool:
        """Return the data point modified within 500 milliseconds."""
        if self._modified_at == INIT_DATETIME:
            return False
        return (datetime.now() - self._modified_at).total_seconds() < 0.5

    @property
    @abstractmethod
    def name(self) -> str:
        """Return the name of the data_point."""

    @property
    def published_event_recently(self) -> bool:
        """Return the data point published an event within 500 milliseconds."""
        if self._published_event_at == INIT_DATETIME:
            return False
        return (datetime.now() - self._published_event_at).total_seconds() < 0.5

    @property
    def refreshed_at(self) -> datetime:
        """Return the last refresh datetime value."""
        if self._unconfirmed_refreshed_at > self._refreshed_at:
            return self._unconfirmed_refreshed_at
        return self._refreshed_at

    @property
    def refreshed_recently(self) -> bool:
        """Return the data point refreshed within 500 milliseconds."""
        if self._refreshed_at == INIT_DATETIME:
            return False
        return (datetime.now() - self._refreshed_at).total_seconds() < 0.5

    @property
    def usage(self) -> DataPointUsage:
        """Return the data_point usage."""
        return DataPointUsage.DATA_POINT

    @hm_property(cached=True)
    def enabled_default(self) -> bool:
        """Return, if data_point should be enabled based on usage attribute."""
        return self.usage in (
            DataPointUsage.CDP_PRIMARY,
            DataPointUsage.CDP_VISIBLE,
            DataPointUsage.DATA_POINT,
            DataPointUsage.EVENT,
        )

    @hm_property(cached=True)
    def service_method_names(self) -> tuple[str, ...]:
        """Return all service methods."""
        return tuple(self.service_methods.keys())

    @hm_property(cached=True)
    def service_methods(self) -> ServiceMethodMap:
        """Return all service methods."""
        return get_service_calls(obj=self)

    def cleanup_subscriptions(self) -> None:
        """
        Clean up all EventBus subscriptions for this data point.

        This should be called when the data point is being removed to prevent
        memory leaks from orphaned handlers. It clears all subscriptions
        registered with this data point's unique_id as the event_key.
        """
        self._event_bus_provider.event_bus.clear_subscriptions_by_key(event_key=self.unique_id)

    async def finalize_init(self) -> None:
        """Finalize the data point init action after model setup."""

    @loop_check
    def publish_data_point_updated_event(
        self,
        *,
        old_value: Any = None,
        new_value: Any = None,
    ) -> None:
        """Do what is needed when the value of the data_point has been updated/refreshed."""
        if not self._should_publish_data_point_updated_callback:
            return
        self._published_event_at = datetime.now()

        # Capture values for closure
        _old_value = old_value
        _new_value = new_value

        async def _publish_event() -> None:
            await self._event_bus_provider.event_bus.publish(
                event=DataPointStateChangedEvent(
                    timestamp=datetime.now(),
                    unique_id=self.unique_id,
                    old_value=_old_value,
                    new_value=_new_value,
                )
            )

        self._task_scheduler.create_task(
            target=_publish_event,
            name=f"publish-dp-updated-{self.unique_id}",
        )

    @loop_check
    def publish_device_removed_event(self) -> None:
        """Do what is needed when the data_point has been removed."""

        # Publish to EventBus asynchronously, then cleanup subscriptions
        async def _publish_device_removed_and_cleanup() -> None:
            await self._event_bus_provider.event_bus.publish(
                event=DeviceRemovedEvent(
                    timestamp=datetime.now(),
                    unique_id=self.unique_id,
                )
            )
            # Clean up subscriptions after event is published to prevent memory leaks
            self.cleanup_subscriptions()

        self._task_scheduler.create_task(
            target=_publish_device_removed_and_cleanup,
            name=f"publish-device-removed-{self.unique_id}",
        )

    def register(self) -> None:
        """Mark data point as registered by an external consumer."""
        self._is_registered = True

    def unregister(self) -> None:
        """Mark data point as no longer registered."""
        self._is_registered = False

    @abstractmethod
    def _get_path_data(self) -> PathData:
        """Return the path data."""

    @abstractmethod
    def _get_signature(self) -> str:
        """Return the signature of the data_point."""

    def _reset_unconfirmed_timestamps(self) -> None:
        """Reset the unconfirmed timestamps."""
        self._set_unconfirmed_modified_at(modified_at=INIT_DATETIME)
        self._set_unconfirmed_refreshed_at(refreshed_at=INIT_DATETIME)

    def _set_modified_at(self, *, modified_at: datetime) -> None:
        """Set modified_at to current datetime."""
        self._modified_at = modified_at
        self._set_refreshed_at(refreshed_at=modified_at)

    def _set_refreshed_at(self, *, refreshed_at: datetime) -> None:
        """Set refreshed_at to current datetime."""
        self._refreshed_at = refreshed_at

    def _set_unconfirmed_modified_at(self, *, modified_at: datetime) -> None:
        """Set unconfirmed_modified_at to current datetime."""
        self._unconfirmed_modified_at = modified_at
        self._set_unconfirmed_refreshed_at(refreshed_at=modified_at)

    def _set_unconfirmed_refreshed_at(self, *, refreshed_at: datetime) -> None:
        """Set unconfirmed_refreshed_at to current datetime."""
        self._unconfirmed_refreshed_at = refreshed_at


class BaseDataPoint(CallbackDataPoint, BaseDataPointProtocol):
    """
    Base class for channel-bound data points.

    Extends CallbackDataPoint with channel/device associations and provides
    the foundation for generic, custom, and calculated data point implementations.
    """

    __slots__ = (
        "_cached_dpk",
        "_cached_name",
        "_cached_requires_polling",
        "_channel",
        "_client",
        "_data_point_name_data",
        "_device",
        "_forced_usage",
        "_is_in_multiple_channels",
        "_timer_on_time",
        "_timer_on_time_end",
    )

    _ignore_multiple_channels_for_name: bool = False

    def __init__(
        self,
        *,
        channel: ChannelProtocol,
        unique_id: str,
        is_in_multiple_channels: bool,
    ) -> None:
        """Initialize the data_point."""
        self._channel: Final[ChannelProtocol] = channel
        self._device: Final[DeviceProtocol] = channel.device
        super().__init__(
            unique_id=unique_id,
            central_info=channel.device.central_info,
            event_bus_provider=channel.device.event_bus_provider,
            event_publisher=channel.device.event_publisher,
            task_scheduler=channel.device.task_scheduler,
            paramset_description_provider=channel.device.paramset_description_provider,
            parameter_visibility_provider=channel.device.parameter_visibility_provider,
        )
        self._is_in_multiple_channels: Final = is_in_multiple_channels
        self._client: Final[ClientProtocol] = channel.device.client
        self._forced_usage: DataPointUsage | None = None
        self._data_point_name_data: Final = self._get_data_point_name()
        self._timer_on_time: float | None = None
        self._timer_on_time_end: datetime = INIT_DATETIME

    available: Final = DelegatedProperty[bool](path="_device.available")
    channel: Final = DelegatedProperty[ChannelProtocol](path="_channel", log_context=True)
    device: Final = DelegatedProperty[DeviceProtocol](path="_device")
    full_name: Final = DelegatedProperty[str](path="_data_point_name_data.full_name")
    function: Final = DelegatedProperty[str | None](path="_channel.function")
    is_in_multiple_channels: Final = DelegatedProperty[bool](path="_is_in_multiple_channels")
    name: Final = DelegatedProperty[str](path="_data_point_name_data.name", cached=True)
    name_data: Final = DelegatedProperty[DataPointNameData](path="_data_point_name_data")
    room: Final = DelegatedProperty[str | None](path="_channel.room")
    rooms: Final = DelegatedProperty[set[str]](path="_channel.rooms")
    timer_on_time = DelegatedProperty[float | None](path="_timer_on_time")
    translated_full_name: Final = DelegatedProperty[str](path="_data_point_name_data.translated_full_name")
    translated_name: Final = DelegatedProperty[str](path="_data_point_name_data.translated_name")

    @property
    def timer_on_time_running(self) -> bool:
        """Return if on_time is running."""
        return datetime.now() <= self._timer_on_time_end

    @property
    def usage(self) -> DataPointUsage:
        """Return the data_point usage."""
        return self._get_data_point_usage()

    def force_usage(self, *, forced_usage: DataPointUsage) -> None:
        """Set the data_point usage."""
        self._forced_usage = forced_usage

    def get_and_start_timer(self) -> float | None:
        """Return the on_time and set the end time."""
        if self.timer_on_time_running and self._timer_on_time is not None and self._timer_on_time <= 0:
            self.reset_timer_on_time()
            return -1
        if self._timer_on_time is None:
            self.reset_timer_on_time()
            return None
        on_time = self._timer_on_time
        self._timer_on_time = None
        self._timer_on_time_end = datetime.now() + timedelta(seconds=on_time)
        return on_time

    @abstractmethod
    @inspector(re_raise=False)
    async def load_data_point_value(self, *, call_source: CallSource, direct_call: bool = False) -> None:
        """Initialize the data_point data."""

    async def on_config_changed(self) -> None:
        """Do what is needed on device config change."""

    def reset_timer_on_time(self) -> None:
        """Set the on_time."""
        self._timer_on_time = None
        self._timer_on_time_end = INIT_DATETIME

    def set_timer_on_time(self, *, on_time: float) -> None:
        """Set the on_time."""
        self._timer_on_time = on_time
        self._timer_on_time_end = INIT_DATETIME

    @abstractmethod
    def _get_data_point_name(self) -> DataPointNameData:
        """Generate the name for the data_point."""

    @abstractmethod
    def _get_data_point_usage(self) -> DataPointUsage:
        """Generate the usage for the data_point."""


class BaseParameterDataPoint[
    ParameterT: ParamType,
    InputParameterT: ParamType,
](BaseDataPoint, BaseParameterDataPointProtocol[ParameterT | None]):
    """
    Base class for parameter-backed data points with typed values.

    Provides value handling, unit conversion, validation, and RPC communication
    for data points mapped to Homematic device parameters.
    """

    __slots__ = (
        "_cached__enabled_by_channel_operation_mode",
        "_cached_quantity",
        "_cached_value_behavior",
        "_command_id",
        "_commanded_value",
        "_current_value",
        "_default",
        "_description",
        "_enum_value_is_index",
        "_ignore_on_initial_load",
        "_is_forced_sensor",
        "_is_un_ignored",
        "_last_non_default_value",
        "_max",
        "_min",
        "_multiplier",
        "_operations",
        "_optimistic",
        "_parameter",
        "_paramset_key",
        "_raw_unit",
        "_service",
        "_special",
        "_state_uncertain",
        "_status_dpk",
        "_status_parameter",
        "_status_unsubscriber",
        "_status_value",
        "_status_value_list",
        "_translation",
        "_translation_key",
        "_type",
        "_unconfirmed_value",
        "_unit",
        "_value_translations",
        "_values",
        "_visible",
    )

    def __init__(
        self,
        *,
        channel: ChannelProtocol,
        paramset_key: ParamsetKey,
        parameter: str,
        parameter_data: ParameterData,
        unique_id_prefix: str = "",
    ) -> None:
        """Initialize the data_point."""
        self._paramset_key: Final = paramset_key
        # required for name in BaseDataPoint
        self._parameter: Final[str] = parameter
        self._translation_key: Final[str] = generate_translation_key(name=parameter)
        self._ignore_on_initial_load: Final[bool] = check_ignore_parameter_on_initial_load(parameter=parameter)

        super().__init__(
            channel=channel,
            unique_id=generate_unique_id(
                config_provider=channel.device.config_provider,
                address=channel.address,
                parameter=parameter,
                prefix=unique_id_prefix,
            ),
            is_in_multiple_channels=channel.device.paramset_description_provider.is_in_multiple_channels(
                channel_address=channel.address, parameter=parameter
            ),
        )
        self._is_un_ignored: Final[bool] = self._parameter_visibility_provider.parameter_is_un_ignored(
            channel=channel,
            paramset_key=self._paramset_key,
            parameter=self._parameter,
            custom_only=True,
        )
        self._translation: Final[str | None] = ccu_translations.get_parameter_translation(
            parameter=self._parameter,
            channel_type=channel.type_name,
            locale=channel.device.config_provider.config.locale,
        )
        self._description: Final[str | None] = ccu_translations.get_parameter_help(
            parameter=self._parameter,
            locale=channel.device.config_provider.config.locale,
        )
        self._current_value: ParameterT | None = None
        self._last_non_default_value: ParameterT | None = None
        self._unconfirmed_value: ParameterT | None = None

        # The value commanded last until it is reported, and the number of that command
        self._commanded_value: ParameterT | None = None
        self._command_id: int = 0

        # Optimistic state management
        self._optimistic: Final[OptimisticValueTracker[ParameterT]] = OptimisticValueTracker()

        self._state_uncertain: bool = True
        self._is_forced_sensor: bool = False
        self._assign_parameter_data(parameter_data=parameter_data)
        self._value_translations: Final[dict[str, str | None] | None] = (
            {
                v: ccu_translations.get_parameter_value_translation(
                    parameter=self._parameter,
                    value=v,
                    channel_type=channel.type_name,
                    locale=channel.device.config_provider.config.locale,
                )
                for v in self._values
            }
            if self._values is not None
            else None
        )

        # Initialize STATUS parameter support
        self._status_parameter: str | None = self._detect_status_parameter()
        self._status_value: ParameterStatus | None = None
        self._status_dpk: DataPointKey | None = None
        self._status_value_list: tuple[str, ...] | None = None
        if self._status_parameter:
            self._status_dpk = DataPointKey(
                interface_id=self._device.interface_id,
                channel_address=self._channel.address,
                paramset_key=self._paramset_key,
                parameter=self._status_parameter,
            )
            # Cache the VALUE_LIST for the status parameter
            status_param_data = self._paramset_description_provider.get_parameter_data(
                interface_id=self._device.interface_id,
                channel_address=self._channel.address,
                paramset_key=self._paramset_key,
                parameter=self._status_parameter,
            )
            if status_param_data and (value_list := status_param_data.get("VALUE_LIST")):
                self._status_value_list = tuple(value_list)
            # Subscribe to STATUS parameter updates
            # Note: Subscription happens later after device is fully registered
            self._status_unsubscriber: CallableAny | None = None

    @staticmethod
    def _values_mismatch(*, optimistic: Any, actual: Any) -> bool:
        """Check if optimistic and actual values differ, rounding floats to 2 decimals."""
        if isinstance(optimistic, float) and isinstance(actual, float):
            return round(optimistic, 2) != round(actual, 2)
        return optimistic != actual  # type: ignore[no-any-return]

    default: Final = DelegatedProperty[ParameterT](path="_default")
    description: Final = DelegatedProperty[str | None](path="_description")
    hmtype: Final = DelegatedProperty[ParameterType](path="_type")
    ignore_on_initial_load: Final = DelegatedProperty[bool](path="_ignore_on_initial_load")
    is_forced_sensor: Final = DelegatedProperty[bool](path="_is_forced_sensor")
    is_un_ignored: Final = DelegatedProperty[bool](path="_is_un_ignored")
    last_non_default_value: Final = DelegatedProperty[ParameterT | None](path="_last_non_default_value")
    max: Final = DelegatedProperty[ParameterT](path="_max")
    min: Final = DelegatedProperty[ParameterT](path="_min")
    multiplier: Final = DelegatedProperty[float](path="_multiplier")
    optimistic_previous_value: Final = DelegatedProperty[ParameterT | None](path="_optimistic.previous_value")
    parameter: Final = DelegatedProperty[str](path="_parameter", log_context=True)
    paramset_key: Final = DelegatedProperty[ParamsetKey](path="_paramset_key")
    raw_unit: Final = DelegatedProperty[str | None](path="_raw_unit")
    service: Final = DelegatedProperty[bool](path="_service")
    status: Final = DelegatedProperty[ParameterStatus | None](path="_status_value")
    status_dpk: Final = DelegatedProperty[DataPointKey | None](path="_status_dpk")
    status_parameter: Final = DelegatedProperty[str | None](path="_status_parameter")
    translation: Final = DelegatedProperty[str | None](path="_translation")
    translation_key: Final = DelegatedProperty[str](path="_translation_key")
    unit: Final = DelegatedProperty[str | None](path="_unit")
    value_translations: Final = DelegatedProperty[dict[str, str | None] | None](path="_value_translations")
    values: Final = DelegatedProperty[tuple[str, ...] | None](path="_values")
    visible: Final = DelegatedProperty[bool](path="_visible")

    @property
    def _value(self) -> ParameterT | None:
        """Return the value of the data_point."""
        return self._unconfirmed_value if self._unconfirmed_refreshed_at > self._refreshed_at else self._current_value

    @property
    def category(self) -> DataPointCategory:
        """Return, the category of the data_point."""
        return DataPointCategory.SENSOR if self._is_forced_sensor else self._category

    @property
    def has_events(self) -> bool:
        """Return, if data_point is supports events."""
        return bool(self._operations & Operations.EVENT)

    @property
    def has_status_parameter(self) -> bool:
        """Return if this parameter has a paired STATUS parameter."""
        return self._status_parameter is not None

    @property
    def has_valid_value_type(self) -> bool:
        """
        Check if the current value is valid for this parameter type.

        Returns False if:
        - Value is None and this type doesn't allow None
        - Value type doesn't match parameter type
        """
        # None is only valid for specific cases
        if self._value is None:
            return self._allows_none_value()

        # Type-specific validation
        if self._type == ParameterType.BOOL:
            return isinstance(self._value, bool)
        if self._type in (ParameterType.INTEGER, ParameterType.FLOAT):
            return isinstance(self._value, (int, float))
        if self._type == ParameterType.STRING:
            return isinstance(self._value, str)
        if self._type == ParameterType.ENUM:
            # ENUM can be int (index) or string (value)
            return isinstance(self._value, (int, str))
        if self._type == ParameterType.ACTION:
            # ACTION has no persistent value
            return True

        return True  # Unknown types are considered valid

    @property
    def is_optimistic(self) -> bool:
        """Return True if current value is optimistic (not confirmed by CCU)."""
        return self._optimistic.is_active

    @property
    def is_readable(self) -> bool:
        """Return, if data_point is readable."""
        return bool(self._operations & Operations.READ)

    @property
    def is_status_valid(self) -> bool:
        """Return if the status indicates a valid value (NORMAL, UNKNOWN, or no STATUS parameter)."""
        if self._status_value is None:
            return True
        # UNKNOWN means "not yet known" (e.g., during startup) - treat as valid for is_valid check
        return self._status_value in (ParameterStatus.NORMAL, ParameterStatus.UNKNOWN)

    @property
    def is_unit_fixed(self) -> bool:
        """Return if the unit is fixed."""
        return self._raw_unit != self._unit

    @property
    @override
    def is_valid(self) -> bool:
        """
        Return if the data point has a valid value.

        For parameter-based data points, additionally checks:
        - Value type matches parameter type
        - Value is within allowed range/values
        """
        # Check base validity (refreshed + status)
        if not super().is_valid:
            return False

        # Check value type validity
        if not self.has_valid_value_type:
            return False

        # Check value range
        return self.is_value_in_range

    @property
    def is_value_in_range(self) -> bool:
        """
        Check if the current value is within the allowed range or value list.

        Returns True if:
        - Value is None (handled by has_valid_value_type)
        - Type has no range constraints
        - Value is within min/max bounds (numeric)
        - Value is in the allowed value list (enum)
        """
        if self._value is None:
            return True  # None handling is done in has_valid_value_type

        # ENUM validation
        if self._type == ParameterType.ENUM and self._values is not None:
            if isinstance(self._value, int):
                # Index-based enum (HM devices)
                return 0 <= self._value < len(self._values)
            if isinstance(self._value, str):
                # String-based enum (HmIP devices)
                return self._value in self._values
            return False

        # Numeric range validation
        if self._type in (ParameterType.INTEGER, ParameterType.FLOAT):
            # mypy doesn't understand that _value can't be None here due to check above
            value = cast(int | float, self._value)
            min_val = cast(int | float, self._min) if self._min is not None else None
            max_val = cast(int | float, self._max) if self._max is not None else None
            if min_val is not None and value < min_val:
                return False
            return not (max_val is not None and value > max_val)

        # BOOL, STRING, ACTION have no range constraints
        return True

    @property
    def is_writable(self) -> bool:
        """Return, if data_point is writable."""
        return False if self._is_forced_sensor else bool(self._operations & Operations.WRITE)

    @property
    def optimistic_age(self) -> float | None:
        """Return age of optimistic value in seconds, or None if confirmed."""
        return self._optimistic.age

    @property
    def pending_command_values(self) -> tuple[ParameterT, ...]:
        """
        Return the commanded values that are not reported yet.

        While there are any, the reported value alone does not tell the state: a command can still
        be on its way, or its report is missing.
        """
        return tuple(
            value
            for value in (self._commanded_value, self._optimistic.value, self.unconfirmed_last_value_send)
            if value is not None
        )

    @property
    def state_uncertain(self) -> bool:
        """Return if the state is uncertain."""
        return self._state_uncertain

    @property
    def unconfirmed_last_value_send(self) -> ParameterT:
        """
        Return the unconfirmed value send for the data_point.

        Reads from the in-flight store first (a value is being sent right
        now, before the backend has returned). The in-flight store is
        race-free: it is set synchronously before the first suspend point
        and cleared in a ``finally`` after the backend call, so an echo
        dispatched mid-send sees the target value regardless of timing
        (see #3177).

        Falls back to the regular command tracker, which records confirmed
        sends and is cleared when the CCU echoes a matching value.
        """
        if (in_flight := self._client.in_flight_commands.get(self.dpk)) is not None:
            return cast(ParameterT, in_flight)
        return cast(
            ParameterT,
            self._client.last_value_send_tracker.get_last_value_send(dpk=self.dpk),
        )

    @hm_property(cached=True)
    def _enabled_by_channel_operation_mode(self) -> bool | None:
        """Return, if the data_point/event must be enabled."""
        if self._channel.type_name not in _CONFIGURABLE_CHANNEL:
            return None
        if self._parameter not in KEY_CHANNEL_OPERATION_MODE_VISIBILITY:
            return None
        if (cop := self._channel.operation_mode) is None:
            return None
        return cop in KEY_CHANNEL_OPERATION_MODE_VISIBILITY[self._parameter]

    @hm_property(cached=True)
    def dpk(self) -> DataPointKey:
        """Return data_point key value."""
        return DataPointKey(
            interface_id=self._device.interface_id,
            channel_address=self._channel.address,
            paramset_key=self._paramset_key,
            parameter=self._parameter,
        )

    @hm_property(cached=True)
    def quantity(self) -> Quantity | None:
        """
        Return the semantic quantity of this data point.

        Describes what physical or logical quantity the data point measures
        (e.g., temperature, humidity, voltage). Resolved from parameter name,
        device model, or unit.
        """
        device_model = self._device.model if hasattr(self, "_device") else ""

        # For binary sensors, use dedicated lookup
        if self.category == DataPointCategory.BINARY_SENSOR:
            if q := get_binary_sensor_quantity_by_device_and_param(
                device_model=device_model, parameter=self._parameter
            ):
                return q
            return get_binary_sensor_quantity_by_param(parameter=self._parameter)

        # For sensors/numbers: try device+param override first, then param, then unit fallback
        if metadata := get_quantity_metadata_by_device_and_param(device_model=device_model, parameter=self._parameter):
            return metadata.quantity
        if metadata := get_quantity_metadata_by_param(parameter=self._parameter):
            return metadata.quantity
        if self._unit and (metadata := get_quantity_metadata_by_unit(unit=self._unit)):
            return metadata.quantity
        return None

    @hm_property(cached=True)
    def requires_polling(self) -> bool:
        """Return whether the data_point requires polling."""
        return not self._channel.device.client.capabilities.push_updates or (
            self._channel.device.product_group in (ProductGroup.HM, ProductGroup.HMW)
            and self._paramset_key == ParamsetKey.MASTER
        )

    @hm_property
    def unique_id(self) -> str:
        """Return the unique_id."""
        return f"{self._unique_id}_{DataPointCategory.SENSOR}" if self._is_forced_sensor else self._unique_id

    @hm_property(cached=True)
    def value_behavior(self) -> ValueBehavior | None:
        """
        Return the value behavior of this data point.

        Describes how the numeric value behaves over time:
        - INSTANTANEOUS: Point-in-time reading (temperature, voltage)
        - CUMULATIVE: Running total that may reset (energy counter)
        - MONOTONIC: Running total that only increases (lifetime consumption)
        """
        device_model = self._device.model if hasattr(self, "_device") else ""

        if metadata := get_quantity_metadata_by_device_and_param(device_model=device_model, parameter=self._parameter):
            return metadata.value_behavior
        if metadata := get_quantity_metadata_by_param(parameter=self._parameter):
            return metadata.value_behavior
        if self._unit and (metadata := get_quantity_metadata_by_unit(unit=self._unit)):
            return metadata.value_behavior
        return None

    def apply_optimistic_value(self, *, value: ParameterT) -> None:
        """
        Set optimistic value and schedule rollback.

        This is used by both direct sends and collector-based sends to
        set the optimistic value, publish the update event, and schedule
        the automatic rollback timer.

        Skipped when the data point cannot receive CCU event confirmations:
        - Action categories (ACTION, ACTION_NUMBER, ACTION_SELECT, BUTTON)
        - VALUES parameters without event support (Operations.EVENT not set)
        - Interfaces without RPC callback (CUxD, CCU-Jack): confirmations arrive
          via MQTT with unpredictable latency (often >30s for slow devices like FHT80b),
          causing spurious rollbacks and cascading write loops
        Without confirmations, the rollback timer would always fire after 30s,
        causing spurious log warnings.

        During bursts (rapid successive sends), only the first send captures
        the previous value for rollback. Subsequent sends overwrite the
        optimistic value but keep the original rollback target.
        """
        if self._category in ACTION_DATA_POINT_CATEGORIES or not self.has_events:
            return
        if not self._channel.device.client.capabilities.rpc_callback:
            return
        self._optimistic.apply(value=value, current_value=self._value)
        self.publish_data_point_updated_event()
        self._schedule_optimistic_rollback(timeout=self._central_info.config.timeout_config.optimistic_update_timeout)

    def begin_command(self, *, value: ParameterT) -> int:
        """Note that the value is being commanded, and return the number of the command."""
        self._commanded_value = value
        self._command_id += 1
        return self._command_id

    @abstractmethod
    async def event(self, *, value: Any, received_at: datetime) -> None:
        """Handle event for which this handler has subscribed."""

    def fail_command(self, *, command_id: int, error: str) -> None:
        """Roll back the optimistic value of a failed command, unless a newer command has replaced it."""
        if self.is_latest_command(command_id=command_id):
            self.rollback_optimistic_value(reason="send_error", error=error)
        else:
            self._optimistic.withdraw_send()

    def force_to_sensor(self) -> None:
        """Change the category of the data_point."""
        if self.category == DataPointCategory.SENSOR:
            _LOGGER.debug(
                "Category for %s is already %s. Doing nothing",
                self.full_name,
                DataPointCategory.SENSOR,
            )
            return
        if self.category not in (
            DataPointCategory.NUMBER,
            DataPointCategory.SELECT,
            DataPointCategory.TEXT,
        ):
            _LOGGER.debug(
                "Category %s for %s cannot be changed to %s",
                self.category,
                self.full_name,
                DataPointCategory.SENSOR,
            )
        _LOGGER.debug(
            "Changing the category of %s to %s (read-only)",
            self.full_name,
            DataPointCategory.SENSOR,
        )
        self._is_forced_sensor = True

    def get_command_priority(self) -> CommandPriority:
        """
        Determine command priority for throttling.

        CRITICAL priority is declared at the service-method level via
        ``@bind_collector(priority=CommandPriority.CRITICAL)``.

        Returns:
            CommandPriority.HIGH for interactive user commands.

        """
        return CommandPriority.HIGH

    def get_event_data(self, *, value: Any = None) -> EventData:
        """Get the event_data."""
        return EventData(
            interface_id=self._device.interface_id,
            model=self._device.model,
            device_address=self._device.address,
            channel_no=self._channel.no,
            parameter=self._parameter,
            value=value,
        )

    def has_diverging_command(self, *, value: ParameterT) -> bool:
        """Return if another value than the given one was commanded and is not reported yet."""
        return any(
            self._values_mismatch(optimistic=commanded_value, actual=value)
            for commanded_value in self.pending_command_values
        )

    def is_latest_command(self, *, command_id: int) -> bool:
        """Return if no newer command was issued for this data point."""
        return self._command_id == command_id

    @inspector(re_raise=False)
    async def load_data_point_value(self, *, call_source: CallSource, direct_call: bool = False) -> None:
        """Initialize the data_point data."""
        if (self._ignore_on_initial_load or self._channel.device.ignore_on_initial_load) and call_source in (
            CallSource.HM_INIT,
            CallSource.HA_INIT,
        ):
            # For ignored parameters, only try to load from cache (no per-parameter RPC
            # call). This allows calculated data points to get their values on restart
            # without waking up battery-powered devices.
            if self._paramset_key == ParamsetKey.VALUES:
                # The bulk snapshot is taken during start_clients() and expires after
                # MAX_CACHE_AGE, long before Home Assistant adds its entities. Refresh it
                # instead of giving up: an ignored parameter has no getValue fallback, so
                # the snapshot is its only source of an initial value. A battery sensor
                # whose LOW_BAT does not change again would otherwise stay unset
                # permanently.
                data_cache_provider = self._device.data_cache_provider
                if (
                    await data_cache_provider.refresh_if_expired(interface=self._device.interface)
                    and (
                        cached_value := data_cache_provider.get_data(
                            interface=self._device.interface,
                            channel_address=self._channel.address,
                            parameter=self._parameter,
                        )
                    )
                    != NO_CACHE_ENTRY
                ):
                    self.write_value(value=cached_value, write_at=datetime.now())
            return

        if direct_call is False and hms.changed_within_seconds(last_change=self._refreshed_at):
            return

        # Check, if data_point is readable
        if not self.is_readable:
            return

        value = await self._device.value_cache.get_value(
            dpk=self.dpk,
            call_source=call_source,
            direct_call=direct_call,
        )
        # Load the paired *_STATUS first so the freshly loaded value can be judged
        # before it is written (#3228). Without the status, the getValue fallback's
        # default 0 (e.g. ACTUAL_TEMPERATURE after a CCU restart) is treated as a
        # confirmed reading.
        if (status_dpk := self._status_dpk) is not None:
            await self._load_status_value(status_dpk=status_dpk, call_source=call_source, direct_call=direct_call)
            # After a CCU restart getValue returns the default (e.g. 0 for a
            # not-yet-measured ACTUAL_TEMPERATURE) with status UNKNOWN. Don't
            # overwrite an already known value with that placeholder; keep the last
            # value instead (#3228). Restoring a real value (cover/dimmer LEVEL,
            # #2630) is unaffected: its status stays valid (is_status_valid keeps
            # UNKNOWN valid) and the value is simply retained until a confirmed
            # reading arrives.
            if self._status_value == ParameterStatus.UNKNOWN and self.is_refreshed:
                return
        self.write_value(value=value, write_at=datetime.now())

    async def on_config_changed(self) -> None:
        """Do what is needed on device config change."""
        await super().on_config_changed()

        # update parameter_data
        self.update_parameter_data()
        # reload master data
        if self.is_readable and self._paramset_key == ParamsetKey.MASTER:
            await self.load_data_point_value(call_source=CallSource.MANUAL_OR_SCHEDULED, direct_call=True)

    def rollback_optimistic_value(self, *, reason: str, error: str | None = None) -> None:
        """
        Rollback optimistic value to previous confirmed value.

        Args:
            reason: Reason for rollback (e.g., "timeout", "send_error", "mismatch")
            error: Error message (if reason is send_error)

        This method:
        1. Logs the rollback with details
        2. Clears optimistic state
        3. Restores previous confirmed value
        4. Publishes data_point_updated event (UI reverts)
        5. Publishes rollback event for user notification (Step 1.7)

        """
        if not self._optimistic.is_active:
            return  # Already rolled back or confirmed

        # Log rollback with age
        age = self._optimistic.age or 0.0
        _LOGGER.warning(
            i18n.tr(
                key="log.model.data_point.optimistic_rollback",
                full_name=self.full_name,
                reason=reason,
                age=age,
            )
        )

        # Rollback optimistic state
        rolled_back_value, restored_value = self._optimistic.rollback()

        # Clear unconfirmed value so it cannot override the restored value
        self._reset_unconfirmed_value()

        # Restore previous value
        self._current_value = restored_value

        # Publish event (Home Assistant UI reverts)
        self.publish_data_point_updated_event()

        # Publish rollback event for user notification
        self._publish_rollback_event(
            reason=reason,
            rolled_back_value=rolled_back_value,
            restored_value=restored_value,
            error=error,
            age_seconds=age,
        )

    def set_last_non_default_value(self, *, value: ParameterT | None) -> None:
        """Set the last non default value."""
        self._last_non_default_value = value

    def update_parameter_data(self) -> None:
        """Update parameter data."""
        if parameter_data := self._paramset_description_provider.get_parameter_data(
            interface_id=self._device.interface_id,
            channel_address=self._channel.address,
            paramset_key=self._paramset_key,
            parameter=self._parameter,
        ):
            self._assign_parameter_data(parameter_data=parameter_data)

    def update_status(self, *, status_value: int | str) -> None:
        """Update the status from a STATUS parameter event only if changed."""
        new_status: ParameterStatus | None = None
        # Backend may send integer indices - convert using cached VALUE_LIST
        if (
            isinstance(status_value, int)
            and self._status_value_list
            and 0 <= status_value < len(self._status_value_list)
        ):
            status_value = self._status_value_list[status_value]
        if isinstance(status_value, str) and status_value in ParameterStatus.__members__:
            new_status = ParameterStatus(status_value)

        if new_status is None:
            _LOGGER.debug(  # i18n-log: ignore
                "UPDATE_STATUS: Invalid status value %s for %s, ignoring",
                status_value,
                self.full_name,
            )
            return

        # Only update and notify if status actually changed
        if self._status_value == new_status:
            return

        self._status_value = new_status
        self.publish_data_point_updated_event()

    def withdraw_command(self, *, command_id: int) -> None:
        """Drop the optimistic value of a command that a newer one has replaced before it was carried out."""
        if not self.is_latest_command(command_id=command_id):
            self._optimistic.withdraw_send()
            return
        if self._optimistic.is_active:
            self._optimistic.rollback()
            self.publish_data_point_updated_event()

    def write_unconfirmed_value(self, *, value: Any, write_at: datetime) -> None:
        """Update the unconfirmed value of the data point."""
        self._reset_unconfirmed_value()

        old_value = self._value
        temp_value = self._convert_value(value=value)
        if old_value == temp_value:
            self._set_unconfirmed_refreshed_at(refreshed_at=write_at)
        else:
            self._set_unconfirmed_modified_at(modified_at=write_at)
            self._state_uncertain = True
        self._unconfirmed_value = temp_value
        self.publish_data_point_updated_event(old_value=old_value, new_value=temp_value)

    def write_value(self, *, value: Any, write_at: datetime) -> tuple[ParameterT | None, ParameterT | None]:
        """Update value of the data_point."""
        self._reset_unconfirmed_value()

        old_value = self._current_value
        if value == NO_CACHE_ENTRY:
            if self.refreshed_at != INIT_DATETIME:
                self._state_uncertain = True
                self.publish_data_point_updated_event(old_value=old_value, new_value=None)
            return (old_value, None)

        # Validate the converted value
        if (new_value := self._convert_value(value=value)) is not None:
            # Check range for numeric types
            if self._type in (ParameterType.INTEGER, ParameterType.FLOAT):
                # mypy doesn't understand that new_value can't be None here
                val = cast(int | float, new_value)
                min_val = cast(int | float, self._min) if self._min is not None else None
                max_val = cast(int | float, self._max) if self._max is not None else None
                if min_val is not None and val < min_val:
                    _LOGGER.debug(
                        i18n.tr(
                            key="log.model.data_point.value_below_minimum",
                            value=new_value,
                            minimum=self._min,
                            interface_id=self._device.interface_id,
                            channel_address=self._channel.address,
                            parameter=self._parameter,
                        )
                    )
                    # Don't reject, but mark as potentially invalid
                elif max_val is not None and val > max_val:
                    _LOGGER.debug(
                        i18n.tr(
                            key="log.model.data_point.value_above_maximum",
                            value=new_value,
                            maximum=self._max,
                            interface_id=self._device.interface_id,
                            channel_address=self._channel.address,
                            parameter=self._parameter,
                        )
                    )
            # Check enum values
            elif self._type == ParameterType.ENUM and self._values:
                if isinstance(new_value, int):
                    if new_value < 0 or new_value >= len(self._values):
                        _LOGGER.debug(
                            i18n.tr(
                                key="log.model.data_point.enum_index_out_of_range",
                                index=new_value,
                                interface_id=self._device.interface_id,
                                channel_address=self._channel.address,
                                parameter=self._parameter,
                            )
                        )
                elif isinstance(new_value, str) and new_value not in self._values:
                    _LOGGER.debug(
                        i18n.tr(
                            key="log.model.data_point.enum_value_not_in_list",
                            value=new_value,
                            interface_id=self._device.interface_id,
                            channel_address=self._channel.address,
                            parameter=self._parameter,
                        )
                    )
        if self._commanded_value is not None and not self._values_mismatch(
            optimistic=self._commanded_value, actual=new_value
        ):
            self._commanded_value = None
        if old_value == new_value:
            self._set_refreshed_at(refreshed_at=write_at)
        else:
            self._set_modified_at(modified_at=write_at)
            self._current_value = new_value
            # Track last user value: store new value only if it differs from default
            # This is used for "restore last value" scenarios (e.g., dimmer brightness).
            # While a sent value is unconfirmed, a differing value is an intermediate
            # one on the way to it (e.g. a dimmer ramp) and is not tracked (#3445).
            if new_value != self._default and (
                (pending := self.unconfirmed_last_value_send) is None or pending == new_value
            ):
                self._last_non_default_value = new_value
        self._state_uncertain = False
        self.publish_data_point_updated_event(old_value=old_value, new_value=new_value)
        return (old_value, new_value)

    def _allows_none_value(self) -> bool:
        """
        Determine if None is a valid value for this parameter.

        Returns True only for:
        - ACTION type parameters (no persistent value)
        - Parameters explicitly marked as optional
        - Specific known optional parameters (e.g., LEVEL_2 for blinds without slats)
        """
        # ACTION types don't have persistent values
        if self._type == ParameterType.ACTION:
            return True

        # Check if parameter is in the known optional list
        if self._parameter in _OPTIONAL_PARAMETERS:
            return True

        # Check SPECIAL field for optional marker
        # All other cases: None is not valid
        return bool(self._special and self._special.get("OPTIONAL"))

    def _assign_parameter_data(self, *, parameter_data: ParameterData) -> None:
        """Assign parameter data to instance variables."""
        self._type: ParameterType = ParameterType(parameter_data["TYPE"])
        self._values = tuple(parameter_data["VALUE_LIST"]) if parameter_data.get("VALUE_LIST") else None
        # Determine if ENUM values should be sent as index (int) or string.
        # HM devices use an index as MIN → send as index. The CCU returns that index as a
        # string for some devices (e.g. "0" for the HM-CC-VG-1 heating group).
        # HmIP devices use a value list entry as MIN → send as string.
        raw_min = parameter_data["MIN"]
        self._enum_value_is_index: bool = (
            self._type == ParameterType.ENUM
            and self._values is not None
            and (
                isinstance(raw_min, int)
                or (isinstance(raw_min, str) and raw_min.isdigit() and raw_min not in self._values)
            )
        )
        self._max: ParameterT = self._convert_value(value=parameter_data["MAX"])
        self._min: ParameterT = self._convert_value(value=raw_min)
        self._default: ParameterT = self._convert_value(value=parameter_data.get("DEFAULT")) or self._min
        flags: int = parameter_data["FLAGS"]
        self._visible: bool = flags & Flag.VISIBLE == Flag.VISIBLE
        self._service: bool = flags & Flag.SERVICE == Flag.SERVICE
        self._operations: int = parameter_data["OPERATIONS"]
        self._special: Mapping[str, Any] | None = parameter_data.get("SPECIAL")
        self._raw_unit: str | None = parameter_data.get("UNIT")
        self._unit: str | None = self._cleanup_unit(raw_unit=self._raw_unit)
        self._multiplier: float = self._get_multiplier(raw_unit=self._raw_unit)

    def _cleanup_unit(self, *, raw_unit: str | None) -> str | None:
        """Replace given unit."""
        if new_unit := _FIX_UNIT_BY_PARAM.get(self._parameter):
            return new_unit
        if not raw_unit:
            return None
        for check, fix in _FIX_UNIT_REPLACE.items():
            if check in raw_unit:
                return fix
        return raw_unit

    def _convert_value(self, *, value: Any) -> ParameterT:
        """Convert to value to ParameterT."""
        if value is None:
            return None  # type: ignore[return-value]
        # Handle empty strings from CCU for numeric types (e.g., "" for LEVEL_2 when no slats)
        if value == "" and self._type in (ParameterType.FLOAT, ParameterType.INTEGER):
            return None  # type: ignore[return-value]
        try:
            if (
                self._type == ParameterType.BOOL
                and self._values is not None
                and value is not None
                and isinstance(value, str)
            ):
                return cast(
                    ParameterT,
                    convert_value(
                        value=self._values.index(value),
                        target_type=self._type,
                        value_list=self.values,
                    ),
                )
            return cast(ParameterT, convert_value(value=value, target_type=self._type, value_list=self.values))
        except ValueError, TypeError, OverflowError:  # pragma: no cover
            _LOGGER.debug(
                "CONVERT_VALUE: conversion failed for %s, %s, %s",
                self._device.interface_id,
                self._channel.address,
                self._parameter,
            )
            return None  # type: ignore[return-value]

    def _detect_status_parameter(self) -> str | None:
        """
        Detect the paired STATUS parameter name if it exists.

        Return the STATUS parameter name (e.g., "LEVEL_STATUS" for "LEVEL")
        if it exists in the paramset description, None otherwise.
        """
        status_param = f"{self._parameter}_STATUS"
        try:
            if self._paramset_description_provider.has_parameter(
                interface_id=self._device.interface_id,
                channel_address=self._channel.address,
                paramset_key=self._paramset_key,
                parameter=status_param,
            ):
                return status_param
        except AttributeError, KeyError:
            # has_parameter not available or lookup failed
            pass
        return None

    def _get_multiplier(self, *, raw_unit: str | None) -> float:
        """Replace given unit."""
        if not raw_unit:
            return DEFAULT_MULTIPLIER
        if multiplier := _MULTIPLIER_UNIT.get(raw_unit):
            return multiplier
        return DEFAULT_MULTIPLIER

    @override
    def _get_path_data(self) -> PathData:
        """Return the path data of the data_point."""
        return DataPointPathData(
            interface=self._device.client.interface,
            address=self._device.address,
            channel_no=self._channel.no,
            kind=self._parameter,
        )

    @override
    def _get_signature(self) -> str:
        """Return the signature of the data_point."""
        return f"{self._category}/{self._channel.device.model}/{self._parameter}"

    def _get_value(self) -> ParameterT | None:
        """
        Return the value for readings with optimistic priority.

        Priority:
        1. Optimistic value (if pending confirmation)
        2. Confirmed value from DataCache (_value)

        Subclasses like DpSelect, DpSensor, DpBinarySensor override this to:
        - Convert integer indices to string values from VALUE_LIST
        - Apply value converters (e.g., RSSI negation)
        - Return defaults when value is None
        """
        if self._optimistic.is_active:
            return self._optimistic.value
        return self._value

    async def _load_status_value(self, *, status_dpk: DataPointKey, call_source: CallSource, direct_call: bool) -> None:
        """Load the paired ``*_STATUS`` value so the value's validity can be judged on init (#3228)."""
        status_value = await self._device.value_cache.get_value(
            dpk=status_dpk,
            call_source=call_source,
            direct_call=direct_call,
        )
        if status_value is not None and status_value != NO_CACHE_ENTRY:
            self.update_status(status_value=status_value)

    def _publish_rollback_event(
        self,
        *,
        reason: str,
        rolled_back_value: Any,
        restored_value: Any,
        error: str | None,
        age_seconds: float,
    ) -> None:
        """
        Publish rollback event for Home Assistant notification.

        Args:
            reason: Reason for rollback (RollbackReason enum value)
            rolled_back_value: Value that was rolled back
            restored_value: Value that was restored
            error: Error message (if reason is send_error)
            age_seconds: Age of optimistic value when rolled back

        """

        event = OptimisticRollbackEvent(
            timestamp=datetime.now(),
            dpk=self.dpk,
            reason=reason,
            rolled_back_value=rolled_back_value,
            restored_value=restored_value,
            error=error,
            age_seconds=age_seconds,
            device_name=self._device.name,
        )

        self._event_bus_provider.event_bus.publish_sync(event=event)

    def _register_status_listener(self) -> None:
        """
        Register listener for STATUS parameter updates.

        Note: Currently not implemented due to protocol limitations.
        STATUS updates would need to be triggered externally.
        """

    def _reset_unconfirmed_value(self) -> None:
        """Reset the unconfirmed value storage."""
        self._unconfirmed_value = None
        self._reset_unconfirmed_timestamps()

    def _schedule_optimistic_rollback(self, *, timeout: float) -> None:
        """
        Schedule rollback if CCU confirmation doesn't arrive.

        Args:
            timeout: Rollback timeout in seconds (default: 30s)

        The rollback timer is automatically cancelled when:
        - CCU confirms the value via event()
        - A new optimistic value is set (overrides previous timer)
        - Rollback is executed (timer fires or error occurs)

        """
        self._optimistic.schedule_rollback(
            timeout=timeout,
            callback=partial(self.rollback_optimistic_value, reason="timeout", error=None),
        )

    def _set_value(self, value: ParameterT) -> None:  # kwonly: disable
        """Set the local value."""
        self.write_value(value=value, write_at=datetime.now())

    def _unregister_status_listener(self) -> None:
        """Unregister STATUS parameter listener."""
        if self._status_unsubscriber:
            self._status_unsubscriber()
            self._status_unsubscriber = None

    def __get_value_proxy(self) -> ParameterT | None:
        """
        Proxy method for the value property getter.

        This indirection is necessary because _GenericProperty(fget=method) binds the
        method at class definition time, bypassing MRO. By calling self._get_value()
        here, we ensure subclass overrides of _get_value() are properly invoked.
        """
        return self._get_value()

    value: _GenericProperty[ParameterT | None, ParameterT] = _GenericProperty(fget=__get_value_proxy, fset=_set_value)


BaseParameterDataPointAny: TypeAlias = BaseParameterDataPoint[Any, Any]


def is_superseded_result(*, sent_values: set[DP_KEY_VALUE], parameters: Collection[str]) -> bool:
    """
    Return if a command returned no sent values because a newer command has replaced it.

    A combined parameter can be sent without its content being known, which returns no values either.
    """
    return not sent_values and not any(parameter in CONVERTABLE_PARAMETERS for parameter in parameters)


class CallParameterCollector:
    """Create a Paramset based on given generic data point."""

    __slots__ = (
        "_client",
        "_collected_data_points",
        "_paramsets",
        "_priority",
    )

    def __init__(self, *, client: ValueAndParamsetOperationsProtocol, priority: CommandPriority | None = None) -> None:
        """Initialize the generator."""
        self._client: Final[ValueAndParamsetOperationsProtocol] = client
        # {"VALUES": {50: {"00021BE9957782:3": {"STATE3": True}}}}
        self._paramsets: Final[dict[ParamsetKey, dict[int, dict[str, dict[str, Any]]]]] = {}
        self._priority: CommandPriority | None = priority
        # Track data points for deferred optimistic updates and retry overrides
        self._collected_data_points: Final[list[tuple[BaseParameterDataPointAny, Any, bool | None]]] = []

    def add_data_point(
        self,
        *,
        data_point: BaseParameterDataPointAny,
        value: Any,
        collector_order: int,
        retry: bool | None = None,
    ) -> None:
        """Add a generic data_point."""
        self._collected_data_points.append((data_point, value, retry))
        if data_point.paramset_key not in self._paramsets:
            self._paramsets[data_point.paramset_key] = {}
        if collector_order not in self._paramsets[data_point.paramset_key]:
            self._paramsets[data_point.paramset_key][collector_order] = {}
        if data_point.channel.address not in self._paramsets[data_point.paramset_key][collector_order]:
            self._paramsets[data_point.paramset_key][collector_order][data_point.channel.address] = {}
        self._paramsets[data_point.paramset_key][collector_order][data_point.channel.address][data_point.parameter] = (
            value
        )
        # Track highest priority across all collected data points
        dp_priority = data_point.get_command_priority()
        if self._priority is None or dp_priority.value < self._priority.value:
            self._priority = dp_priority

    async def send_data(self, *, wait_for_callback: int | None) -> set[DP_KEY_VALUE]:
        """
        Send data to the backend.

        The paramsets of a collector form one command. If one of them fails or is replaced by a
        newer command, the remaining ones are not sent.
        """
        # Apply deferred optimistic updates before sending
        commands: dict[DataPointKey, tuple[BaseParameterDataPointAny, int]] = {}
        for dp, value, _retry in self._collected_data_points:
            commands[dp.dpk] = (dp, dp.begin_command(value=value))
            dp.apply_optimistic_value(value=value)

        # Determine retry: use explicit override if any was provided, otherwise derive from _retryable.
        # An explicit retry=True from any data point enables retry for the entire batch.
        if explicit_retries := [r for _, _, r in self._collected_data_points if r is not None]:
            retry = any(explicit_retries)
        elif self._collected_data_points:
            retry = all(getattr(dp, "_retryable", True) for dp, _, _ in self._collected_data_points)
        else:
            retry = True

        # Read purge_addresses from context if available
        ctx = get_request_context()
        purge_addresses: frozenset[str] = (
            ctx.extra.get(CONTEXT_KEY_PURGE_ADDRESSES, frozenset()) if ctx else frozenset()
        )

        dpk_values: set[DP_KEY_VALUE] = set()
        priority = self._priority if self._priority is not None else CommandPriority.HIGH
        pending = [
            (paramset_key, channel_address, paramset)
            for paramset_key, paramsets in self._paramsets.items()
            for _, paramset_no in sorted(paramsets.items())
            for channel_address, paramset in paramset_no.items()
        ]
        is_first = True
        while pending:
            paramset_key, channel_address, paramset = pending[0]
            if not is_first and not self._is_latest_command(commands=commands, paramset=pending[0]):
                break
            try:
                sent_values = await self._send_paramset(
                    channel_address=channel_address,
                    paramset_key=paramset_key,
                    paramset=paramset,
                    wait_for_callback=wait_for_callback,
                    priority=priority,
                    purge_addresses=purge_addresses,
                    retry=retry,
                )
            except Exception as err:
                # Roll back optimistic values immediately on send error (after all retries
                # are exhausted). Mirrors the direct-send path in GenericDataPoint.send_value;
                # without this the optimistic value would linger until the 30s timeout (#3238).
                for dp, command_id in self._get_commands(commands=commands, paramsets=pending):
                    dp.fail_command(command_id=command_id, error=str(err))
                raise
            if is_superseded_result(sent_values=sent_values, parameters=paramset):
                break
            dpk_values.update(sent_values)
            del pending[0]
            is_first = False
        for dp, command_id in self._get_commands(commands=commands, paramsets=pending):
            dp.withdraw_command(command_id=command_id)
        return dpk_values

    def _get_commands(
        self,
        *,
        commands: Mapping[DataPointKey, tuple[BaseParameterDataPointAny, int]],
        paramsets: Sequence[tuple[ParamsetKey, str, Mapping[str, Any]]],
    ) -> tuple[tuple[BaseParameterDataPointAny, int], ...]:
        """Return the commands of the data points contained in the paramsets."""
        return tuple(
            (dp, command_id)
            for dp, command_id in commands.values()
            if any(
                dp.channel.address == channel_address and dp.paramset_key == paramset_key and dp.parameter in paramset
                for paramset_key, channel_address, paramset in paramsets
            )
        )

    def _is_latest_command(
        self,
        *,
        commands: Mapping[DataPointKey, tuple[BaseParameterDataPointAny, int]],
        paramset: tuple[ParamsetKey, str, Mapping[str, Any]],
    ) -> bool:
        """Return if no newer command was issued for a data point of the paramset."""
        return all(
            dp.is_latest_command(command_id=command_id)
            for dp, command_id in self._get_commands(commands=commands, paramsets=(paramset,))
        )

    async def _send_paramset(
        self,
        *,
        channel_address: str,
        paramset_key: ParamsetKey,
        paramset: dict[str, Any],
        wait_for_callback: int | None,
        priority: CommandPriority,
        purge_addresses: frozenset[str],
        retry: bool = True,
    ) -> set[DP_KEY_VALUE]:
        """Send a single paramset via set_value or put_paramset."""
        if len(paramset) == 1:
            parameter, value = next(iter(paramset.items()))
            if purge_addresses:
                return await self._client.set_value(
                    channel_address=channel_address,
                    paramset_key=paramset_key,
                    parameter=parameter,
                    value=value,
                    wait_for_callback=wait_for_callback,
                    priority=priority,
                    purge_addresses=purge_addresses,
                    retry=retry,
                )
            return await self._client.set_value(
                channel_address=channel_address,
                paramset_key=paramset_key,
                parameter=parameter,
                value=value,
                wait_for_callback=wait_for_callback,
                priority=priority,
                retry=retry,
            )
        if purge_addresses:
            return await self._client.put_paramset(
                channel_address=channel_address,
                paramset_key_or_link_address=paramset_key,
                values=paramset,
                wait_for_callback=wait_for_callback,
                priority=priority,
                purge_addresses=purge_addresses,
                retry=retry,
            )
        return await self._client.put_paramset(
            channel_address=channel_address,
            paramset_key_or_link_address=paramset_key,
            values=paramset,
            wait_for_callback=wait_for_callback,
            priority=priority,
            retry=retry,
        )


@overload
def bind_collector[CallableBC: CallableAny](  # kwonly: disable
    func: CallableBC,
    *,
    wait_for_callback: int | None = WAIT_FOR_CALLBACK,
    enabled: bool = True,
    log_level: int = logging.ERROR,
    scope: ServiceScope = ...,
    priority: CommandPriority | None = None,
) -> CallableBC: ...


@overload
def bind_collector[CallableBC: CallableAny](  # kwonly: disable
    *,
    wait_for_callback: int | None = WAIT_FOR_CALLBACK,
    enabled: bool = True,
    log_level: int = logging.ERROR,
    scope: ServiceScope = ...,
    priority: CommandPriority | None = None,
) -> Callable[[CallableBC], CallableBC]: ...


def bind_collector[CallableBC: CallableAny](  # noqa: C901 - decorator factory with both @bind_collector and @bind_collector(...) shapes, sync+async wrappers, and priority/throttle handling; splitting harms locality  # kwonly: disable
    func: CallableBC | None = None,
    *,
    wait_for_callback: int | None = WAIT_FOR_CALLBACK,
    enabled: bool = True,
    log_level: int = logging.ERROR,
    scope: ServiceScope = ServiceScope.EXTERNAL,
    priority: CommandPriority | None = None,
) -> Callable[[CallableBC], CallableBC] | CallableBC:
    """
    Decorate function to automatically add collector if not set.

    Usage:
    - With parentheses: `@bind_collector()`
    - Without parentheses: `@bind_collector`

    Additionally, thrown exceptions are logged.

    Args:
        func: Function to decorate (when used without parameters).
        wait_for_callback: Time to wait for callback after sending data.
        enabled: Whether the collector binding is enabled.
        log_level: Logging level for exceptions.
        scope: The scope of this service method (see ServiceScope enum).
            EXTERNAL: Methods for external consumers (HA) - user-invokable commands.
                Appears in service_method_names.
            INTERNAL: Infrastructure methods for library operation.
                Does NOT appear in service_method_names.
        priority: Minimum command priority for this service method.
            Acts as a floor -- individual data points can still elevate the
            priority higher, but never below this value.

    """

    def bind_decorator(func: CallableBC) -> CallableBC:  # noqa: C901 - inner decorator defines an async wrapper covering enabled/disabled paths, caller-provided vs auto-created collector, and exception routing at the service boundary
        """Decorate function to automatically add collector if not set."""
        # Inspect the function signature to find where 'collector' parameter is located.
        # It can be either a positional argument (in spec.args) or keyword-only.
        spec = getfullargspec(func)
        if _COLLECTOR_ARGUMENT_NAME in spec.args:
            argument_index: int | None = spec.args.index(_COLLECTOR_ARGUMENT_NAME)
        else:
            # collector is keyword-only or doesn't exist
            argument_index = None

        @wraps(func)
        async def bind_wrapper(*args: Any, **kwargs: Any) -> Any:
            """
            Wrap method to add collector.

            Context variable pattern for nested service calls:
                RequestContext tracks whether we're already inside a service call.
                This prevents nested calls from creating duplicate collectors and
                ensures errors are only logged at the outermost boundary.

            Algorithm:
                1. Set RequestContext if not already in service (track via token)
                2. Check if collector already exists in args or kwargs
                3. If no collector exists, create one and inject into kwargs
                4. Execute the wrapped function
                5. If we created the collector, send batched data
                6. Reset context variable on exit (success or exception)
            """
            # Context variable management: Track if this is the outermost service call.
            # The token allows us to reset exactly to the previous state on exit.
            token: Token[RequestContext | None] | None = None
            if not is_in_service():
                ctx = RequestContext(operation=f"service:{func.__name__}")
                if priority is not None:
                    extra: dict[str, Any] = {CONTEXT_KEY_PRIORITY: priority}
                    if priority == CommandPriority.CRITICAL:
                        cdp = args[0]
                        if callable(getattr(cdp, "get_channel_group_addresses", None)):
                            extra[CONTEXT_KEY_PURGE_ADDRESSES] = cdp.get_channel_group_addresses()
                    ctx = ctx.with_extra(**extra)
                token = set_request_context(ctx=ctx)
            try:
                # Short-circuit if collector binding is disabled
                if not enabled:
                    return_value = await func(*args, **kwargs)
                    if token:
                        reset_request_context(token=token)
                    return return_value

                # Detect if a collector was already provided by the caller.
                # Check both positional args (by index) and keyword args.
                try:
                    collector_exists = (
                        argument_index is not None and len(args) > argument_index and args[argument_index] is not None
                    ) or kwargs.get(_COLLECTOR_ARGUMENT_NAME) is not None
                except IndexError, TypeError:
                    # Fallback: only check kwargs if positional check fails
                    collector_exists = kwargs.get(_COLLECTOR_ARGUMENT_NAME) is not None

                if collector_exists:
                    # Collector provided by caller - they handle send_data()
                    return_value = await func(*args, **kwargs)
                    if token:
                        reset_request_context(token=token)
                    return return_value

                # No collector provided - create one automatically.
                # args[0] is 'self' (the data point), which has channel.device.client
                collector = CallParameterCollector(client=args[0].channel.device.client, priority=priority)
                kwargs[_COLLECTOR_ARGUMENT_NAME] = collector
                return_value = await func(*args, **kwargs)
                # Send batched commands after function completes successfully
                await collector.send_data(wait_for_callback=wait_for_callback)
            except BaseHomematicException as bhexc:
                if token:
                    reset_request_context(token=token)
                if not is_in_service() and log_level > logging.NOTSET:
                    context_obj = args[0]
                    logger = logging.getLogger(context_obj.__module__)
                    log_context = context_obj.log_context if isinstance(context_obj, LogContextMixin) else None
                    # Reuse centralized boundary logging to ensure consistent 'extra' structure
                    log_boundary_error(
                        logger=logger,
                        boundary="service",
                        action=func.__name__,
                        err=bhexc,
                        level=log_level,
                        log_context=log_context,
                    )
                # Re-raise domain-specific exceptions so callers and tests can handle them
                raise
            else:
                if token:
                    reset_request_context(token=token)
                return return_value

        if scope == ServiceScope.EXTERNAL:
            setattr(bind_wrapper, "lib_service", True)
        return cast(CallableBC, bind_wrapper)

    # If used without parentheses: @bind_collector
    if func is not None:
        return bind_decorator(func)
    # If used with parentheses: @bind_collector(...)
    return bind_decorator
