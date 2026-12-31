# SPDX-License-Identifier: MIT
# Copyright (c) 2021-2026
"""
Custom cover data points for blinds, shutters, and garage doors.

Public API of this module is defined by __all__.
"""

import asyncio
from enum import IntEnum, StrEnum, unique
import logging
from typing import ClassVar, Final, Unpack, override

from aiohomematic.client import CommandPriority
from aiohomematic.const import (
    DataPointCategory,
    DataPointUsage,
    DeviceProfile,
    Field,
    GarageDoorActivity,
    GarageDoorCommand,
    GarageDoorState,
    Parameter,
)
from aiohomematic.converter import CPV_KEEP_VALUE, convert_hm_level_to_cpv
from aiohomematic.interfaces.custom import CoverDataPointProtocol, GarageDataPointProtocol, TiltCoverDataPointProtocol
from aiohomematic.model.combined import CombinedGarageDoorModeField
from aiohomematic.model.combined.garage_door_mode import OPENING_DOOR_COMMANDS
from aiohomematic.model.custom.capabilities.cover import (
    BLIND_CAPABILITIES,
    COVER_CAPABILITIES,
    GARAGE_CAPABILITIES,
    CoverCapabilities,
)
from aiohomematic.model.custom.data_point import CustomDataPoint
from aiohomematic.model.custom.field import DataPointField
from aiohomematic.model.custom.mixins import PositionMixin, StateChangeArgs
from aiohomematic.model.custom.registry import DeviceProfileRegistry, ExtendedDeviceConfig
from aiohomematic.model.data_point import CallParameterCollector, bind_collector
from aiohomematic.model.generic import DpAction, DpActionSelect, DpActionString, DpFloat, DpSelect, DpSensor
from aiohomematic.property_decorators import hm_property

_LOGGER: Final = logging.getLogger(__name__)

# Timeout for acquiring the per-instance command processing lock to avoid
# potential deadlocks or indefinite serialization if an awaited call inside
# the critical section stalls.
_COMMAND_LOCK_TIMEOUT: Final[float] = 5.0

_CLOSED_LEVEL: Final = 0.0
_COVER_VENT_MAX_POSITION: Final = 50
_LEVEL_TO_POSITION_MULTIPLIER: Final = 100.0
_MAX_LEVEL_POSITION: Final = 100.0
_MIN_LEVEL_POSITION: Final = 0.0
_OPEN_LEVEL: Final = 1.0
_OPEN_TILT_LEVEL: Final = 1.0
# Levels are sent in whole percent but reported on a 0.5 % grid (discussion #3473).
_LEVEL_REACHED_TOLERANCE: Final = 0.005
_WD_CLOSED_LEVEL: Final = -0.005


def _is_level_reached(*, target: float, current: float | None) -> bool:
    """Return whether the reported level matches the sent whole-percent target on the device grid."""
    return current is not None and round(abs(target - current), 6) <= _LEVEL_REACHED_TOLERANCE


@unique
class _CoverActivity(StrEnum):
    """Enum with cover activities."""

    CLOSING = "DOWN"
    OPENING = "UP"


@unique
class _CoverPosition(IntEnum):
    """Enum with cover positions."""

    OPEN = 100
    VENT = 10
    CLOSED = 0


@unique
class _StateChangeArg(StrEnum):
    """Enum with cover state change arguments."""

    CLOSE = "close"
    OPEN = "open"
    POSITION = "position"
    TILT_CLOSE = "tilt_close"
    TILT_OPEN = "tilt_open"
    TILT_POSITION = "tilt_position"
    VENT = "vent"


