# SPDX-License-Identifier: MIT
# Copyright (c) 2021-2026
"""
Generic switch data points for toggle operations.

Public API of this module is defined by __all__.
"""

from typing import override

from aiohomematic.const import DataPointCategory, Parameter, ParameterType
from aiohomematic.decorators import inspector
from aiohomematic.exceptions import BaseHomematicException
from aiohomematic.model.data_point import CallParameterCollector
from aiohomematic.model.generic.data_point import GenericDataPoint


class DpSwitch(GenericDataPoint[bool | None, bool]):
    """
    Implementation of a switch.

    This is a default data point that gets automatically generated.
    """

    __slots__ = ()

    _category = DataPointCategory.SWITCH

    @override
    def is_state_change(self, *, value: bool | None) -> bool:
        """Check if the state changes; a staged or running on_time always switches on."""
        if value is True and (self.timer_on_time_running or self.timer_on_time is not None):
            return True
        return super().is_state_change(value=value)

    @inspector
    async def turn_off(self, *, collector: CallParameterCollector | None = None) -> None:
        """Turn the switch off and drop a staged on_time."""
        self.reset_timer_on_time()
        await self.send_value(value=False, collector=collector)

    @inspector
    async def turn_on(self, *, on_time: float | None = None, collector: CallParameterCollector | None = None) -> None:
        """
        Turn the switch on, bounded by an explicit or staged on_time.

        The on_time is sent first. The switch is not turned on if the on_time is refused, or if a
        newer command was issued in the meantime.
        """
        if on_time is not None:
            self.set_timer_on_time(on_time=on_time)
        if (timer := self.get_and_start_timer()) is not None:
            command_id = self.begin_command(value=True)
            try:
                sent_values = await self._client.set_value(
                    channel_address=self._channel.address,
                    paramset_key=self._paramset_key,
                    parameter=Parameter.ON_TIME,
                    value=float(timer),
                )
            except BaseHomematicException:
                self.reset_timer_on_time()
                raise
            if not sent_values or not self.is_latest_command(command_id=command_id):
                return
        await self.send_value(value=True, collector=collector)

    def _get_value(self) -> bool | None:
        """Return the value for readings."""
        if self._type == ParameterType.ACTION:
            return False
        return self._value
