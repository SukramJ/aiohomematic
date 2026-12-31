# SPDX-License-Identifier: MIT
# Copyright (c) 2021-2026
"""
Base implementation for generic data points.

Public API of this module is defined by __all__.
"""

from datetime import datetime
import logging
from typing import Any, Final, TypeAlias

from aiohomematic import ccu_translations, i18n
from aiohomematic.central.events import DeviceLifecycleEvent, DeviceLifecycleEventType
from aiohomematic.client.command_throttle import CommandPriority
from aiohomematic.const import DP_KEY_VALUE, DataPointUsage, Parameter, ParameterData, ParamsetKey
from aiohomematic.context import get_request_context
from aiohomematic.decorators import inspector
from aiohomematic.exceptions import ValidationException
from aiohomematic.interfaces import ChannelProtocol, GenericDataPointProtocol
from aiohomematic.model import data_point as hme
from aiohomematic.model.support import DataPointNameData, get_data_point_name_data
from aiohomematic.property_decorators import hm_property
from aiohomematic.type_aliases import ParamType

_LOGGER: Final = logging.getLogger(__name__)


class GenericDataPoint[ParameterT: ParamType, InputParameterT: ParamType](
    hme.BaseParameterDataPoint[ParameterT, InputParameterT],
    GenericDataPointProtocol[ParameterT | None],
):
    """Base class for generic data point."""

    __slots__ = ("_cached_usage", "_ignores_outdated_reports")

    _retryable: bool = True
    _validate_state_change: bool = True
    is_hmtype: bool = True

    def __init__(
        self,
        *,
        channel: ChannelProtocol,
        paramset_key: ParamsetKey,
        parameter: str,
        parameter_data: ParameterData,
    ) -> None:
        """Initialize the generic data_point."""
        super().__init__(
            channel=channel,
            paramset_key=paramset_key,
            parameter=parameter,
            parameter_data=parameter_data,
        )
        self._ignores_outdated_reports: bool = False

    @hm_property(cached=True)
    def usage(self) -> DataPointUsage:
        """Return the data_point usage."""
        if self._is_forced_sensor or self._is_un_ignored:
            return DataPointUsage.DATA_POINT
        if (force_enabled := self._enabled_by_channel_operation_mode) is None:
            return self._get_data_point_usage()
        return DataPointUsage.DATA_POINT if force_enabled else DataPointUsage.NO_CREATE

    async def event(self, *, value: Any, received_at: datetime) -> None:
        """Handle event for which this data_point has subscribed."""
        # PHASE 3: CCU CONFIRMATION - Handle optimistic value confirmation
        if self._optimistic.is_active:
            if not self._optimistic.confirm_one():
                # A newer command is still unconfirmed. The reported value is the state of the
                # device until then, so a failure of that command has to restore it.
                self._optimistic.keep(reported_value=value)
            elif self._is_outdated_report(value=value):
                # Not a confirmation: the target stays until it is confirmed, another
                # value is reported or the rollback timer fires.
                self._optimistic.keep(reported_value=value)
            else:
                self._finish_optimistic_value(value=value)

        self._device.client.last_value_send_tracker.remove_last_value_send(
            dpk=self.dpk,
            value=value,
        )
        old_value, new_value = self.write_value(value=value, write_at=received_at)
        if old_value == new_value:
            return

        if self._parameter == Parameter.CONFIG_PENDING and new_value is False and old_value is True:
            # do what is needed on device config change.
            await self._device.on_config_changed()

        # send device availability events
        if self._parameter in (
            Parameter.UN_REACH,
            Parameter.STICKY_UN_REACH,
        ):
            # notify_data_points=True ensures entities on all channels refresh their availability
            self._device.publish_device_updated_event(notify_data_points=True)
            await self._event_bus_provider.event_bus.publish(
                event=DeviceLifecycleEvent(
                    timestamp=datetime.now(),
                    event_type=DeviceLifecycleEventType.AVAILABILITY_CHANGED,
                    availability_changes=((self._device.address, new_value is False),),
                    device_names=(self._device.name,),
                )
            )

    def ignore_outdated_reports(self) -> None:
        """
        Keep a sent value when the backend reports an outdated one before confirming it.

        For devices whose previous value is reported once more right after a command.
        """
        self._ignores_outdated_reports = True

    def is_state_change(self, *, value: ParameterT | None) -> bool:
        """
        Check if the state/value changes.

        If the state is uncertain, the state should also marked as changed. The same applies
        while another value was commanded and is not reported yet: the reported value is then
        not the one the device ends up with.
        """
        if value != self._value:
            return True
        if value is not None and self.has_diverging_command(value=value):
            return True
        if self.state_uncertain:
            return True
        _LOGGER.debug("NO_STATE_CHANGE: %s", self.name)
        return False

    @inspector
    async def send_value(
        self,
        *,
        value: InputParameterT,
        collector: hme.CallParameterCollector | None = None,
        collector_order: int = 50,
        do_validate: bool = True,
        retry: bool | None = None,
    ) -> set[DP_KEY_VALUE]:
        """
        Send value to ccu, or use collector if set.

        Raises:
            ValidationException: If the parameter cannot be written or does not accept the value.

        """
        if not self.is_writable:
            raise ValidationException(
                i18n.tr(
                    key="exception.model.generic_data_point.send_value.not_writable",
                    full_name=self.full_name,
                )
            )
        try:
            prepared_value = self._prepare_value_for_sending(value=value, do_validate=do_validate)
        except ValueError as verr:
            raise ValidationException(str(verr)) from verr

        # The commanded value is the last user value. The device may settle on a
        # nearby step (e.g. a dimmer on its 0.5 % grid), and values reported while
        # the command is unconfirmed are not tracked (see write_value, #3445).
        if (converted_value := self._convert_value(value=prepared_value)) != self._default:
            self.set_last_non_default_value(value=converted_value)

        # Resolve retry: explicit caller choice > class default
        effective_retry = self._retryable if retry is None else retry

        # COLLECTOR PATH: Defer optimistic update to collector.send_data()
        # This prevents optimistic values from interfering with is_state_change()
        # checks in parent turn_on() methods that read from sibling data points.
        if collector:
            collector.add_data_point(
                data_point=self, value=converted_value, collector_order=collector_order, retry=retry
            )
            return set()

        # DIRECT SEND PATH: Check state change BEFORE applying optimistic update.
        # Applying optimistic first would start a 30s rollback timer even when
        # no RPC is sent (value unchanged), causing spurious timeout rollbacks.
        if self._validate_state_change and not self.is_state_change(value=converted_value):
            return set()

        # Skip duplicate sends when an optimistic value with the same target is
        # already pending. The CCU confirms identical values only once, so a
        # second apply() would increment pending_sends to 2 while only one
        # confirmation arrives, causing a spurious rollback after 30s (#3049).
        if (
            self._optimistic.is_active
            and self._optimistic.value == converted_value
            and not self.has_diverging_command(value=converted_value)
        ):
            return set()

        command_id = self.begin_command(value=converted_value)
        self.apply_optimistic_value(value=converted_value)

        # Detect command priority for throttling (CRITICAL/HIGH/LOW)
        ctx = get_request_context()
        if ctx and isinstance(ctx_priority := ctx.extra.get(hme.CONTEXT_KEY_PRIORITY), CommandPriority):
            priority = ctx_priority
        else:
            priority = self.get_command_priority()

        # Get purge addresses from context (set by bind_collector for CRITICAL commands)
        purge_addresses: frozenset[str] = (
            ctx.extra.get(hme.CONTEXT_KEY_PURGE_ADDRESSES, frozenset()) if ctx else frozenset()
        )

        try:
            if purge_addresses:
                sent_values = await self._client.set_value(
                    channel_address=self._channel.address,
                    paramset_key=self._paramset_key,
                    parameter=self._parameter,
                    value=converted_value,
                    priority=priority,
                    purge_addresses=purge_addresses,
                    retry=effective_retry,
                )
            else:
                sent_values = await self._client.set_value(
                    channel_address=self._channel.address,
                    paramset_key=self._paramset_key,
                    parameter=self._parameter,
                    value=converted_value,
                    priority=priority,
                    retry=effective_retry,
                )
        except Exception as err:
            # Immediate rollback on send error (after ALL retries exhausted)
            self.fail_command(command_id=command_id, error=str(err))
            raise
        if hme.is_superseded_result(sent_values=sent_values, parameters=(self._parameter,)):
            self.withdraw_command(command_id=command_id)
        return sent_values

    def _finish_optimistic_value(self, *, value: Any) -> None:
        """Clear the optimistic value after its final confirmation or correction."""
        # Check for value mismatch (round floats to 2 decimals to avoid
        # false positives from CCU rounding, e.g. 0.3803… vs 0.38).
        # Mismatch is logged at DEBUG only — no rollback event, because the
        # CCU value is authoritative and silently accepted (not a real rollback).
        if self._values_mismatch(optimistic=self._optimistic.value, actual=value):
            _LOGGER.debug(
                i18n.tr(
                    key="log.model.data_point.optimistic_mismatch",
                    full_name=self.full_name,
                    expected=self._optimistic.value,
                    actual=value,
                    age=self._optimistic.age or 0.0,
                )
            )

        # Clear optimistic state (either confirmed or corrected)
        self._optimistic.clear()

    def _get_data_point_name(self) -> DataPointNameData:
        """Create the name for the data_point."""
        return get_data_point_name_data(
            channel=self._channel,
            parameter=self._parameter,
            parameter_translation=ccu_translations.get_parameter_translation(
                parameter=self._parameter,
                channel_type=self._channel.type_name,
                locale=self._channel.device.config_provider.config.locale,
            ),
        )

    def _get_data_point_usage(self) -> DataPointUsage:
        """Generate the usage for the data_point."""
        if self._forced_usage:
            return self._forced_usage
        if self._parameter_visibility_provider.parameter_is_hidden(
            channel=self._channel,
            paramset_key=self._paramset_key,
            parameter=self._parameter,
        ):
            return DataPointUsage.NO_CREATE

        return (
            DataPointUsage.NO_CREATE
            if (self._device.has_custom_data_point_definition and not self._device.allow_undefined_generic_data_points)
            else DataPointUsage.DATA_POINT
        )

    def _is_outdated_report(self, *, value: Any) -> bool:
        """Return if the reported value is the one before the command or a replaced target."""
        return (
            self._ignores_outdated_reports
            and self._values_mismatch(optimistic=self._optimistic.value, actual=value)
            and any(
                not self._values_mismatch(optimistic=outdated_value, actual=value)
                for outdated_value in self._optimistic.outdated_values
            )
        )

    def _prepare_value_for_sending(self, *, value: InputParameterT, do_validate: bool = True) -> ParameterT:
        """Prepare value, if required, before send."""
        return value  # type: ignore[return-value]


GenericDataPointAny: TypeAlias = GenericDataPoint[Any, Any]
