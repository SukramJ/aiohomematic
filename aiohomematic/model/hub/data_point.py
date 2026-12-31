# SPDX-License-Identifier: MIT
# Copyright (c) 2021-2026
"""Module for AioHomematic hub data points."""

from datetime import datetime
from typing import Any, Final, override

from slugify import slugify

from aiohomematic import i18n
from aiohomematic.const import (
    PROGRAM_ADDRESS,
    SYSVAR_ADDRESS,
    SYSVAR_TYPE,
    HubData,
    HubValueType,
    ProgramData,
    SystemVariableData,
)
from aiohomematic.decorators import inspector
from aiohomematic.exceptions import ClientException
from aiohomematic.interfaces import (
    CentralInfoProtocol,
    ChannelLookupProtocol,
    ChannelProtocol,
    ConfigProviderProtocol,
    EventBusProviderProtocol,
    EventPublisherProtocol,
    GenericHubDataPointProtocol,
    GenericProgramDataPointProtocol,
    GenericSysvarDataPointProtocol,
    HubDataFetcherProtocol,
    ParameterVisibilityProviderProtocol,
    ParamsetDescriptionProviderProtocol,
    PrimaryClientProviderProtocol,
    TaskSchedulerProtocol,
)
from aiohomematic.model.data_point import CallbackDataPoint
from aiohomematic.model.support import (
    PathData,
    ProgramPathData,
    SysvarPathData,
    generate_translation_key,
    generate_unique_id,
    get_hub_data_point_name_data,
)
from aiohomematic.property_decorators import DelegatedProperty
from aiohomematic.support import parse_sys_var


class GenericHubDataPoint(CallbackDataPoint, GenericHubDataPointProtocol):
    """Class for a Homematic system variable."""

    __slots__ = (
        "_channel",
        "_description",
        "_enabled_default",
        "_legacy_name",
        "_name_data",
        "_primary_client_provider",
        "_state_uncertain",
    )

    def __init__(
        self,
        *,
        config_provider: ConfigProviderProtocol,
        central_info: CentralInfoProtocol,
        event_bus_provider: EventBusProviderProtocol,
        event_publisher: EventPublisherProtocol,
        task_scheduler: TaskSchedulerProtocol,
        paramset_description_provider: ParamsetDescriptionProviderProtocol,
        parameter_visibility_provider: ParameterVisibilityProviderProtocol,
        channel_lookup: ChannelLookupProtocol,
        primary_client_provider: PrimaryClientProviderProtocol,
        address: str,
        data: HubData,
    ) -> None:
        """Initialize the data_point."""
        unique_id: Final = generate_unique_id(
            config_provider=config_provider,
            address=address,
            parameter=self._routing_key_parameter(data=data),
        )
        self._legacy_name = data.legacy_name
        self._channel = channel_lookup.identify_channel(text=data.legacy_name)
        self._name_data: Final = get_hub_data_point_name_data(
            channel=self._channel, legacy_name=data.legacy_name, central_name=central_info.name
        )
        self._description = data.description
        super().__init__(
            unique_id=unique_id,
            central_info=central_info,
            event_bus_provider=event_bus_provider,
            event_publisher=event_publisher,
            task_scheduler=task_scheduler,
            paramset_description_provider=paramset_description_provider,
            parameter_visibility_provider=parameter_visibility_provider,
        )
        self._enabled_default: Final = data.enabled_default
        self._state_uncertain: bool = True
        self._primary_client_provider: Final = primary_client_provider

    @staticmethod
    def _routing_key_parameter(*, data: HubData) -> str:
        """
        Return the parameter slot of this data point's routing key.

        The slug of the display name, which is right for the hub data points
        whose name is a module constant — alarm and service messages, the
        inbox, metrics, connectivity, install mode. None of those can be
        renamed, so none of them can be re-keyed.

        System variables and programs can be renamed in the CCU WebUI, and
        both carry a stable id, so they override this. See
        :meth:`GenericSysvarDataPoint._routing_key_parameter`.
        """
        return slugify(data.legacy_name)

    available = DelegatedProperty[bool](path="_central_info.available")
    channel: Final = DelegatedProperty[ChannelProtocol | None](path="_channel")
    description: Final = DelegatedProperty[str | None](path="_description")
    enabled_default: Final = DelegatedProperty[bool](path="_enabled_default")
    full_name: Final = DelegatedProperty[str](path="_name_data.full_name")
    legacy_name: Final = DelegatedProperty[str | None](path="_legacy_name")
    name: Final = DelegatedProperty[str](path="_name_data.name")
    state_uncertain: Final = DelegatedProperty[bool](path="_state_uncertain")

    @property
    def translation_key(self) -> str:
        """Return translation key for Home Assistant."""
        return generate_translation_key(name=self._category.value)

    @override
    def _get_signature(self) -> str:
        """Return the signature of the data_point."""
        return f"{self._category}/{self.name}"