class CustomDpCover(PositionMixin, CustomDataPoint, CoverDataPointProtocol):
    """Class for Homematic cover data point."""

    __slots__ = (
        "_cached_capabilities",
        "_command_processing_lock",
        "_use_group_channel_for_cover_state",
    )

    _category = DataPointCategory.COVER
    _closed_level: float = _CLOSED_LEVEL
    _closed_position: int = int(_CLOSED_LEVEL * _LEVEL_TO_POSITION_MULTIPLIER)
    _open_level: float = _OPEN_LEVEL

    # Declarative data point field definitions
    _dp_direction: Final = DataPointField(field=Field.DIRECTION, dpt=DpSensor[str | None])
    _dp_group_level: Final = DataPointField(field=Field.GROUP_LEVEL, dpt=DpSensor[float | None])
    _dp_level: Final = DataPointField(field=Field.LEVEL, dpt=DpFloat)
    _dp_stop: Final = DataPointField(field=Field.STOP, dpt=DpAction)
    _validity_relevant_fields: ClassVar[frozenset[Field]] = frozenset({Field.LEVEL})

    @property
    def _channel_level(self) -> float:
        """Return the level of the channel a command writes to."""
        return self._dp_level.value if self._dp_level.value is not None else self._closed_level

    @property
    def _channel_position(self) -> int:
        """Return the position of the channel a command writes to."""
        return self.current_channel_position

    @property
    def _group_level(self) -> float:
        """Return the level of the group channel, or of the own channel when the group channel is not used."""
        if (
            self._use_group_channel_for_cover_state
            and self._dp_group_level.value is not None
            and self.usage == DataPointUsage.CDP_PRIMARY
        ):
            return float(self._dp_group_level.value)
        return self._channel_level

    @property
    def _is_level_known(self) -> bool:
        """Return if a level of the own channel or of the group channel is known."""
        return self._dp_level.value is not None or self._dp_group_level.value is not None

    @property
    def _pending_levels(self) -> tuple[float, ...]:
        """Return the commanded levels that are not reported yet."""
        return tuple(float(level) for level in self._dp_level.pending_command_values if level is not None)

    @property
    def current_channel_position(self) -> int:
        """Return current channel position of cover."""
        return self.level_to_position(self._dp_level.value) or self._closed_position

    @property
    def current_position(self) -> int:
        """Return current group position of cover."""
        return self.level_to_position(self._group_level) or self._closed_position

    @property
    def is_closed(self) -> bool | None:
        """Return if the cover is closed, or None if the level is not known."""
        if self._group_level == self._closed_level and not self._is_level_known:
            return None
        return self._group_level == self._closed_level

    @property
    def is_closing(self) -> bool | None:
        """Return if the cover is closing."""
        if self._dp_direction.value is not None:
            return str(self._dp_direction.value) == _CoverActivity.CLOSING
        return None

    @property
    def is_opening(self) -> bool | None:
        """Return if the cover is opening."""
        if self._dp_direction.value is not None:
            return str(self._dp_direction.value) == _CoverActivity.OPENING
        return None

    @hm_property(cached=True)
    def capabilities(self) -> CoverCapabilities:
        """Return the cover capabilities."""
        return self._compute_capabilities()

    @bind_collector
    async def close(self, *, collector: CallParameterCollector | None = None) -> None:
        """Close the cover."""
        if not self.is_state_change(close=True):
            return
        await self._set_level(level=self._closed_level, collector=collector)

    @override
    def is_state_change(self, **kwargs: Unpack[StateChangeArgs]) -> bool:
        """Check if the state changes due to kwargs."""
        if self.is_opening or self.is_closing:
            # While the cover moves, the last confirmed level is not where the cover
            # actually is: classic actuators re-report the old level when they start
            # working and only report the new one once the movement has finished.
            # Comparing against it would drop a command that reverses the movement back
            # to the position the cover came from. DIRECTION is the only signal left at
            # that point, because the echo has already cleared the optimistic value.
            return True
        if self._dp_level.value is None:
            return True
        # The reported level is not the final one while a command to another level is unconfirmed.
        if kwargs.get(_StateChangeArg.OPEN) is not None and self._has_other_pending_level(level=self._open_level):
            return True
        if kwargs.get(_StateChangeArg.CLOSE) is not None and self._has_other_pending_level(level=self._closed_level):
            return True
        # A command is dropped only when both the channel it writes and the group channel already
        # show the target. With virtual channels the group channel reports the combined result,
        # which can equal the target while the own channel holds another level; dropping the
        # command then left that level in place (homematicip_local#1393). The group channel stays
        # in the comparison for a move the own channel does not reflect. Without the group channel
        # both values are the own channel.
        if kwargs.get(_StateChangeArg.OPEN) is not None and not self._levels_at(level=self._open_level):
            return True
        if kwargs.get(_StateChangeArg.CLOSE) is not None and not self._levels_at(level=self._closed_level):
            return True
        if (position := kwargs.get(_StateChangeArg.POSITION)) is not None and (
            position != self._channel_position
            or position != self.current_position
            or any(position != self._get_position(level=level) for level in self._pending_levels)
        ):
            return True
        return super().is_state_change(**kwargs)

    @bind_collector
    async def open(self, *, collector: CallParameterCollector | None = None) -> None:
        """Open the cover."""
        if not self.is_state_change(open=True):
            return
        await self._set_level(level=self._open_level, collector=collector)

    @bind_collector
    async def set_position(
        self,
        *,
        position: int | None = None,
        tilt_position: int | None = None,
        collector: CallParameterCollector | None = None,
    ) -> None:
        """Move the cover to a specific position."""
        if not self.is_state_change(position=position):
            return
        level = (
            self.position_to_level(int(min(_MAX_LEVEL_POSITION, max(_MIN_LEVEL_POSITION, position))))
            if position is not None
            else None
        )
        await self._set_level(level=level, collector=collector)

    @bind_collector(enabled=False, priority=CommandPriority.CRITICAL)
    async def stop(self, *, collector: CallParameterCollector | None = None) -> None:
        """Stop the device if in motion."""
        await self._dp_stop.send_value(value=True, collector=collector)

    def _compute_capabilities(self) -> CoverCapabilities:
        """Compute static capabilities. Base cover supports position and stop."""
        return COVER_CAPABILITIES

    def _get_position(self, *, level: float) -> int:
        """Return the position of a level of the channel a command writes to."""
        return self.level_to_position(level) or self._closed_position

    def _has_other_pending_level(self, *, level: float) -> bool:
        """Return if another level than the given one was commanded and is not reported yet."""
        return any(round(pending_level, 4) != level for pending_level in self._pending_levels)

    def _levels_at(self, *, level: float) -> bool:
        """Return whether the written channel and the group channel both show the level."""
        return self._channel_level == level and self._group_level == level

    @override
    def _post_init(self) -> None:
        """Post action after initialisation of the data point fields."""
        super()._post_init()

        self._command_processing_lock = asyncio.Lock()
        self._use_group_channel_for_cover_state = self._device.config_provider.config.use_group_channel_for_cover_state

    async def _set_level(
        self,
        *,
        level: float | None = None,
        tilt_level: float | None = None,
        collector: CallParameterCollector | None = None,
    ) -> None:
        """Move the cover to a specific position. Value range is 0.0 to 1.01."""
        if level is None:
            return
        await self._dp_level.send_value(value=level, collector=collector)


