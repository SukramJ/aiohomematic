# SPDX-License-Identifier: MIT
# Copyright (c) 2021-2026
"""
Custom valve data points for heating valve controls.

Public API of this module is defined by __all__.
"""

import logging
from typing import ClassVar, Final, Unpack, override

from aiohomematic.const import DataPointCategory, DeviceProfile, Field
from aiohomematic.model.combined.field import CombinedTimerField
from aiohomematic.model.custom.data_point import CustomDataPoint
from aiohomematic.model.custom.field import DataPointField
from aiohomematic.model.custom.mixins import GroupStateMixin, StateChangeArgs, StateChangeTimerMixin
from aiohomematic.model.custom.registry import DeviceProfileRegistry
from aiohomematic.model.data_point import CallParameterCollector, bind_collector
from aiohomematic.model.generic import DpBinarySensor, DpSwitch
from aiohomematic.property_decorators import DelegatedProperty

_LOGGER: Final = logging.getLogger(__name__)


class CustomDpIpIrrigationValve(StateChangeTimerMixin, GroupStateMixin, CustomDataPoint):
    """Class for Homematic irrigation valve data point."""

    __slots__ = ()  # Required to prevent __dict__ creation (descriptors are class-level)

    _category = DataPointCategory.VALVE

    # Declarative data point field definitions
    _dp_duration = CombinedTimerField(value_field=Field.DURATION_VALUE, unit_field=Field.DURATION_UNIT)
    _dp_group_state = DataPointField(field=Field.GROUP_STATE, dpt=DpBinarySensor)
    _dp_on_time = CombinedTimerField(value_field=Field.ON_TIME_VALUE)
    _dp_state: Final = DataPointField(field=Field.STATE, dpt=DpSwitch)
    _validity_relevant_fields: ClassVar[frozenset[Field]] = frozenset({Field.STATE})

    value: Final = DelegatedProperty[bool | None](path="_dp_state.value")

    @bind_collector
    async def close(self, *, collector: CallParameterCollector | None = None) -> None:
        """Turn the valve off."""
        self.reset_timer_on_time()
        if not self.is_state_change(off=True):
            return
        await self._dp_state.turn_off(collector=collector)

    @override
    def is_state_change(self, **kwargs: Unpack[StateChangeArgs]) -> bool:
        """Check if the state changes due to kwargs."""
        if self.is_state_change_for_on_off(**kwargs):
            return True
        if (target := self.get_on_off_target(**kwargs)) is not None and self._dp_state.has_diverging_command(
            value=target
        ):
            return True
        return super().is_state_change(**kwargs)

    @bind_collector
    async def open(self, *, on_time: float | None = None, collector: CallParameterCollector | None = None) -> None:
        """Turn the valve on."""
        if on_time is not None:
            self.set_timer_on_time(on_time=on_time)
        if not self.is_state_change(on=True):
            return

        if (timer := self.get_and_start_timer()) is not None:
            # Firmware 1.3.4 and later replaced ON_TIME by DURATION_VALUE and DURATION_UNIT.
            dp_timer = self._dp_on_time if self._dp_on_time.is_valid else self._dp_duration
            await dp_timer.send_value(value=timer, collector=collector)
        await self._dp_state.turn_on(collector=collector)


# =============================================================================
# DeviceProfileRegistry Registration
# =============================================================================

# IP Irrigation Valve
DeviceProfileRegistry.register(
    category=DataPointCategory.VALVE,
    models=("ELV-SH-WSM", "HmIP-WSM"),
    data_point_class=CustomDpIpIrrigationValve,
    profile_type=DeviceProfile.IP_IRRIGATION_VALVE,
    channels=(4,),
)