class GenericSysvarDataPoint(GenericHubDataPoint, GenericSysvarDataPointProtocol):
    """Class for a Homematic system variable."""

    __slots__ = (
        "_current_value",
        "_data_type",
        "_max",
        "_min",
        "_previous_value",
        "_unconfirmed_value",
        "_unit",
        "_values",
        "_vid",
    )

    _is_extended = False

    def __init__(
        self,
        *,
        config_provider: ConfigProviderProtocol,
        central_info: CentralInfoProtocol,
        event_bus_provider: EventBusProviderProtocol,
        event_publisher: EventPublisherProtocol,
        task_scheduler: TaskSchedulerProtocol,
        paramset_description_provider: ParamsetDescriptionProviderProtocol,
        parameter_visibility_provider: ParameterVisibilityProviderProtocol,
        channel_lookup: ChannelLookupProtocol,
        primary_client_provider: PrimaryClientProviderProtocol,
        data: SystemVariableData,
    ) -> None:
        """Initialize the data_point."""
        self._vid: Final = data.vid
        super().__init__(
            config_provider=config_provider,
            central_info=central_info,
            event_bus_provider=event_bus_provider,
            event_publisher=event_publisher,
            task_scheduler=task_scheduler,
            paramset_description_provider=paramset_description_provider,
            parameter_visibility_provider=parameter_visibility_provider,
            channel_lookup=channel_lookup,
            primary_client_provider=primary_client_provider,
            address=SYSVAR_ADDRESS,
            data=data,
        )
        self._data_type = data.data_type
        self._values: Final[tuple[str, ...] | None] = tuple(data.values) if data.values else None
        self._max: Final = data.max_value
        self._min: Final = data.min_value
        self._unit: Final = data.unit
        self._current_value: SYSVAR_TYPE = data.value
        self._previous_value: SYSVAR_TYPE = None
        self._unconfirmed_value: SYSVAR_TYPE = None

    @staticmethod
    def _routing_key_parameter(*, data: HubData) -> str:
        """
        Key a system variable on its CCU variable id, not on its name.

        The id survives a rename in the CCU WebUI; the name does not, and a
        key built from the name takes the entity's history, area,
        customisations and every automation with it whenever somebody tidies
        up their variable names.

        Falls back to the slug when the id is empty, which is what a client
        rebuilding the key must also do while an id is still unresolved.
        """
        vid = getattr(data, "vid", "")
        return slugify(vid) if vid else slugify(data.legacy_name)

    is_extended: Final = DelegatedProperty[bool](path="_is_extended")
    max: Final = DelegatedProperty[float | int | None](path="_max")
    min: Final = DelegatedProperty[float | int | None](path="_min")
    previous_value: Final = DelegatedProperty[SYSVAR_TYPE](path="_previous_value")
    unit: Final = DelegatedProperty[str | None](path="_unit")
    value = DelegatedProperty[Any | None](path="_value")
    values: Final = DelegatedProperty[tuple[str, ...] | None](path="_values")
    vid: Final = DelegatedProperty[str](path="_vid")

    @property
    def _value(self) -> Any | None:
        """Return the value."""
        return self._unconfirmed_value if self._unconfirmed_refreshed_at > self._refreshed_at else self._current_value

    @property
    def data_type(self) -> HubValueType | None:
        """Return the data type."""
        return self._data_type

    @data_type.setter
    def data_type(self, data_type: HubValueType) -> None:
        """Write data_type."""
        self._data_type = data_type

    async def event(self, *, value: Any, received_at: datetime) -> None:
        """Handle event for which this data_point has subscribed."""
        self.write_value(value=value, write_at=received_at)

    @inspector
    async def send_variable(self, *, value: Any) -> None:
        """
        Set variable value on the backend.

        Raises:
            ClientException: If the backend has not written the value.

        """
        if (client := self._primary_client_provider.primary_client) is None or not await client.set_system_variable(
            legacy_name=self._legacy_name, value=parse_sys_var(data_type=self._data_type, raw_value=value)
        ):
            raise ClientException(i18n.tr(key="exception.model.hub.send_variable.failed", name=self._legacy_name))
        self._write_unconfirmed_value(value=value, write_at=datetime.now())

    def write_value(self, *, value: Any, write_at: datetime) -> None:
        """Set variable value on the backend."""
        self._reset_unconfirmed_value()

        old_value = self._current_value
        new_value = self._convert_value(old_value=old_value, new_value=value)
        if old_value == new_value:
            self._set_refreshed_at(refreshed_at=write_at)
        else:
            self._set_modified_at(modified_at=write_at)
            self._previous_value = old_value
            self._current_value = new_value
        self._state_uncertain = False
        self.publish_data_point_updated_event()

    def _convert_value(self, *, old_value: Any, new_value: Any) -> Any:
        """Convert to value to SYSVAR_TYPE."""
        if new_value is None:
            return None
        value = new_value
        if self._data_type:
            value = parse_sys_var(data_type=self._data_type, raw_value=new_value)
        elif isinstance(old_value, bool):
            value = bool(new_value)
        elif isinstance(old_value, int):
            value = int(new_value)
        elif isinstance(old_value, str):
            value = str(new_value)
        elif isinstance(old_value, float):
            value = float(new_value)
        return value

    @override
    def _get_path_data(self) -> PathData:
        """Return the path data of the data_point."""
        return SysvarPathData(vid=self._vid)

    def _reset_unconfirmed_value(self) -> None:
        """Reset the unconfirmed value storage."""
        self._unconfirmed_value = None
        self._reset_unconfirmed_timestamps()

    def _write_unconfirmed_value(self, *, value: Any, write_at: datetime) -> None:
        """Update the unconfirmed value of the data point."""
        self._reset_unconfirmed_value()

        temp_value = self._convert_value(old_value=self._current_value, new_value=value)
        if self._value == temp_value:
            self._set_unconfirmed_refreshed_at(refreshed_at=write_at)
        else:
            self._set_unconfirmed_modified_at(modified_at=write_at)
            self._state_uncertain = True
        self._unconfirmed_value = temp_value
        self.publish_data_point_updated_event()