class CustomDpWindowDrive(CustomDpCover):
    """Class for Homematic window drive."""

    __slots__ = ()

    _closed_level: float = _WD_CLOSED_LEVEL
    _open_level: float = _OPEN_LEVEL

    @property
    def _channel_position(self) -> int:
        """Return the position of the window drive channel."""
        return self._get_position(level=self._channel_level)

    @property
    def current_position(self) -> int:
        """Return current position of cover."""
        return self._channel_position

    @override
    def _get_position(self, *, level: float) -> int:
        """Return the position of a level of the window drive channel."""
        if level == _WD_CLOSED_LEVEL:
            level = _CLOSED_LEVEL
        elif level == _CLOSED_LEVEL:
            level = 0.01
        return self.level_to_position(level) or self._closed_position

    async def _set_level(
        self,
        *,
        level: float | None = None,
        tilt_level: float | None = None,
        collector: CallParameterCollector | None = None,
    ) -> None:
        """Move the window drive to a specific position. Value range is -0.005 to 1.01."""
        if level is None:
            return

        if level == _CLOSED_LEVEL:
            wd_level = _WD_CLOSED_LEVEL
        elif _CLOSED_LEVEL < level <= 0.01:
            wd_level = 0
        else:
            wd_level = level
        await self._dp_level.send_value(value=wd_level, collector=collector, do_validate=False)


