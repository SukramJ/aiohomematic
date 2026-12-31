# SPDX-License-Identifier: MIT
# Copyright (c) 2021-2026
"""Module for data points implemented using the number category."""

import logging
import math
from typing import Final

from aiohomematic import i18n
from aiohomematic.const import DataPointCategory
from aiohomematic.decorators import inspector
from aiohomematic.model.hub.data_point import GenericSysvarDataPoint

_LOGGER: Final = logging.getLogger(__name__)


class SysvarDpNumber(GenericSysvarDataPoint):
    """Implementation of a sysvar number."""

    __slots__ = ()

    _category = DataPointCategory.HUB_NUMBER
    _is_extended = True

    @inspector
    async def send_variable(self, *, value: float) -> None:
        """Set the value of the data_point."""
        if value is not None and ((self.max is not None and self.min is not None) or not math.isfinite(float(value))):
            if self._is_in_range(value=float(value)):
                await super().send_variable(value=value)
            else:
                _LOGGER.error(
                    i18n.tr(
                        key="exception.model.hub.number.invalid_value",
                        min=self.min,
                        max=self.max,
                    )
                )
            return
        await super().send_variable(value=value)

    def _is_in_range(self, *, value: float) -> bool:
        """Return if the value is a finite number within the limits."""
        return (
            math.isfinite(value) and (self.min is None or self.min <= value) and (self.max is None or value <= self.max)
        )
