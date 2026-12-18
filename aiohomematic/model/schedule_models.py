# SPDX-License-Identifier: MIT
# Copyright (c) 2021-2026
"""
Pydantic models for human-readable device schedules.

This module provides validated, human-readable schedule formats for non-climate devices
(switches, lights, covers, valves). The models use Pydantic for automatic validation
with clear error messages.

The schedule system converts between:
- **Raw format**: CCU paramset values (e.g., `{"01_WP_WEEKDAY": 127, "01_WP_FIXED_HOUR": 7}`)
- **Simple format**: Human-readable Pydantic models (e.g., `{"weekdays": ["MONDAY"], "time": "07:30"}`)

Example:
```python
from aiohomematic.model.schedule_models import SimpleScheduleEntry, SimpleSchedule

# Create a validated schedule entry
entry = SimpleScheduleEntry(
    weekdays=["MONDAY", "TUESDAY"],
    time="07:30",
    target_channels=["1_1"],
    level=1.0,
    duration="10s",
)

# Validation errors are raised automatically
entry = SimpleScheduleEntry(
    weekdays=["INVALID"],  # ValidationError: Invalid weekday
    time="25:00",          # ValidationError: Invalid time format
    level=1.5,             # ValidationError: Level must be <= 1.0
)
```

"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
import logging
import re
from typing import Annotated, Any, Final, Literal, cast

from pydantic import BaseModel, ConfigDict, Field, RootModel, ValidationInfo, field_validator, model_validator

from aiohomematic import i18n
from aiohomematic.const import (
    AstroType,
    DataPointCategory,
    LockAction,
    LockMode,
    LockPermission,
    ScheduleActorChannel,
    ScheduleCondition,
    ScheduleField,
    TimeBase,
    WeekdayInt,
)

# Schedule domains for domain-specific validation
# Maps to DataPointCategory values that support schedules
_LOGGER: Final = logging.getLogger(__name__)

SCHEDULE_DOMAINS: Final[frozenset[DataPointCategory]] = frozenset(
    {
        DataPointCategory.SWITCH,
        DataPointCategory.LIGHT,
        DataPointCategory.COVER,
        DataPointCategory.VALVE,
        DataPointCategory.LOCK,
    }
)

# Context key for passing domain information to Pydantic validators
SCHEDULE_DOMAIN_CONTEXT_KEY: Final[str] = "schedule_domain"


def _get_schedule_domain_from_context(*, info: ValidationInfo) -> DataPointCategory | None:
    """
    Extract schedule domain from Pydantic validation context.

    Args:
        info: Pydantic ValidationInfo containing optional context

    Returns:
        DataPointCategory if domain is set in context, None otherwise

    """
    if info.context is None:
        return None
    if (domain := info.context.get(SCHEDULE_DOMAIN_CONTEXT_KEY)) is None:
        return None
    if isinstance(domain, DataPointCategory) and domain in SCHEDULE_DOMAINS:
        return domain
    return None


class _JsonSerializableMixin:
    """Mixin to make Pydantic models JSON-serializable for orjson/Home Assistant."""

    def __json__(self: Any) -> dict[str, Any]:
        """Return JSON-serializable dict for orjson compatibility."""
        return cast(dict[str, Any], self.model_dump(mode="json"))

    def __reduce__(self: Any) -> tuple[Callable[..., Any], tuple[dict[str, Any]]]:
        """Support pickling by returning constructor and data."""
        return (self.__class__.model_validate, (cast(dict[str, Any], self.model_dump()),))


__all__ = [
    "SCHEDULE_DOMAINS",
    "SCHEDULE_DOMAIN_CONTEXT_KEY",
    "ClimateProfileSchedule",
    "ClimateSchedule",
    "ClimateSchedulePeriod",
    "ClimateWeekdaySchedule",
    "LockActionLiteral",
    "LockModeLiteral",
    "LockPermissionLiteral",
    "SimpleSchedule",
    "SimpleScheduleEntry",
    "TargetChannelInfo",
    "bit_to_channel_key",
    "channel_key_to_bitmask",
    "detect_lock_action",
    "detect_lock_mode",
    "detect_lock_permission",
    "parse_channel_locks",
]


@dataclass(frozen=True, slots=True)
class TargetChannelInfo:
    """Human-readable metadata for a schedule target channel."""

    channel_no: int
    channel_address: str
    name: str
    channel_type: str


# Valid weekday literals for validation
WeekdayLiteral = Literal["MONDAY", "TUESDAY", "WEDNESDAY", "THURSDAY", "FRIDAY", "SATURDAY", "SUNDAY"]

# Valid condition literals
ConditionLiteral = Literal[
    "fixed_time",
    "astro",
    "fixed_if_before_astro",
    "astro_if_before_fixed",
    "fixed_if_after_astro",
    "astro_if_after_fixed",
    "earliest",
    "latest",
]

# Valid astro type literals
AstroTypeLiteral = Literal["sunrise", "sunset"]

# Mapping from string to enum for conditions
_CONDITION_STR_TO_ENUM: Final[dict[str, ScheduleCondition]] = {
    "fixed_time": ScheduleCondition.FIXED_TIME,
    "astro": ScheduleCondition.ASTRO,
    "fixed_if_before_astro": ScheduleCondition.FIXED_IF_BEFORE_ASTRO,
    "astro_if_before_fixed": ScheduleCondition.ASTRO_IF_BEFORE_FIXED,
    "fixed_if_after_astro": ScheduleCondition.FIXED_IF_AFTER_ASTRO,
    "astro_if_after_fixed": ScheduleCondition.ASTRO_IF_AFTER_FIXED,
    "earliest": ScheduleCondition.EARLIEST_OF_FIXED_AND_ASTRO,
    "latest": ScheduleCondition.LATEST_OF_FIXED_AND_ASTRO,
}

_CONDITION_ENUM_TO_STR: Final[dict[ScheduleCondition, str]] = {v: k for k, v in _CONDITION_STR_TO_ENUM.items()}

# Mapping from string to enum for astro types
_ASTRO_STR_TO_ENUM: Final[dict[str, AstroType]] = {
    "sunrise": AstroType.SUNRISE,
    "sunset": AstroType.SUNSET,
}

_ASTRO_ENUM_TO_STR: Final[dict[AstroType, str]] = {v: k for k, v in _ASTRO_STR_TO_ENUM.items()}

# Mapping from string to enum for weekdays
_WEEKDAY_STR_TO_INT: Final[dict[str, WeekdayInt]] = {
    "SUNDAY": WeekdayInt.SUNDAY,
    "MONDAY": WeekdayInt.MONDAY,
    "TUESDAY": WeekdayInt.TUESDAY,
    "WEDNESDAY": WeekdayInt.WEDNESDAY,
    "THURSDAY": WeekdayInt.THURSDAY,
    "FRIDAY": WeekdayInt.FRIDAY,
    "SATURDAY": WeekdayInt.SATURDAY,
}

_WEEKDAY_INT_TO_STR: Final[dict[WeekdayInt, str]] = {v: k for k, v in _WEEKDAY_STR_TO_INT.items()}

# Channel pattern: X_Y where X=1-8, Y=1-3
_CHANNEL_PATTERN: Final = re.compile(r"^[1-8]_[1-3]$")

# Time pattern: HH:MM (00:00 - 23:59)
_TIME_PATTERN: Final = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")

# Duration pattern: number + unit (ms, s, min, h)
_DURATION_PATTERN: Final = re.compile(r"^(\d+)\s*(ms|s|min|h)$")

# Largest DURATION_FACTOR / RAMP_TIME_FACTOR that denotes a timed duration.
# The field holds 0..31 at every TimeBase: the paramset descriptions declare
# MAX 31, and the CCU's weekly-program editor clamps its factor input to that
# MAX at every base (HmIPWeeklyProgram.js, checkWPMinMaxValue). Only
# (HOUR_1, 31) is spoken for: the editor's duration field reads and writes it
# as "Dauerhaft" (see PERMANENT_DURATION), so a timed value at HOUR_1 stays at
# factor <= 30.
_MAX_DURATION_FACTOR: Final[int] = 31

# Reserved duration / ramp_time value for a switch point that does not expire.
# The CCU's weekly-program editor offers "Dauerhaft" as the alternative to
# entering a duration and writes exactly (HOUR_1, 31) for it
# (www/config/easymodes/js/HmIPWeeklyProgram.js, _getDurationMode). The same
# word is what the openccu-loom daemon reads back for that pair, on both the
# duration and the ramp time, so both backends report one schedule alike.
# ``None`` keeps its meaning: no value, the device's pair is left untouched.
PERMANENT_DURATION: Final = "permanent"
_PERMANENT_TIME_BASE: Final = TimeBase.HOUR_1
_PERMANENT_FACTOR: Final = 31


def _max_timed_factor(*, base: TimeBase) -> int:
    """Return the largest factor that is a timed duration at the given base."""
    return _PERMANENT_FACTOR - 1 if base == _PERMANENT_TIME_BASE else _MAX_DURATION_FACTOR


# TimeBase ordered by ascending granularity, with each base expressed in
# 100ms units. Used by the encoder when promoting to a larger base because the
# natural base would overflow the factor range.
_TIME_BASE_IN_100MS: Final[tuple[tuple[TimeBase, int], ...]] = (
    (TimeBase.MS_100, 1),  # 100ms
    (TimeBase.SEC_1, 10),  # 1s = 10 * 100ms
    (TimeBase.SEC_5, 50),  # 5s
    (TimeBase.SEC_10, 100),  # 10s
    (TimeBase.MIN_1, 600),  # 1min
    (TimeBase.MIN_5, 3000),  # 5min
    (TimeBase.MIN_10, 6000),  # 10min
    (TimeBase.HOUR_1, 36000),  # 1h
)

# Index of the "natural" TimeBase for each duration suffix in
# `_TIME_BASE_IN_100MS`. The encoder starts the search at this index so a
# duration like "5min" yields (MIN_1, 5) instead of being needlessly promoted
# to a finer-grained base with a larger factor.
_NATURAL_BASE_INDEX: Final[Mapping[str, int]] = {
    "ms": 0,  # MS_100
    "s": 1,  # SEC_1
    "min": 4,  # MIN_1
    "h": 7,  # HOUR_1
}

# Conversion of duration units to 100ms steps.
_DURATION_UNIT_IN_100MS: Final[Mapping[str, int]] = {
    "ms": 1,  # special-cased: value is divided by 100 below
    "s": 10,
    "min": 600,
    "h": 36000,
}

# Channel string to enum mapping
_CHANNEL_STR_TO_ENUM: Final[dict[str, ScheduleActorChannel]] = {
    "1_1": ScheduleActorChannel.CHANNEL_1_1,
    "1_2": ScheduleActorChannel.CHANNEL_1_2,
    "1_3": ScheduleActorChannel.CHANNEL_1_3,
    "2_1": ScheduleActorChannel.CHANNEL_2_1,
    "2_2": ScheduleActorChannel.CHANNEL_2_2,
    "2_3": ScheduleActorChannel.CHANNEL_2_3,
    "3_1": ScheduleActorChannel.CHANNEL_3_1,
    "3_2": ScheduleActorChannel.CHANNEL_3_2,
    "3_3": ScheduleActorChannel.CHANNEL_3_3,
    "4_1": ScheduleActorChannel.CHANNEL_4_1,
    "4_2": ScheduleActorChannel.CHANNEL_4_2,
    "4_3": ScheduleActorChannel.CHANNEL_4_3,
    "5_1": ScheduleActorChannel.CHANNEL_5_1,
    "5_2": ScheduleActorChannel.CHANNEL_5_2,
    "5_3": ScheduleActorChannel.CHANNEL_5_3,
    "6_1": ScheduleActorChannel.CHANNEL_6_1,
    "6_2": ScheduleActorChannel.CHANNEL_6_2,
    "6_3": ScheduleActorChannel.CHANNEL_6_3,
    "7_1": ScheduleActorChannel.CHANNEL_7_1,
    "7_2": ScheduleActorChannel.CHANNEL_7_2,
    "7_3": ScheduleActorChannel.CHANNEL_7_3,
    "8_1": ScheduleActorChannel.CHANNEL_8_1,
    "8_2": ScheduleActorChannel.CHANNEL_8_2,
    "8_3": ScheduleActorChannel.CHANNEL_8_3,
}

_CHANNEL_ENUM_TO_STR: Final[dict[ScheduleActorChannel, str]] = {v: k for k, v in _CHANNEL_STR_TO_ENUM.items()}

# Lock mode literals
LockModeLiteral = Literal["door_lock", "user_permission"]

# Lock action literals
LockActionLiteral = Literal[
    "lock_autorelock_end",
    "lock_autorelock_start",
    "unlock_autorelock_end",
    "autorelock_end",
]

# Lock permission literals
LockPermissionLiteral = Literal["granted", "not_granted"]

# Lock action string to enum mapping
_LOCK_ACTION_STR_TO_ENUM: Final[dict[str, LockAction]] = {
    "lock_autorelock_end": LockAction.LOCK_AUTORELOCK_END,
    "lock_autorelock_start": LockAction.LOCK_AUTORELOCK_START,
    "unlock_autorelock_end": LockAction.UNLOCK_AUTORELOCK_END,
    "autorelock_end": LockAction.AUTORELOCK_END,
}

_LOCK_ACTION_ENUM_TO_STR: Final[dict[LockAction, str]] = {v: k for k, v in _LOCK_ACTION_STR_TO_ENUM.items()}

# Lock action to raw values: (LEVEL, DURATION_BASE, DURATION_FACTOR)
_LOCK_ACTION_TO_RAW: Final[dict[LockAction, tuple[float, int, int]]] = {
    LockAction.LOCK_AUTORELOCK_END: (0.0, 7, 31),
    LockAction.LOCK_AUTORELOCK_START: (0.0, 0, 0),
    LockAction.UNLOCK_AUTORELOCK_END: (1.0, 7, 31),
    LockAction.AUTORELOCK_END: (1.01, 7, 31),
}

# Lock permission to raw LEVEL
_LOCK_PERMISSION_TO_LEVEL: Final[dict[LockPermission, float]] = {
    LockPermission.GRANTED: 1.0,
    LockPermission.NOT_GRANTED: 0.0,
}

# Lock permission string to enum mapping
_LOCK_PERMISSION_STR_TO_ENUM: Final[dict[str, LockPermission]] = {
    "granted": LockPermission.GRANTED,
    "not_granted": LockPermission.NOT_GRANTED,
}

_LOCK_PERMISSION_ENUM_TO_STR: Final[dict[LockPermission, str]] = {v: k for k, v in _LOCK_PERMISSION_STR_TO_ENUM.items()}

# Lock mode string to enum mapping
_LOCK_MODE_STR_TO_ENUM: Final[dict[str, LockMode]] = {
    "door_lock": LockMode.DOOR_LOCK,
    "user_permission": LockMode.USER_PERMISSION,
}

# Duration values for lock permission mode (always fixed)
_LOCK_PERMISSION_DURATION_BASE: Final = 7
_LOCK_PERMISSION_DURATION_FACTOR: Final = 31


def detect_lock_action(*, level: float, dur_base: int, dur_factor: int) -> LockActionLiteral:
    """Derive lock_action from raw LEVEL + DURATION values."""
    for action_enum, (action_level, action_db, action_df) in _LOCK_ACTION_TO_RAW.items():
        if level == action_level and dur_base == action_db and dur_factor == action_df:
            return cast(LockActionLiteral, _LOCK_ACTION_ENUM_TO_STR[action_enum])
    return "lock_autorelock_end"


def detect_lock_mode(*, target_channels: list[str]) -> LockModeLiteral:
    """Derive lock_mode from target_channels. Ch 1_x = door_lock, Ch 2_x-8_x = user_permission."""
    if any(ch.startswith("1_") for ch in target_channels):
        return "door_lock"
    return "user_permission"


def detect_lock_permission(*, level: float) -> LockPermissionLiteral:
    """Derive lock permission from raw LEVEL value."""
    return "granted" if level >= 0.5 else "not_granted"


class SimpleScheduleEntry(_JsonSerializableMixin, BaseModel):
    """
    Human-readable schedule entry with automatic validation.

    This model represents a single schedule slot for non-climate devices (switches,
    lights, covers, valves, locks). All fields use human-readable formats instead of
    raw CCU values.

    Attributes:
        weekdays: Days when the schedule triggers (e.g., ["MONDAY", "TUESDAY"])
        time: Trigger time in HH:MM format (e.g., "07:30")
        condition: Trigger condition type (default: "fixed_time")
        astro_type: Astro event type ("sunrise" or "sunset"), required for astro conditions
        astro_offset_minutes: Offset from astro event in minutes (-720 to 720)
        target_channels: Target actor channels (e.g., ["1_1", "2_1"])
        level: Output level 0.0-1.01 (0=off, 1=on for switches, 1.01=special lock value)
        level_2: Secondary level for covers (slat position), optional
        duration: On-duration in human format (e.g., "10s", "5min"), optional
        ramp_time: Ramp time for dimmers (e.g., "500ms", "2s"), optional
        lock_mode: Lock entry mode (door_lock or user_permission), optional
        lock_action: Lock action for door_lock mode, optional
        permission: Permission for user_permission mode, optional

    Example:
        >>> entry = SimpleScheduleEntry(
        ...     weekdays=["MONDAY", "FRIDAY"],
        ...     time="07:30",
        ...     target_channels=["1_1"],
        ...     level=1.0,
        ...     duration="10s",
        ... )

    """

    model_config = ConfigDict(
        frozen=True,
        extra="forbid",
        str_strip_whitespace=True,
    )

    # When to trigger
    weekdays: Annotated[
        list[WeekdayLiteral],
        Field(min_length=1, description="Days when schedule triggers"),
    ]
    time: Annotated[
        str,
        Field(description="Trigger time in HH:MM format (00:00 - 23:59)"),
    ]

    # Trigger condition
    condition: Annotated[
        ConditionLiteral,
        Field(default="fixed_time", description="Trigger condition type"),
    ]
    astro_type: Annotated[
        AstroTypeLiteral | None,
        Field(default=None, description="Astro event type (sunrise/sunset)"),
    ]
    astro_offset_minutes: Annotated[
        int,
        Field(default=0, ge=-720, le=720, description="Offset from astro event in minutes"),
    ]

    # What to control
    target_channels: Annotated[
        list[str],
        Field(default_factory=list, description="Target channels like '1_1', '2_1'"),
    ]
    level: Annotated[
        float,
        Field(ge=0.0, le=1.01, description="Output level 0.0-1.01 (1.01 is a special lock value)"),
    ]

    # Optional category-specific fields
    level_2: Annotated[
        float | None,
        Field(default=None, ge=0.0, le=1.0, description="Secondary level for covers (slat position)"),
    ]
    duration: Annotated[
        str | None,
        Field(default=None, description="On-duration like '10s', '5min', '1h'"),
    ]
    ramp_time: Annotated[
        str | None,
        Field(default=None, description="Ramp time like '500ms', '2s'"),
    ]

    # Lock-specific fields
    lock_mode: Annotated[
        LockModeLiteral | None,
        Field(default=None, description="Lock entry mode: door_lock or user_permission"),
    ]
    lock_action: Annotated[
        LockActionLiteral | None,
        Field(default=None, description="Lock action (only for door_lock mode)"),
    ]
    permission: Annotated[
        LockPermissionLiteral | None,
        Field(default=None, description="Permission value (only for user_permission mode)"),
    ]

    @field_validator("target_channels")
    @classmethod
    def validate_channels(cls, v: list[str]) -> list[str]:  # kwonly: disable
        """Validate channel format X_Y where X=1-8, Y=1-3."""
        for ch in v:
            if not _CHANNEL_PATTERN.match(ch):
                raise ValueError(i18n.tr(key="exception.model.schedule.invalid_channel_format", channel=ch))
        return v

    @model_validator(mode="wrap")
    @classmethod
    def validate_domain_constraints(  # kwonly: disable
        cls, values: Any, handler: Any, info: ValidationInfo
    ) -> SimpleScheduleEntry:
        """
        Validate domain-specific field constraints.

        This validator checks that fields are appropriate for the device domain:
        - SWITCH: level must be binary (0.0 or 1.0), no level_2, no ramp_time
        - LIGHT: no level_2 (slat position is cover-only)
        - COVER: no ramp_time, no duration (timing not applicable)
        - VALVE: no level_2, no ramp_time

        The domain is passed via validation context using SCHEDULE_DOMAIN_CONTEXT_KEY.
        If no domain is provided, validation passes (backward compatibility).
        """
        # First, run the standard validation
        result: SimpleScheduleEntry = cast(SimpleScheduleEntry, handler(values))

        # Get domain from context (if provided)
        if (domain := _get_schedule_domain_from_context(info=info)) is None:
            # No domain context - skip domain-specific validation
            return result

        # Dispatch to per-domain validator
        _validate_domain_specific(domain=domain, entry=result)

        return result

    @field_validator("duration", "ramp_time")
    @classmethod
    def validate_duration_format(cls, v: str | None) -> str | None:  # kwonly: disable
        """
        Validate duration format like '10s', '5min', '1h'.

        Also verifies that the value is encodable as ``(TimeBase, factor)`` with
        ``factor <= 31`` (``<= 30`` at HOUR_1). Values that fit no base
        (e.g., "31h", "301s") are rejected here rather than silently clamped on the
        device. ``"permanent"`` (case-insensitive) is the CCU's "Dauerhaft" and
        is normalised to lower case; ``None`` means no duration.
        """
        if v is None:
            return None
        if v.strip().lower() == PERMANENT_DURATION:
            return PERMANENT_DURATION
        if not _DURATION_PATTERN.match(v):
            raise ValueError(i18n.tr(key="exception.model.schedule.invalid_duration_format", duration=v))
        # Probe the encoder so unencodable values fail at validation time.
        convert_duration_to_base_factor(duration_str=v)
        return v

    @field_validator("time")
    @classmethod
    def validate_time(cls, v: str) -> str:  # kwonly: disable
        """Validate time format HH:MM."""
        if not _TIME_PATTERN.match(v):
            raise ValueError(i18n.tr(key="exception.model.schedule.invalid_time_format", time=v))
        return v

    @model_validator(mode="after")
    def validate_astro_fields(self) -> SimpleScheduleEntry:
        """Ensure astro_type is set when condition uses astro."""
        if self.condition != "fixed_time" and self.astro_type is None:
            raise ValueError(i18n.tr(key="exception.model.schedule.astro_type_required", condition=self.condition))
        return self


def _validate_switch_entry(entry: SimpleScheduleEntry) -> None:  # kwonly: disable
    """Validate domain-specific rules for SWITCH devices."""
    # Switches must have binary level (0.0 or 1.0)
    if entry.level not in (0.0, 1.0):
        raise ValueError(
            i18n.tr(
                key="exception.model.schedule.switch_level_not_binary",
                level=entry.level,
            )
        )
    # Switches don't support level_2 (slat position)
    if entry.level_2 is not None:
        raise ValueError(i18n.tr(key="exception.model.schedule.level_2_not_supported", domain="switch"))
    # Switches don't support ramp_time (dimming)
    if entry.ramp_time is not None:
        raise ValueError(i18n.tr(key="exception.model.schedule.ramp_time_not_supported", domain="switch"))


def _validate_light_entry(entry: SimpleScheduleEntry) -> None:  # kwonly: disable
    """Validate domain-specific rules for LIGHT devices."""
    # Lights don't support level_2 (slat position is cover-only)
    if entry.level_2 is not None:
        raise ValueError(i18n.tr(key="exception.model.schedule.level_2_not_supported", domain="light"))


def _validate_cover_entry(entry: SimpleScheduleEntry) -> None:  # kwonly: disable
    """Validate domain-specific rules for COVER devices."""
    # Covers don't support ramp_time
    if entry.ramp_time is not None:
        raise ValueError(i18n.tr(key="exception.model.schedule.ramp_time_not_supported", domain="cover"))
    # Covers don't support duration
    if entry.duration is not None:
        raise ValueError(i18n.tr(key="exception.model.schedule.duration_not_supported", domain="cover"))


def _validate_valve_entry(entry: SimpleScheduleEntry) -> None:  # kwonly: disable
    """Validate domain-specific rules for VALVE devices."""
    # Valves don't support level_2 (slat position)
    if entry.level_2 is not None:
        raise ValueError(i18n.tr(key="exception.model.schedule.level_2_not_supported", domain="valve"))
    # Valves don't support ramp_time
    if entry.ramp_time is not None:
        raise ValueError(i18n.tr(key="exception.model.schedule.ramp_time_not_supported", domain="valve"))


def _validate_lock_entry(entry: SimpleScheduleEntry) -> None:  # kwonly: disable
    """Validate domain-specific rules for LOCK devices."""
    # Lock mode is required
    if entry.lock_mode is None:
        raise ValueError(i18n.tr(key="exception.model.schedule.lock_mode_required"))
    # door_lock mode: lock_action required, permission forbidden
    if entry.lock_mode == "door_lock":
        if entry.lock_action is None:
            raise ValueError(i18n.tr(key="exception.model.schedule.lock_action_required"))
        if entry.permission is not None:
            raise ValueError(i18n.tr(key="exception.model.schedule.permission_not_allowed_in_door_lock_mode"))
    # user_permission mode: permission required, lock_action forbidden
    elif entry.lock_mode == "user_permission":
        if entry.permission is None:
            raise ValueError(i18n.tr(key="exception.model.schedule.permission_required"))
        if entry.lock_action is not None:
            raise ValueError(i18n.tr(key="exception.model.schedule.lock_action_not_allowed_in_user_permission_mode"))
    # Locks don't support level_2, ramp_time, or user-set duration
    if entry.level_2 is not None:
        raise ValueError(i18n.tr(key="exception.model.schedule.level_2_not_supported", domain="lock"))
    if entry.ramp_time is not None:
        raise ValueError(i18n.tr(key="exception.model.schedule.ramp_time_not_supported", domain="lock"))
    if entry.duration is not None:
        raise ValueError(i18n.tr(key="exception.model.schedule.duration_not_supported", domain="lock"))


_DOMAIN_VALIDATORS: Final[dict[DataPointCategory, Callable[[SimpleScheduleEntry], None]]] = {
    DataPointCategory.SWITCH: _validate_switch_entry,
    DataPointCategory.LIGHT: _validate_light_entry,
    DataPointCategory.COVER: _validate_cover_entry,
    DataPointCategory.VALVE: _validate_valve_entry,
    DataPointCategory.LOCK: _validate_lock_entry,
}

# Fields per domain that the domain validators reject (must be None on a
# domain-validated entry). Mirrors `_validate_*_entry`. Used by
# `convert_raw_group_to_simple_entry` to drop CCU paramset fields that don't
# apply to the device category — without this, a get/set round-trip fails
# whenever the CCU surfaces e.g. RAMP_TIME_BASE/FACTOR on a switch paramset.
_DOMAIN_UNSUPPORTED_FIELDS: Final[dict[DataPointCategory, frozenset[str]]] = {
    DataPointCategory.SWITCH: frozenset({"level_2", "ramp_time"}),
    DataPointCategory.LIGHT: frozenset({"level_2"}),
    DataPointCategory.COVER: frozenset({"ramp_time", "duration"}),
    DataPointCategory.VALVE: frozenset({"level_2", "ramp_time"}),
    DataPointCategory.LOCK: frozenset({"level_2", "ramp_time", "duration"}),
}


def _validate_domain_specific(*, domain: DataPointCategory, entry: SimpleScheduleEntry) -> None:
    """Apply domain-specific validation rules if a validator is registered."""
    if (validator := _DOMAIN_VALIDATORS.get(domain)) is not None:
        validator(entry)


class SimpleSchedule(_JsonSerializableMixin, BaseModel):
    """
    Complete schedule containing multiple entries.

    This model represents a complete device schedule with multiple time-based
    trigger entries. Each entry is identified by a group number (1-24).

    Attributes:
        entries: Dictionary mapping group numbers (1-24) to schedule entries

    Example:
        >>> schedule = SimpleSchedule(entries={
        ...     1: SimpleScheduleEntry(
        ...         weekdays=["MONDAY"],
        ...         time="07:00",
        ...         target_channels=["1_1"],
        ...         level=1.0,
        ...     ),
        ...     2: SimpleScheduleEntry(
        ...         weekdays=["MONDAY"],
        ...         time="22:00",
        ...         target_channels=["1_1"],
        ...         level=0.0,
        ...     ),
        ... })

    """

    model_config = ConfigDict(
        frozen=True,
        extra="forbid",
    )

    entries: Annotated[
        dict[int, SimpleScheduleEntry],
        Field(default_factory=dict, description="Schedule entries keyed by group number (1-24)"),
    ]

    @field_validator("entries")
    @classmethod
    def validate_entry_keys(  # kwonly: disable
        cls, v: dict[int, SimpleScheduleEntry]
    ) -> dict[int, SimpleScheduleEntry]:
        """Validate group numbers are in valid range 1-24."""
        for key in v:
            if not 1 <= key <= 24:
                raise ValueError(i18n.tr(key="exception.model.schedule.group_number_out_of_range", group=key))
        return v


# =============================================================================
# Conversion functions: Simple <-> Raw format
# =============================================================================


def convert_time_to_hour_minute(*, time_str: str) -> tuple[int, int]:
    """
    Convert time string to hour and minute integers.

    Args:
        time_str: Time in HH:MM format

    Returns:
        Tuple of (hour, minute)

    """
    if not (match := _TIME_PATTERN.match(time_str)):
        raise ValueError(i18n.tr(key="exception.model.schedule.invalid_time_format", time=time_str))
    return int(match.group(1)), int(match.group(2))


def convert_hour_minute_to_time(*, hour: int, minute: int) -> str:
    """
    Convert hour and minute to time string.

    Args:
        hour: Hour (0-23)
        minute: Minute (0-59)

    Returns:
        Time string in HH:MM format

    """
    return f"{hour:02d}:{minute:02d}"


def convert_duration_to_base_factor(*, duration_str: str) -> tuple[TimeBase, int]:
    """
    Convert human-readable duration to TimeBase enum and factor.

    Picks the smallest TimeBase where the value divides evenly and the factor
    is at most 31 (at most 30 at HOUR_1). The reserved word ``"permanent"``
    maps to the CCU's (HOUR_1, 31), which is why a timed value at HOUR_1 stops
    at 30; values that don't fit within a base unit are promoted to the
    next-larger base.

    Args:
        duration_str: Duration like "10s", "5min", "1h", "500ms", "45s", "40min"

    Returns:
        Tuple of (TimeBase, factor)

    Example:
        >>> convert_duration_to_base_factor(duration_str="10s")
        (TimeBase.SEC_1, 10)
        >>> convert_duration_to_base_factor(duration_str="45s")
        (TimeBase.SEC_5, 9)
        >>> convert_duration_to_base_factor(duration_str="40min")
        (TimeBase.MIN_5, 8)

    """
    if duration_str.strip().lower() == PERMANENT_DURATION:
        return _PERMANENT_TIME_BASE, _PERMANENT_FACTOR
    if not (match := _DURATION_PATTERN.match(duration_str)):
        raise ValueError(i18n.tr(key="exception.model.schedule.invalid_duration_format", duration=duration_str))

    value = int(match.group(1))
    unit = match.group(2)

    total_100ms = value * _DURATION_UNIT_IN_100MS[unit]

    if unit == "ms":
        # ms is special: pattern matched a literal millisecond value, so
        # collapse to 100ms steps. Sub-100ms granularity is not representable.
        if total_100ms % 100 != 0:
            raise ValueError(
                i18n.tr(
                    key="exception.model.schedule.duration_factor_out_of_range",
                    duration=duration_str,
                    max_factor=_MAX_DURATION_FACTOR,
                )
            )
        total_100ms //= 100

    # Start at the natural base for the input unit and promote to larger
    # bases only if factor exceeds the CCU max.
    start_index = _NATURAL_BASE_INDEX[unit]
    for base, base_in_100ms in _TIME_BASE_IN_100MS[start_index:]:
        if total_100ms % base_in_100ms != 0:
            continue
        if (factor := total_100ms // base_in_100ms) <= _max_timed_factor(base=base):
            return base, factor

    raise ValueError(
        i18n.tr(
            key="exception.model.schedule.duration_factor_out_of_range",
            duration=duration_str,
            max_factor=_MAX_DURATION_FACTOR,
        )
    )


def convert_base_factor_to_duration(*, base: TimeBase, factor: int) -> str:
    """
    Convert TimeBase enum and factor to human-readable duration.

    Args:
        base: TimeBase enum value
        factor: Multiplier for the base unit

    Returns:
        Duration string like "10s", "5min"

    """
    base_to_unit: dict[TimeBase, tuple[str, int]] = {
        TimeBase.MS_100: ("ms", 100),
        TimeBase.SEC_1: ("s", 1),
        TimeBase.SEC_5: ("s", 5),
        TimeBase.SEC_10: ("s", 10),
        TimeBase.MIN_1: ("min", 1),
        TimeBase.MIN_5: ("min", 5),
        TimeBase.MIN_10: ("min", 10),
        TimeBase.HOUR_1: ("h", 1),
    }

    unit, multiplier = base_to_unit.get(base, ("s", 1))
    total_value = factor * multiplier

    return f"{total_value}{unit}"


def convert_weekdays_to_list(*, weekday_enums: list[WeekdayInt]) -> list[str]:
    """Convert list of WeekdayInt enums to list of weekday strings."""
    return [_WEEKDAY_INT_TO_STR[w] for w in weekday_enums]


def convert_list_to_weekdays(*, weekday_strs: list[str]) -> list[WeekdayInt]:
    """Convert list of weekday strings to list of WeekdayInt enums."""
    return [_WEEKDAY_STR_TO_INT[w] for w in weekday_strs]


def bit_to_channel_key(*, bit: int) -> str:
    """Convert a bit position of the target channel mask to its channel key (e.g. 3 to '2_1')."""
    return _CHANNEL_ENUM_TO_STR[ScheduleActorChannel(1 << bit)]


def channel_key_to_bitmask(*, channel_key: str) -> int:
    """Convert a channel key (e.g. '1_1') to its bitmask value."""
    if (enum_val := _CHANNEL_STR_TO_ENUM.get(channel_key)) is None:
        msg = f"Unknown channel key: {channel_key}"
        raise ValueError(msg)
    return enum_val.value


def parse_channel_locks(*, locks_value: int, available_channels: Mapping[str, TargetChannelInfo]) -> dict[str, bool]:
    """
    Parse WEEK_PROGRAM_CHANNEL_LOCKS bitmask into per-channel enabled state.

    The bitmask uses INVERTED logic: a SET bit means the channel is LOCKED (inactive).
    0 = all channels active, 7 = channels 1-3 locked.
    We return True for ENABLED (active), so we invert the bit check.
    """
    return {
        key: not bool(locks_value & _CHANNEL_STR_TO_ENUM[key].value)
        for key in available_channels
        if key in _CHANNEL_STR_TO_ENUM
    }


def convert_channels_to_list(*, channel_enums: list[ScheduleActorChannel]) -> list[str]:
    """Convert list of ScheduleActorChannel enums to list of channel strings."""
    return [_CHANNEL_ENUM_TO_STR[c] for c in channel_enums]


def convert_list_to_channels(*, channel_strs: list[str]) -> list[ScheduleActorChannel]:
    """Convert list of channel strings to list of ScheduleActorChannel enums."""
    return [_CHANNEL_STR_TO_ENUM[c] for c in channel_strs]


def convert_condition_to_str(*, condition: ScheduleCondition) -> str:
    """Convert ScheduleCondition enum to string."""
    return _CONDITION_ENUM_TO_STR.get(condition, "fixed_time")


def convert_str_to_condition(*, condition_str: str) -> ScheduleCondition:
    """Convert string to ScheduleCondition enum."""
    return _CONDITION_STR_TO_ENUM.get(condition_str, ScheduleCondition.FIXED_TIME)


def convert_astro_to_str(*, astro: AstroType) -> str:
    """Convert AstroType enum to string."""
    return _ASTRO_ENUM_TO_STR.get(astro, "sunrise")


def convert_str_to_astro(*, astro_str: str) -> AstroType:
    """Convert string to AstroType enum."""
    return _ASTRO_STR_TO_ENUM.get(astro_str, AstroType.SUNRISE)


def _decode_time_pair(*, base_raw: object, factor_raw: object) -> str | None:
    """
    Return the duration string for a raw (TimeBase, factor) pair, or None if unset.

    A pair beyond the field's range that has no encoding at all, such as
    (SEC_1, 37), reads as None: the slot stays in the schedule and a write-back
    leaves the device's value untouched. Returning the timed string instead made
    the entry fail validation and dropped the whole slot.
    """
    if base_raw is None or not isinstance(factor_raw, (int, float)):
        return None
    if isinstance(base_raw, int):
        base = TimeBase(base_raw)
    elif isinstance(base_raw, TimeBase):
        base = base_raw
    else:
        base = TimeBase.MS_100
    if base == _PERMANENT_TIME_BASE and int(factor_raw) == _PERMANENT_FACTOR:
        return PERMANENT_DURATION
    duration = convert_base_factor_to_duration(base=base, factor=int(factor_raw))
    try:
        convert_duration_to_base_factor(duration_str=duration)
    except ValueError:
        _LOGGER.warning(i18n.tr(key="log.model.schedule.unencodable_time_pair", base=base.name, factor=int(factor_raw)))
        return None
    return duration


def _extract_ramp_time(*, group_data: dict[ScheduleField, object]) -> str | None:
    """Extract ramp_time from raw group data, or None if unset/invalid."""
    return _decode_time_pair(
        base_raw=group_data.get(ScheduleField.RAMP_TIME_BASE),
        factor_raw=group_data.get(ScheduleField.RAMP_TIME_FACTOR),
    )


def convert_raw_group_to_simple_entry(
    *,
    group_data: dict[ScheduleField, object],
    domain: DataPointCategory | None = None,
) -> SimpleScheduleEntry:
    """
    Convert a raw schedule group to a SimpleScheduleEntry.

    Args:
        group_data: Raw schedule group data from CCU
        domain: Device domain for lock-specific mapping

    Returns:
        Validated SimpleScheduleEntry

    """
    # Extract weekdays - cast to WeekdayInt list for type safety
    weekday_enums_raw = group_data.get(ScheduleField.WEEKDAY, [])
    weekday_enums: list[WeekdayInt] = list(weekday_enums_raw) if isinstance(weekday_enums_raw, list) else []
    weekdays_str = convert_weekdays_to_list(weekday_enums=weekday_enums) if weekday_enums else ["MONDAY"]
    # Cast to literal type - values are validated by convert_weekdays_to_list
    weekdays = cast(list[WeekdayLiteral], weekdays_str)

    # Extract time
    hour_raw = group_data.get(ScheduleField.FIXED_HOUR, 0)
    minute_raw = group_data.get(ScheduleField.FIXED_MINUTE, 0)
    hour = int(hour_raw) if isinstance(hour_raw, (int, float)) else 0
    minute = int(minute_raw) if isinstance(minute_raw, (int, float)) else 0
    time_str = convert_hour_minute_to_time(hour=hour, minute=minute)

    # Extract condition
    condition_enum_raw = group_data.get(ScheduleField.CONDITION, ScheduleCondition.FIXED_TIME)
    if isinstance(condition_enum_raw, int):
        condition_enum = ScheduleCondition(condition_enum_raw)
    elif isinstance(condition_enum_raw, ScheduleCondition):
        condition_enum = condition_enum_raw
    else:
        condition_enum = ScheduleCondition.FIXED_TIME
    condition_str = convert_condition_to_str(condition=condition_enum)
    # Cast to literal type - value is validated by convert_condition_to_str
    condition = cast(ConditionLiteral, condition_str)

    # Extract astro type
    astro_enum_raw = group_data.get(ScheduleField.ASTRO_TYPE, AstroType.SUNRISE)
    if isinstance(astro_enum_raw, int):
        astro_enum = AstroType(astro_enum_raw)
    elif isinstance(astro_enum_raw, AstroType):
        astro_enum = astro_enum_raw
    else:
        astro_enum = AstroType.SUNRISE
    astro_type: AstroTypeLiteral | None = (
        cast(AstroTypeLiteral, convert_astro_to_str(astro=astro_enum)) if condition != "fixed_time" else None
    )

    # Extract astro offset
    astro_offset_raw = group_data.get(ScheduleField.ASTRO_OFFSET, 0)
    astro_offset = int(astro_offset_raw) if isinstance(astro_offset_raw, (int, float)) else 0

    # Extract target channels - cast to ScheduleActorChannel list for type safety
    channel_enums_raw = group_data.get(ScheduleField.TARGET_CHANNELS, [])
    channel_enums: list[ScheduleActorChannel] = list(channel_enums_raw) if isinstance(channel_enums_raw, list) else []
    target_channels = convert_channels_to_list(channel_enums=channel_enums) if channel_enums else []

    # Extract level — allow 1.01 for lock special value
    level_raw = group_data.get(ScheduleField.LEVEL, 0)
    level = float(level_raw) if isinstance(level_raw, (int, float)) else 0.0
    # Clamp to valid range (0.0 - 1.01)
    level = max(0.0, min(1.01, level))

    # Extract raw duration values (needed for lock action detection)
    duration_base_raw = group_data.get(ScheduleField.DURATION_BASE)
    duration_factor_raw = group_data.get(ScheduleField.DURATION_FACTOR)

    # Lock-specific: derive lock_mode, lock_action, permission from raw values
    lock_mode: LockModeLiteral | None = None
    lock_action: LockActionLiteral | None = None
    permission_val: LockPermissionLiteral | None = None
    duration: str | None = None

    if domain == DataPointCategory.LOCK:
        if (lock_mode := detect_lock_mode(target_channels=target_channels)) == "door_lock":
            dur_base = int(duration_base_raw) if isinstance(duration_base_raw, (int, float)) else 7
            dur_factor = int(duration_factor_raw) if isinstance(duration_factor_raw, (int, float)) else 31
            lock_action = detect_lock_action(level=level, dur_base=dur_base, dur_factor=dur_factor)
        else:
            permission_val = detect_lock_permission(level=level)
        # Duration is not user-visible for locks (part of action encoding)
    # Non-lock: extract optional duration as human-readable string
    else:
        duration = _decode_time_pair(base_raw=duration_base_raw, factor_raw=duration_factor_raw)

    # Extract optional level_2 (for covers)
    # Clamp to [0.0, 1.0] — some devices (e.g. HmIP-BROLL) report values like 1.01
    level_2_raw = group_data.get(ScheduleField.LEVEL_2)
    level_2 = max(0.0, min(1.0, float(level_2_raw))) if isinstance(level_2_raw, (int, float)) else None

    # Extract optional ramp_time
    ramp_time = _extract_ramp_time(group_data=group_data)

    # Drop fields the domain doesn't support so the resulting entry survives a
    # round-trip through `SimpleSchedule.model_validate(..., context={domain})`.
    # The CCU MASTER paramset can include fields (e.g. RAMP_TIME_BASE/FACTOR on
    # HmIP-PSMCO) that have no semantic effect for the device category.
    if domain is not None and (unsupported := _DOMAIN_UNSUPPORTED_FIELDS.get(domain)):
        if "level_2" in unsupported:
            level_2 = None
        if "ramp_time" in unsupported:
            ramp_time = None
        if "duration" in unsupported:
            duration = None

    return SimpleScheduleEntry(
        weekdays=weekdays,
        time=time_str,
        condition=condition,
        astro_type=astro_type,
        astro_offset_minutes=astro_offset,
        target_channels=target_channels,
        level=level,
        level_2=level_2,
        duration=duration,
        ramp_time=ramp_time,
        lock_mode=lock_mode,
        lock_action=lock_action,
        permission=permission_val,
    )


def convert_simple_entry_to_raw_group(
    *,
    entry: SimpleScheduleEntry,
) -> dict[ScheduleField, object]:
    """
    Convert a SimpleScheduleEntry to raw schedule group format.

    Args:
        entry: Validated SimpleScheduleEntry

    Returns:
        Raw schedule group data for CCU

    """
    # Convert weekdays
    weekday_enums = convert_list_to_weekdays(weekday_strs=list(entry.weekdays))

    # Convert time
    hour, minute = convert_time_to_hour_minute(time_str=entry.time)

    # Convert condition
    condition_enum = convert_str_to_condition(condition_str=entry.condition)

    # Convert astro type
    astro_enum = convert_str_to_astro(astro_str=entry.astro_type) if entry.astro_type else AstroType.SUNRISE

    # Convert target channels
    channel_enums = convert_list_to_channels(channel_strs=entry.target_channels)

    # Build raw group — common fields
    raw_group: dict[ScheduleField, object] = {
        ScheduleField.WEEKDAY: weekday_enums,
        ScheduleField.FIXED_HOUR: hour,
        ScheduleField.FIXED_MINUTE: minute,
        ScheduleField.CONDITION: condition_enum,
        ScheduleField.ASTRO_TYPE: astro_enum,
        ScheduleField.ASTRO_OFFSET: entry.astro_offset_minutes,
        ScheduleField.TARGET_CHANNELS: channel_enums,
    }

    # Lock-specific: derive LEVEL and DURATION from lock_action/permission
    if entry.lock_mode is not None:
        if entry.lock_mode == "door_lock" and entry.lock_action is not None:
            action_enum = _LOCK_ACTION_STR_TO_ENUM[entry.lock_action]
            level_val, dur_base, dur_factor = _LOCK_ACTION_TO_RAW[action_enum]
            raw_group[ScheduleField.LEVEL] = level_val
            raw_group[ScheduleField.DURATION_BASE] = TimeBase(dur_base)
            raw_group[ScheduleField.DURATION_FACTOR] = dur_factor
        elif entry.lock_mode == "user_permission" and entry.permission is not None:
            perm_enum = _LOCK_PERMISSION_STR_TO_ENUM[entry.permission]
            raw_group[ScheduleField.LEVEL] = _LOCK_PERMISSION_TO_LEVEL[perm_enum]
            raw_group[ScheduleField.DURATION_BASE] = TimeBase(_LOCK_PERMISSION_DURATION_BASE)
            raw_group[ScheduleField.DURATION_FACTOR] = _LOCK_PERMISSION_DURATION_FACTOR
    else:
        # Non-lock: use level and optional duration directly
        raw_group[ScheduleField.LEVEL] = entry.level

        if entry.duration is not None:
            base, factor = convert_duration_to_base_factor(duration_str=entry.duration)
            raw_group[ScheduleField.DURATION_BASE] = base
            raw_group[ScheduleField.DURATION_FACTOR] = factor

    # Add optional fields
    if entry.level_2 is not None:
        raw_group[ScheduleField.LEVEL_2] = entry.level_2

    if entry.ramp_time is not None:
        base, factor = convert_duration_to_base_factor(duration_str=entry.ramp_time)
        raw_group[ScheduleField.RAMP_TIME_BASE] = base
        raw_group[ScheduleField.RAMP_TIME_FACTOR] = factor

    return raw_group


# =============================================================================
# Climate Schedule Pydantic Models
# =============================================================================


class ClimateSchedulePeriod(_JsonSerializableMixin, BaseModel):
    """
    A single temperature period in a climate simple schedule.

    This model validates a temperature period with start time, end time, and
    target temperature. Used for thermostats and climate devices.

    Attributes:
        starttime: Start time in "HH:MM" format (e.g., "06:00")
        endtime: End time in "HH:MM" format (e.g., "22:00")
        temperature: Target temperature in degrees Celsius

    Example:
        >>> period = ClimateSchedulePeriod(
        ...     starttime="06:00",
        ...     endtime="08:00",
        ...     temperature=21.0,
        ... )

    """

    model_config = ConfigDict(
        frozen=True,
        extra="forbid",
        str_strip_whitespace=True,
    )

    starttime: Annotated[
        str,
        Field(description="Start time in HH:MM format (00:00 - 24:00)"),
    ]
    endtime: Annotated[
        str,
        Field(description="End time in HH:MM format (00:00 - 24:00)"),
    ]
    temperature: Annotated[
        float,
        Field(description="Target temperature in degrees Celsius"),
    ]

    @field_validator("starttime", "endtime")
    @classmethod
    def validate_time_format(cls, v: str) -> str:  # kwonly: disable
        """Validate time format HH:MM (00:00 - 24:00)."""
        # Allow 24:00 as valid time for climate schedules
        if v == "24:00":
            return v
        if not _TIME_PATTERN.match(v):
            raise ValueError(i18n.tr(key="exception.model.schedule.invalid_time_format", time=v))
        return v

    @model_validator(mode="after")
    def validate_time_range(self) -> ClimateSchedulePeriod:
        """Ensure starttime is before endtime."""
        start_minutes = _time_to_minutes(time_str=self.starttime)
        end_minutes = _time_to_minutes(time_str=self.endtime)

        if start_minutes >= end_minutes:
            raise ValueError(
                i18n.tr(
                    key="exception.model.week_profile.validate.start_before_end",
                    start=self.starttime,
                    end=self.endtime,
                )
            )
        return self


class ClimateWeekdaySchedule(_JsonSerializableMixin, BaseModel):
    """
    Schedule for a single weekday with base temperature and heating periods.

    This model validates a complete daily schedule for climate devices (thermostats).
    It consists of a base temperature (used when no period is active) and a list of
    temperature periods with specific start/end times.

    Attributes:
        base_temperature: Default temperature when no period is active
        periods: List of temperature periods with start/end times

    Example:
        >>> schedule = ClimateWeekdaySchedule(
        ...     base_temperature=18.0,
        ...     periods=[
        ...         ClimateSchedulePeriod(starttime="06:00", endtime="08:00", temperature=21.0),
        ...         ClimateSchedulePeriod(starttime="17:00", endtime="22:00", temperature=21.0),
        ...     ],
        ... )

    """

    model_config = ConfigDict(
        frozen=True,
        extra="forbid",
    )

    base_temperature: Annotated[
        float,
        Field(description="Default temperature when no period is active"),
    ]
    periods: Annotated[
        list[ClimateSchedulePeriod],
        Field(default_factory=list, description="List of temperature periods"),
    ]

    @model_validator(mode="after")
    def validate_non_overlapping_periods(self) -> ClimateWeekdaySchedule:
        """Ensure periods do not overlap."""
        if not self.periods:
            return self

        # Sort periods by start time
        sorted_periods = sorted(self.periods, key=lambda p: _time_to_minutes(time_str=p.starttime))

        # Check for overlaps
        for i in range(len(sorted_periods) - 1):
            current_end = _time_to_minutes(time_str=sorted_periods[i].endtime)
            next_start = _time_to_minutes(time_str=sorted_periods[i + 1].starttime)

            if current_end > next_start:
                raise ValueError(
                    i18n.tr(
                        key="exception.model.week_profile.validate.overlap",
                        start=sorted_periods[i + 1].starttime,
                        end=sorted_periods[i].endtime,
                    )
                )

        return self


class ClimateProfileSchedule(_JsonSerializableMixin, RootModel[dict[str, ClimateWeekdaySchedule]]):
    """
    Schedule for all weekdays in a climate profile.

    This model validates a complete weekly schedule for a single profile (e.g., P1).
    It maps weekday names to their respective daily schedules.

    This is a RootModel that behaves like a dict, providing full backward compatibility
    with TypedDict usage (supports `in`, iteration, indexing, etc.).

    Example:
        >>> profile = ClimateProfileSchedule({
        ...     "MONDAY": ClimateWeekdaySchedule(base_temperature=18.0, periods=[...]),
        ...     "TUESDAY": ClimateWeekdaySchedule(base_temperature=18.0, periods=[...]),
        ... })
        >>> "MONDAY" in profile  # Works like a dict
        True
        >>> profile["MONDAY"]  # Dict-like access
        ClimateWeekdaySchedule(...)

    """

    root: dict[str, ClimateWeekdaySchedule]

    model_config = ConfigDict(frozen=True)

    def __contains__(self, key: object) -> bool:  # kwonly: disable
        """Check if key is in the schedule."""
        return key in self.root

    def __getitem__(self, key: str) -> ClimateWeekdaySchedule:  # kwonly: disable
        """Get weekday schedule by key."""
        return self.root[key]

    def __iter__(self):  # type: ignore[no-untyped-def]
        """Iterate over weekday keys."""
        return iter(self.root)

    def __len__(self) -> int:
        """Return number of weekdays in schedule."""
        return len(self.root)

    def get(  # kwonly: disable
        self, key: str, default: ClimateWeekdaySchedule | None = None
    ) -> ClimateWeekdaySchedule | None:
        """Get weekday schedule with default."""
        return self.root.get(key, default)

    def items(self):  # type: ignore[no-untyped-def]
        """Return items view."""
        return self.root.items()

    def keys(self):  # type: ignore[no-untyped-def]
        """Return keys view."""
        return self.root.keys()

    @model_validator(mode="after")
    def validate_weekday_keys(self) -> ClimateProfileSchedule:
        """Validate weekday names."""
        valid_weekdays = {"MONDAY", "TUESDAY", "WEDNESDAY", "THURSDAY", "FRIDAY", "SATURDAY", "SUNDAY"}
        for key in self.root:
            if key not in valid_weekdays:
                raise ValueError(i18n.tr(key="exception.model.schedule.invalid_weekday", weekday=key))
        return self

    def values(self):  # type: ignore[no-untyped-def]
        """Return values view."""
        return self.root.values()


class ClimateSchedule(_JsonSerializableMixin, RootModel[dict[str, ClimateProfileSchedule]]):
    """
    Complete climate schedule with all profiles.

    This model validates a complete device schedule with multiple profiles (P1-P6).
    Each profile contains weekly schedules for climate devices (thermostats).

    This is a RootModel that behaves like a dict, providing full backward compatibility
    with TypedDict usage (supports `in`, iteration, indexing, etc.).

    Example:
        >>> schedule = ClimateSchedule({
        ...     "P1": ClimateProfileSchedule({...}),
        ...     "P2": ClimateProfileSchedule({...}),
        ... })
        >>> "P1" in schedule  # Works like a dict
        True
        >>> schedule["P1"]  # Dict-like access
        ClimateProfileSchedule(...)

    """

    root: dict[str, ClimateProfileSchedule]

    model_config = ConfigDict(frozen=True)

    def __contains__(self, key: object) -> bool:  # kwonly: disable
        """Check if key is in the schedule."""
        return key in self.root

    def __getitem__(self, key: str) -> ClimateProfileSchedule:  # kwonly: disable
        """Get profile schedule by key."""
        return self.root[key]

    def __iter__(self):  # type: ignore[no-untyped-def]
        """Iterate over profile keys."""
        return iter(self.root)

    def __len__(self) -> int:
        """Return number of profiles in schedule."""
        return len(self.root)

    def get(  # kwonly: disable
        self, key: str, default: ClimateProfileSchedule | None = None
    ) -> ClimateProfileSchedule | None:
        """Get profile schedule with default."""
        return self.root.get(key, default)

    def items(self):  # type: ignore[no-untyped-def]
        """Return items view."""
        return self.root.items()

    def keys(self):  # type: ignore[no-untyped-def]
        """Return keys view."""
        return self.root.keys()

    @model_validator(mode="after")
    def validate_profile_keys(self) -> ClimateSchedule:
        """Validate profile names."""
        valid_profiles = {"P1", "P2", "P3", "P4", "P5", "P6"}
        for key in self.root:
            if key not in valid_profiles:
                raise ValueError(i18n.tr(key="exception.model.schedule.invalid_profile", profile=key))
        return self

    def values(self):  # type: ignore[no-untyped-def]
        """Return values view."""
        return self.root.values()


# =============================================================================
# Helper functions for climate schedule validation
# =============================================================================


def _time_to_minutes(*, time_str: str) -> int:
    """
    Convert time string to minutes since midnight.

    Args:
        time_str: Time in HH:MM format

    Returns:
        Minutes since midnight

    """
    if time_str == "24:00":
        return 1440  # 24 * 60
    if not (match := _TIME_PATTERN.match(time_str)):
        raise ValueError(i18n.tr(key="exception.model.schedule.invalid_time_format", time=time_str))
    hours = int(match.group(1))
    minutes = int(match.group(2))
    return hours * 60 + minutes