class CustomDpBlind(CustomDpCover, TiltCoverDataPointProtocol):
    """Class for Homematic blind data point."""

    __slots__ = ()  # Required to prevent __dict__ creation (descriptors are class-level)

    _open_tilt_level: float = _OPEN_TILT_LEVEL

    # Declarative data point field definitions
    _dp_combined = DataPointField(field=Field.LEVEL_COMBINED, dpt=DpActionString)
    _dp_group_level_2: Final = DataPointField(field=Field.GROUP_LEVEL_2, dpt=DpSensor[float | None])
    _dp_level_2: Final = DataPointField(field=Field.LEVEL_2, dpt=DpFloat)

    @property
    def _channel_tilt_level(self) -> float:
        """Return the tilt level of the channel a command writes to."""
        return self._dp_level_2.value if self._dp_level_2.value is not None else self._closed_level

    @property
    def _group_tilt_level(self) -> float:
        """Return the tilt level of the group channel, or of the own channel when the group channel is not used."""
        if (
            self._use_group_channel_for_cover_state
            and self._dp_group_level_2.value is not None
            and self.usage == DataPointUsage.CDP_PRIMARY
        ):
            return float(self._dp_group_level_2.value)
        return self._channel_tilt_level

    @property
    def _kept_level(self) -> float:
        """
        Return the level a tilt-only command keeps.

        The written channel's level, not the group channel's: with virtual channels the group level
        would overwrite the own channel. The group level only while the own level is unknown.
        """
        return float(self._dp_level.value) if self._dp_level.value is not None else self._group_level

    @property
    def _kept_tilt_level(self) -> float:
        """Return the tilt level a position-only command keeps, chosen as in _kept_level."""
        return float(self._dp_level_2.value) if self._dp_level_2.value is not None else self._group_tilt_level

    @property
    def _pending_tilt_levels(self) -> tuple[float, ...]:
        """Return the commanded tilt levels that are not reported yet."""
        return tuple(float(level) for level in self._dp_level_2.pending_command_values if level is not None)

    @property
    def _target_level(self) -> float | None:
        """
        Return target level if command is pending.

        Uses optimistic value if available (preferred), falls back to
        CommandTracker for backward compatibility when optimistic updates
        are disabled.
        """
        # Prefer optimistic value (new mechanism); an unchanged height is no pending target
        if self._dp_level.is_optimistic and self._dp_level.value is not None:
            if _is_level_reached(target=float(self._dp_level.value), current=self._dp_level.optimistic_previous_value):
                return None
            return float(self._dp_level.value)

        # Fallback to CommandTracker (when optimistic updates disabled)
        if (last_value_send := self._dp_level.unconfirmed_last_value_send) is not None and not _is_level_reached(
            target=float(last_value_send), current=self._dp_level.value
        ):
            return float(last_value_send)

        return None

    @property
    def _target_tilt_level(self) -> float | None:
        """
        Return target tilt level if command is pending.

        Uses optimistic value if available (preferred), falls back to
        CommandTracker for backward compatibility when optimistic updates
        are disabled.
        """
        # Prefer optimistic value (new mechanism); an unchanged tilt is no pending target
        if self._dp_level_2.is_optimistic and self._dp_level_2.value is not None:
            if _is_level_reached(
                target=float(self._dp_level_2.value), current=self._dp_level_2.optimistic_previous_value
            ):
                return None
            return float(self._dp_level_2.value)

        # Fallback to CommandTracker (when optimistic updates disabled)
        if (last_value_send := self._dp_level_2.unconfirmed_last_value_send) is not None and not _is_level_reached(
            target=float(last_value_send), current=self._dp_level_2.value
        ):
            return float(last_value_send)

        return None

    @property
    def current_channel_tilt_position(self) -> int:
        """Return current channel_tilt position of cover."""
        return self.level_to_position(self._dp_level_2.value) or self._closed_position

    @property
    def current_tilt_position(self) -> int:
        """Return current tilt position of cover."""
        return self.level_to_position(self._group_tilt_level) or self._closed_position

    @bind_collector(enabled=False)
    async def close(self, *, collector: CallParameterCollector | None = None) -> None:
        """Close the cover and close the tilt."""
        if not self.is_state_change(close=True, tilt_close=True):
            return
        await self._set_level(
            level=self._closed_level,
            tilt_level=self._closed_level,
            collector=collector,
        )

    @bind_collector(enabled=False)
    async def close_tilt(self, *, collector: CallParameterCollector | None = None) -> None:
        """Close the tilt."""
        if not self.is_state_change(tilt_close=True):
            return
        await self._set_level(tilt_level=self._closed_level, collector=collector)

    @override
    def is_state_change(self, **kwargs: Unpack[StateChangeArgs]) -> bool:
        """Check if the state changes due to kwargs."""
        # Dropped only when the written channel and the group channel both show the target, as the
        # height in CustomDpCover.is_state_change.
        if (tilt_position := kwargs.get(_StateChangeArg.TILT_POSITION)) is not None and not self._tilt_positions_at(
            position=tilt_position
        ):
            return True
        if kwargs.get(_StateChangeArg.TILT_OPEN) is not None and not self._tilt_positions_at(
            position=_CoverPosition.OPEN
        ):
            return True
        if kwargs.get(_StateChangeArg.TILT_CLOSE) is not None and not self._tilt_positions_at(
            position=_CoverPosition.CLOSED
        ):
            return True
        return super().is_state_change(**kwargs)

    @bind_collector(enabled=False)
    async def open(self, *, collector: CallParameterCollector | None = None) -> None:
        """Open the cover and open the tilt."""
        if not self.is_state_change(open=True, tilt_open=True):
            return
        await self._set_level(
            level=self._open_level,
            tilt_level=self._open_tilt_level,
            collector=collector,
        )

    @bind_collector(enabled=False)
    async def open_tilt(self, *, collector: CallParameterCollector | None = None) -> None:
        """Open the tilt."""
        if not self.is_state_change(tilt_open=True):
            return
        await self._set_level(tilt_level=self._open_tilt_level, collector=collector)

    @bind_collector(enabled=False)
    async def set_position(
        self,
        *,
        position: int | None = None,
        tilt_position: int | None = None,
        collector: CallParameterCollector | None = None,
    ) -> None:
        """Move the blind to a specific position."""
        if not self.is_state_change(position=position, tilt_position=tilt_position):
            return
        level = (
            self.position_to_level(int(min(_MAX_LEVEL_POSITION, max(_MIN_LEVEL_POSITION, position))))
            if position is not None
            else None
        )
        tilt_level = (
            self.position_to_level(int(min(_MAX_LEVEL_POSITION, max(_MIN_LEVEL_POSITION, tilt_position))))
            if tilt_position is not None
            else None
        )
        await self._set_level(level=level, tilt_level=tilt_level, collector=collector)

    @bind_collector(enabled=False, priority=CommandPriority.CRITICAL)
    async def stop(self, *, collector: CallParameterCollector | None = None) -> None:
        """Stop the device if in motion."""
        try:
            acquired: bool = await asyncio.wait_for(
                self._command_processing_lock.acquire(), timeout=_COMMAND_LOCK_TIMEOUT
            )
        except TimeoutError:
            acquired = False
            _LOGGER.warning(  # i18n-log: ignore
                "%s: command lock acquisition timed out; proceeding without lock", self
            )
        try:
            await self._stop(collector=collector)
        finally:
            if acquired:
                self._command_processing_lock.release()

    @bind_collector(enabled=False, priority=CommandPriority.CRITICAL)
    async def stop_tilt(self, *, collector: CallParameterCollector | None = None) -> None:
        """Stop the device if in motion. Use only when command_processing_lock is held."""
        await self.stop(collector=collector)

    def _compute_capabilities(self) -> CoverCapabilities:
        """Compute static capabilities. Blinds support position, tilt, and stop."""
        return BLIND_CAPABILITIES

    def _get_combined_value(
        self, *, level: float | None = None, tilt_level: float | None = None, keep_level: bool = False
    ) -> str | None:
        """Return the combined parameter."""
        if level is None and tilt_level is None:
            return None
        levels: list[str] = []
        # the resulting hex value is based on the doubled position
        if level is not None:
            levels.append(convert_hm_level_to_cpv(value=level))
        if tilt_level is not None:
            levels.append(convert_hm_level_to_cpv(value=tilt_level))

        if levels:
            return ",".join(levels)
        return None

    @bind_collector
    async def _send_level(
        self,
        *,
        level: float,
        tilt_level: float,
        keep_level: bool = False,
        collector: CallParameterCollector | None = None,
    ) -> None:
        """
        Transmit a new target level to the device.

        keep_level marks a tilt-only change at standstill; devices that support it
        then keep their height instead of receiving the current level again.
        """
        if self._dp_combined.is_hmtype and (
            combined_parameter := self._get_combined_value(level=level, tilt_level=tilt_level, keep_level=keep_level)
        ):
            # The device reports the levels, not the combined parameter.
            if not keep_level:
                self._dp_level.begin_command(value=level)
            self._dp_level_2.begin_command(value=tilt_level)
            # don't use collector for blind combined parameter
            await self._dp_combined.send_value(value=combined_parameter, collector=None)
            return

        await self._dp_level_2.send_value(value=tilt_level, collector=collector)
        await super()._set_level(level=level, collector=collector)

    async def _set_level(
        self,
        *,
        level: float | None = None,
        tilt_level: float | None = None,
        collector: CallParameterCollector | None = None,
    ) -> None:
        """
        Move the cover to a specific tilt level. Value range is 0.0 to 1.00.

        level or tilt_level may be set to None for no change.
        """
        currently_moving = False
        keep_level = False

        try:
            acquired: bool = await asyncio.wait_for(
                self._command_processing_lock.acquire(), timeout=_COMMAND_LOCK_TIMEOUT
            )
        except TimeoutError:
            acquired = False
            _LOGGER.warning(  # i18n-log: ignore
                "%s: command lock acquisition timed out; proceeding without lock", self
            )

        try:
            if level is not None:
                _level = level
            elif self._target_level is not None:
                # The blind moves and the target blind height is known
                currently_moving = True
                _level = self._target_level
            else:  # The blind is at a standstill and no level is explicitly requested => we remain at the current level
                keep_level = True
                _level = self._kept_level

            if tilt_level is not None:
                _tilt_level = tilt_level
            elif self._target_tilt_level is not None:
                # The blind moves and the target slat position is known
                currently_moving = True
                _tilt_level = self._target_tilt_level
            else:  # The blind is at a standstill and no tilt is explicitly desired => we remain at the current angle
                _tilt_level = self._kept_tilt_level

            if currently_moving:
                # Blind actors are buggy when sending new coordinates while they are moving. So we stop them first.
                await self._stop()

            await self._send_level(level=_level, tilt_level=_tilt_level, keep_level=keep_level, collector=collector)
        finally:
            if acquired:
                self._command_processing_lock.release()

    @bind_collector(enabled=False)
    async def _stop(self, *, collector: CallParameterCollector | None = None) -> None:
        """Stop the device if in motion. Do only call with _command_processing_lock held."""
        await super().stop(collector=collector)

    def _tilt_positions_at(self, *, position: object) -> bool:
        """Return whether the written channel, the group channel and a pending command show the tilt position."""
        return (
            self.current_channel_tilt_position == position
            and self.current_tilt_position == position
            and all((self.level_to_position(level) or 0) == position for level in self._pending_tilt_levels)
        )