class GenericProgramDataPoint(GenericHubDataPoint, GenericProgramDataPointProtocol):
    """Class for a generic Homematic progran data point."""

    __slots__ = (
        "_hub_data_fetcher",
        "_is_active",
        "_is_internal",
        "_last_execute_time",
        "_pid",
    )

    def __init__(
        self,
        *,
        config_provider: ConfigProviderProtocol,
        central_info: CentralInfoProtocol,
        event_bus_provider: EventBusProviderProtocol,
        event_publisher: EventPublisherProtocol,
        task_scheduler: TaskSchedulerProtocol,
        paramset_description_provider: ParamsetDescriptionProviderProtocol,
        parameter_visibility_provider: ParameterVisibilityProviderProtocol,
        channel_lookup: ChannelLookupProtocol,
        primary_client_provider: PrimaryClientProviderProtocol,
        hub_data_fetcher: HubDataFetcherProtocol,
        data: ProgramData,
    ) -> None:
        """Initialize the data_point."""
        self._pid: Final = data.pid
        super().__init__(
            config_provider=config_provider,
            central_info=central_info,
            event_bus_provider=event_bus_provider,
            event_publisher=event_publisher,
            task_scheduler=task_scheduler,
            paramset_description_provider=paramset_description_provider,
            parameter_visibility_provider=parameter_visibility_provider,
            channel_lookup=channel_lookup,
            primary_client_provider=primary_client_provider,
            address=PROGRAM_ADDRESS,
            data=data,
        )
        self._is_active: bool = data.is_active
        self._is_internal: bool = data.is_internal
        self._last_execute_time: str = data.last_execute_time
        self._state_uncertain: bool = True
        self._hub_data_fetcher: Final = hub_data_fetcher

    @staticmethod
    def _routing_key_parameter(*, data: HubData) -> str:
        """
        Key a program on its CCU program id, not on its name.

        Same reasoning as :meth:`GenericSysvarDataPoint._routing_key_parameter`
        — a program is renameable in the WebUI and carries a stable id.
        """
        pid = getattr(data, "pid", "")
        return slugify(pid) if pid else slugify(data.legacy_name)

    is_active: Final = DelegatedProperty[bool](path="_is_active")
    is_internal: Final = DelegatedProperty[bool](path="_is_internal")
    last_execute_time: Final = DelegatedProperty[str](path="_last_execute_time")
    pid: Final = DelegatedProperty[str](path="_pid")

    def update_data(self, *, data: ProgramData) -> None:
        """Set variable value on the backend."""
        do_update: bool = False
        if self._is_active != data.is_active:
            self._is_active = data.is_active
            do_update = True
        if self._is_internal != data.is_internal:
            self._is_internal = data.is_internal
            do_update = True
        if self._last_execute_time != data.last_execute_time:
            self._last_execute_time = data.last_execute_time
            do_update = True
        if do_update:
            self.publish_data_point_updated_event()

    @override
    def _get_path_data(self) -> PathData:
        """Return the path data of the data_point."""
        return ProgramPathData(pid=self.pid)