class CustomDpIpBlind(CustomDpBlind):
    """Class for HomematicIP blind data point."""

    __slots__ = ()  # Required to prevent __dict__ creation (descriptors are class-level)

    # Declarative data point field definitions (override parent)
    _dp_combined = DataPointField(field=Field.COMBINED_PARAMETER, dpt=DpActionString)
    _dp_operation_mode: Final = DataPointField(field=Field.OPERATION_MODE, dpt=DpSelect)

    # Send L=101 (keep height) for tilt-only changes at standstill. Resending the current
    # level makes some actuators move the slats to an end position first (discussion #3473).
    # Not at the closed end position: there a HmIPW-DRBL4 answers L=101 with a short downward
    # run and leaves the slats closed, while the explicit L=0 turns them (issue #1357).
    _supports_keep_level: ClassVar[bool] = False

    @property
    def operation_mode(self) -> str | None:
        """Return operation mode of cover."""
        val = self._dp_operation_mode.value
        return val if isinstance(val, str) else None

    def _get_combined_value(
        self, *, level: float | None = None, tilt_level: float | None = None, keep_level: bool = False
    ) -> str | None:
        """Return the combined parameter."""
        if level is None and tilt_level is None:
            return None
        levels: list[str] = []
        if (tilt_pos := self.level_to_position(tilt_level)) is not None:
            levels.append(f"L2={tilt_pos}")
        # The closed end is a physical position, so it is read from the group channel; the level sent
        # otherwise is the written channel's (_kept_level).
        if keep_level and self._supports_keep_level and self._group_level != self._closed_level:
            levels.append(f"L={CPV_KEEP_VALUE}")
        elif (level_pos := self.level_to_position(level)) is not None:
            levels.append(f"L={level_pos}")

        if levels:
            return ",".join(levels)
        return None


class CustomDpIpDinRailBlind(CustomDpIpBlind):
    """Class for HomematicIP DIN rail blind data point (HmIP-DRBLI4, HmIPW-DRBL4)."""

    __slots__ = ()  # Required to prevent __dict__ creation (descriptors are class-level)

    _supports_keep_level: ClassVar[bool] = True


class CustomDpGarage(PositionMixin, CustomDataPoint, GarageDataPointProtocol):
    """Class for Homematic garage data point."""

    __slots__ = ("_cached_capabilities",)

    _category = DataPointCategory.COVER

    # Declarative data point field definitions
    _dp_door_command: Final = DataPointField(field=Field.DOOR_COMMAND, dpt=DpActionSelect)
    _dp_door_state: Final = DataPointField(field=Field.DOOR_STATE, dpt=DpSensor[str | None])
    _dp_section: Final = DataPointField(field=Field.SECTION, dpt=DpSensor[int | None])
    _validity_relevant_fields: ClassVar[frozenset[Field]] = frozenset({Field.DOOR_STATE})

    # Combined data point exposing the door's three discrete states
    # (closed/ventilation/open) as a SELECT-category entity. Home Assistant's
    # cover platform has no native ventilation state, so this makes the
    # ventilation command a first-class, tappable select without any
    # integration-side wiring.
    _dp_door_mode: Final = CombinedGarageDoorModeField(
        door_state_field=Field.DOOR_STATE,
        door_command_field=Field.DOOR_COMMAND,
        visible=True,
    )

    @property
    def current_position(self) -> int | None:
        """Return current position of the garage door ."""
        if self._dp_door_state.value == GarageDoorState.OPEN:
            return _CoverPosition.OPEN
        if self._dp_door_state.value == GarageDoorState.VENTILATION_POSITION:
            return _CoverPosition.VENT
        if self._dp_door_state.value == GarageDoorState.CLOSED:
            return _CoverPosition.CLOSED
        return None

    @property
    def is_closed(self) -> bool | None:
        """Return if the garage door is closed, or None if its position is not known."""
        if (door_state := self._dp_door_state.value) in (None, GarageDoorState.POSITION_UNKNOWN):
            return None
        return str(door_state) == GarageDoorState.CLOSED

    @property
    def is_closing(self) -> bool | None:
        """Return if the garage door is closing."""
        if self._dp_section.value is not None:
            return int(self._dp_section.value) == GarageDoorActivity.CLOSING
        return None

    @property
    def is_opening(self) -> bool | None:
        """Return if the garage door is opening."""
        if self._dp_section.value is not None:
            return int(self._dp_section.value) == GarageDoorActivity.OPENING
        return None

    @hm_property(cached=True)
    def capabilities(self) -> CoverCapabilities:
        """Return the cover capabilities."""
        return self._compute_capabilities()

    @bind_collector(enabled=False)
    async def close(self, *, collector: CallParameterCollector | None = None) -> None:
        """Close the garage door."""
        if not self.is_state_change(close=True):
            return
        await self._send_door_command(command=GarageDoorCommand.CLOSE, collector=collector)

    @override
    def is_state_change(self, **kwargs: Unpack[StateChangeArgs]) -> bool:
        """Check if the state changes due to kwargs."""
        if kwargs.get(_StateChangeArg.OPEN) is not None and self.current_position != _CoverPosition.OPEN:
            return True
        if kwargs.get(_StateChangeArg.VENT) is not None and self.current_position != _CoverPosition.VENT:
            return True
        if kwargs.get(_StateChangeArg.CLOSE) is not None and self.current_position != _CoverPosition.CLOSED:
            return True
        # The reported state is not the final one while another door command is unconfirmed.
        for arg, command in (
            (_StateChangeArg.OPEN, GarageDoorCommand.OPEN),
            (_StateChangeArg.VENT, GarageDoorCommand.PARTIAL_OPEN),
            (_StateChangeArg.CLOSE, GarageDoorCommand.CLOSE),
        ):
            if kwargs.get(arg) is not None and self._dp_door_command.has_diverging_command(value=command):
                return True
        return super().is_state_change(**kwargs)

    @bind_collector(enabled=False)
    async def open(self, *, collector: CallParameterCollector | None = None) -> None:
        """Open the garage door."""
        if not self.is_state_change(open=True):
            return
        await self._send_door_command(command=GarageDoorCommand.OPEN, collector=collector)

    @bind_collector(enabled=False)
    async def set_position(
        self,
        *,
        position: int | None = None,
        tilt_position: int | None = None,
        collector: CallParameterCollector | None = None,
    ) -> None:
        """Move the garage door to a specific position."""
        if position is None:
            return
        if _COVER_VENT_MAX_POSITION < position <= _CoverPosition.OPEN:
            await self.open(collector=collector)
        if _CoverPosition.VENT < position <= _COVER_VENT_MAX_POSITION:
            await self.vent(collector=collector)
        if _CoverPosition.CLOSED <= position <= _CoverPosition.VENT:
            await self.close(collector=collector)

    @bind_collector(enabled=False, priority=CommandPriority.CRITICAL)
    async def stop(self, *, collector: CallParameterCollector | None = None) -> None:
        """Stop the device if in motion."""
        await self._send_door_command(command=GarageDoorCommand.STOP, collector=collector)

    @bind_collector(enabled=False)
    async def vent(self, *, collector: CallParameterCollector | None = None) -> None:
        """Move the garage door to vent position."""
        if not self.is_state_change(vent=True):
            return
        await self._send_door_command(command=GarageDoorCommand.PARTIAL_OPEN, collector=collector)

    def _compute_capabilities(self) -> CoverCapabilities:
        """Compute static capabilities. Garage doors support position, stop, and vent."""
        return GARAGE_CAPABILITIES

    async def _send_door_command(self, *, command: GarageDoorCommand, collector: CallParameterCollector | None) -> None:
        """Send a door command, and show its mode unless the command failed or a newer one has replaced it."""
        sent_values = await self._dp_door_command.send_value(
            value=command, collector=collector, retry=False if command in OPENING_DOOR_COMMANDS else None
        )
        if sent_values or collector is not None:
            self._dp_door_mode.note_command(command=command)


# =============================================================================
# DeviceProfileRegistry Registration
# =============================================================================

# RF Cover
DeviceProfileRegistry.register(
    category=DataPointCategory.COVER,
    models=(
        "263 146",
        "263 147",
        "HM-LC-Bl1-FM",
        "HM-LC-Bl1-FM-2",
        "HM-LC-Bl1-PB-FM",
        "HM-LC-Bl1-SM",
        "HM-LC-Bl1-SM-2",
        "HM-LC-Bl1PBU-FM",
        "HM-LC-BlX",
        "ZEL STG RM FEP 230V",
    ),
    data_point_class=CustomDpCover,
    profile_type=DeviceProfile.RF_COVER,
)
DeviceProfileRegistry.register(
    category=DataPointCategory.COVER,
    models="HM-LC-Bl1-Velux",
    data_point_class=CustomDpCover,
    profile_type=DeviceProfile.RF_COVER,
    channels=(1, 2),
)
DeviceProfileRegistry.register(
    category=DataPointCategory.COVER,
    models="HMW-LC-Bl1",
    data_point_class=CustomDpCover,
    profile_type=DeviceProfile.RF_COVER,
    channels=(3,),
)

# RF Blind
DeviceProfileRegistry.register(
    category=DataPointCategory.COVER,
    models=("HM-LC-Ja1PBU-FM", "HM-LC-JaX"),
    data_point_class=CustomDpBlind,
    profile_type=DeviceProfile.RF_COVER,
)

# RF Window Drive
DeviceProfileRegistry.register(
    category=DataPointCategory.COVER,
    models="HM-Sec-Win",
    data_point_class=CustomDpWindowDrive,
    profile_type=DeviceProfile.RF_COVER,
    channels=(1,),
    extended=ExtendedDeviceConfig(
        additional_data_points={
            1: (Parameter.DIRECTION, Parameter.WORKING, Parameter.ERROR),
            2: (Parameter.LEVEL, Parameter.STATUS),
        }
    ),
)

# IP Cover
DeviceProfileRegistry.register(
    category=DataPointCategory.COVER,
    models=("HmIP-BROLL", "HmIP-FROLL"),
    data_point_class=CustomDpCover,
    profile_type=DeviceProfile.IP_COVER,
    channels=(4,),
)

# IP Blind
DeviceProfileRegistry.register(
    category=DataPointCategory.COVER,
    models=("HmIP-BBL", "HmIP-FBL"),
    data_point_class=CustomDpIpBlind,
    profile_type=DeviceProfile.IP_COVER,
    channels=(4,),
)
DeviceProfileRegistry.register(
    category=DataPointCategory.COVER,
    models="HmIP-DRBLI4",
    data_point_class=CustomDpIpDinRailBlind,
    profile_type=DeviceProfile.IP_COVER,
    channels=(10, 14, 18, 22),
)
DeviceProfileRegistry.register(
    category=DataPointCategory.COVER,
    models="HmIPW-DRBL4",
    data_point_class=CustomDpIpDinRailBlind,
    profile_type=DeviceProfile.IP_COVER,
    channels=(2, 6, 10, 14),
)

# IP HDM
DeviceProfileRegistry.register(
    category=DataPointCategory.COVER,
    models="HmIP-HDM",
    data_point_class=CustomDpIpBlind,
    profile_type=DeviceProfile.IP_HDM,
)

# IP Garage
DeviceProfileRegistry.register(
    category=DataPointCategory.COVER,
    models=("HmIP-MOD-HO", "HmIP-MOD-TM"),
    data_point_class=CustomDpGarage,
    profile_type=DeviceProfile.IP_GARAGE,
)
