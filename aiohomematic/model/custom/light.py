# SPDX-License-Identifier: MIT
# Copyright (c) 2021-2026
"""
Custom light data points for dimmers and colored lighting.

Public API of this module is defined by __all__.
"""

from collections.abc import Mapping
from enum import StrEnum, unique
import math
from typing import ClassVar, Final, TypedDict, Unpack, override

from aiohomematic.const import DataPointCategory, DataPointUsage, DeviceProfile, Field, Parameter, ProductGroup
from aiohomematic.interfaces.custom import LightDataPointProtocol
from aiohomematic.model.combined.field import CombinedHsColorField, CombinedTimerField
from aiohomematic.model.custom.capabilities.light import LightCapabilities
from aiohomematic.model.custom.data_point import CustomDataPoint
from aiohomematic.model.custom.field import DataPointField
from aiohomematic.model.custom.mixins import BrightnessMixin, StateChangeArgs, StateChangeTimerMixin
from aiohomematic.model.custom.registry import DeviceConfig, DeviceProfileRegistry, ExtendedDeviceConfig
from aiohomematic.model.data_point import CallParameterCollector, bind_collector
from aiohomematic.model.generic import DpActionSelect, DpFloat, DpInteger, DpSelect, DpSensor
from aiohomematic.property_decorators import DelegatedProperty, hm_property

# Activity states indicating LED is active
_ACTIVITY_STATES_ACTIVE: Final[frozenset[str]] = frozenset({"UP", "DOWN"})
_DIMMER_OFF: Final = 0.0
_EFFECT_OFF: Final = "Off"
_LEVEL_TO_BRIGHTNESS_MULTIPLIER: Final = 100
_MAX_BRIGHTNESS: Final = 255.0
_MAX_KELVIN: Final = 1000000
_MAX_MIREDS: Final = 500
_MAX_SATURATION: Final = 100.0
_MIN_BRIGHTNESS: Final = 0.0
_MIN_HUE: Final = 0.0
_MIN_MIREDS: Final = 153
_MIN_SATURATION: Final = 0.0
_NOT_USED: Final = 111600
_SATURATION_MULTIPLIER: Final = 100


@unique
class _DeviceOperationMode(StrEnum):
    """Enum with device operation modes."""

    PWM = "4_PWM"
    RGB = "RGB"
    RGBW = "RGBW"
    TUNABLE_WHITE = "2_TUNABLE_WHITE"


@unique
class _ColorBehaviour(StrEnum):
    """Enum with color behaviours."""

    DO_NOT_CARE = "DO_NOT_CARE"
    OFF = "OFF"
    OLD_VALUE = "OLD_VALUE"
    ON = "ON"


@unique
class FixedColor(StrEnum):
    """Enum with colors."""

    BLACK = "BLACK"
    BLUE = "BLUE"
    DO_NOT_CARE = "DO_NOT_CARE"
    GREEN = "GREEN"
    OLD_VALUE = "OLD_VALUE"
    PURPLE = "PURPLE"
    RED = "RED"
    TURQUOISE = "TURQUOISE"
    WHITE = "WHITE"
    YELLOW = "YELLOW"


@unique
class _StateChangeArg(StrEnum):
    """Enum with light state change arguments."""

    BRIGHTNESS = "brightness"
    COLOR_TEMP_KELVIN = "color_temp_kelvin"
    EFFECT = "effect"
    HS_COLOR = "hs_color"
    OFF = "off"
    ON = "on"
    ON_TIME = "on_time"
    RAMP_TIME = "ramp_time"


_NO_COLOR: Final = (
    FixedColor.BLACK,
    FixedColor.DO_NOT_CARE,
    FixedColor.OLD_VALUE,
)

_EXCLUDE_FROM_COLOR_BEHAVIOUR: Final = (
    _ColorBehaviour.DO_NOT_CARE,
    _ColorBehaviour.OFF,
    _ColorBehaviour.OLD_VALUE,
)

_OFF_COLOR_BEHAVIOUR: Final = (
    _ColorBehaviour.DO_NOT_CARE,
    _ColorBehaviour.OFF,
    _ColorBehaviour.OLD_VALUE,
)

FIXED_COLOR_TO_HS_CONVERTER: Mapping[str, tuple[float, float]] = {
    FixedColor.WHITE: (_MIN_HUE, _MIN_SATURATION),
    FixedColor.RED: (_MIN_HUE, _MAX_SATURATION),
    FixedColor.YELLOW: (60.0, _MAX_SATURATION),
    FixedColor.GREEN: (120.0, _MAX_SATURATION),
    FixedColor.TURQUOISE: (180.0, _MAX_SATURATION),
    FixedColor.BLUE: (240.0, _MAX_SATURATION),
    FixedColor.PURPLE: (300.0, _MAX_SATURATION),
}

# ON_TIME_LIST values mapping: (ms_value, enum_string)
# Used for flash timing in LED sequences
_ON_TIME_LIST_VALUES: Final[tuple[tuple[int, str], ...]] = (
    (100, "100MS"),
    (200, "200MS"),
    (300, "300MS"),
    (400, "400MS"),
    (500, "500MS"),
    (600, "600MS"),
    (700, "700MS"),
    (800, "800MS"),
    (900, "900MS"),
    (1000, "1S"),
    (2000, "2S"),
    (3000, "3S"),
    (4000, "4S"),
    (5000, "5S"),
)
_PERMANENTLY_ON: Final = "PERMANENTLY_ON"

# Repetitions constants
_NO_REPETITION: Final = "NO_REPETITION"
_INFINITE_REPETITIONS: Final = "INFINITE_REPETITIONS"
# The REPETITIONS value list of the sound players (HmIP-MP3P, HmIP-WRCD) ends at
# REPETITIONS_014 before INFINITE_REPETITIONS; the 256-entry lists belong to the
# *_PROFILE_REPETITIONS parameters of MASTER and LINK.
_MAX_REPETITIONS: Final = 14


def _convert_repetitions(*, repetitions: int | None) -> str:
    """
    Convert repetitions count to REPETITIONS VALUE_LIST value.

    Args:
        repetitions: Number of repetitions (0=none, 1-14=count, -1=infinite, None=none).

    Returns:
        VALUE_LIST string (NO_REPETITION, REPETITIONS_001-014, or INFINITE_REPETITIONS).

    Raises:
        ValueError: If repetitions is outside valid range (-1 to 14).

    """
    if repetitions is None or repetitions == 0:
        return _NO_REPETITION

    if repetitions == -1:
        return _INFINITE_REPETITIONS

    if repetitions < -1 or repetitions > _MAX_REPETITIONS:
        msg = f"Repetitions must be -1 (infinite), 0 (none), or 1-{_MAX_REPETITIONS}, got {repetitions}"
        raise ValueError(msg)

    return f"REPETITIONS_{repetitions:03d}"


def _convert_flash_time_to_on_time_list(*, flash_time_ms: int | None) -> str:
    """Convert flash time in milliseconds to nearest ON_TIME_LIST value."""
    if flash_time_ms is None or flash_time_ms <= 0:
        return _PERMANENTLY_ON

    # If flash_time is larger than 5000ms, use PERMANENTLY_ON
    if flash_time_ms > 5000:
        return _PERMANENTLY_ON

    # Find the closest match
    best_match = _PERMANENTLY_ON
    best_diff = math.inf

    for ms_value, enum_str in _ON_TIME_LIST_VALUES:
        if (diff := abs(ms_value - flash_time_ms)) < best_diff:
            best_diff = diff
            best_match = enum_str

    return best_match


class LightOnArgs(TypedDict, total=False):
    """Matcher for the light turn on arguments."""

    brightness: int
    color_temp_kelvin: int
    effect: str
    hs_color: tuple[float, float]
    on_time: float
    ramp_time: float


class LightOffArgs(TypedDict, total=False):
    """Matcher for the light turn off arguments."""

    on_time: float
    ramp_time: float


class SoundPlayerLedOnArgs(LightOnArgs, total=False):
    """Arguments for CustomDpSoundPlayerLed turn_on method (extends LightOnArgs)."""

    repetitions: int  # 0=none, 1-14=count, -1=infinite (converted to VALUE_LIST entry)
    flash_time: int  # Flash duration in milliseconds (converted to nearest VALUE_LIST entry)


class CustomDpDimmer(StateChangeTimerMixin, BrightnessMixin, CustomDataPoint, LightDataPointProtocol):
    """Base class for Homematic light data point."""

    __slots__ = ("_cached_capabilities",)

    _category = DataPointCategory.LIGHT

    # Whether a plain ``turn_on`` (no explicit ``on_time``/timer) must reset the
    # device-side ON_TIME duration to the ``_NOT_USED`` sentinel. Only signal
    # lights (``CustomDpIpFixedColorLight``) require this. For HmIP-RGBW /
    # HmIP-DRG-DALI sending the sentinel on a plain turn_on makes the device
    # switch off again immediately (#3210), so the default is False.
    _resets_on_time_on_turn_on: bool = False

    # Declarative data point field definitions
    _dp_group_level: Final = DataPointField(field=Field.GROUP_LEVEL, dpt=DpSensor[float | None])
    _dp_level: Final = DataPointField(field=Field.LEVEL, dpt=DpFloat)
    _dp_on_time = CombinedTimerField(value_field=Field.ON_TIME_VALUE)
    _dp_ramp_time = CombinedTimerField(value_field=Field.RAMP_TIME_VALUE)
    _validity_relevant_fields: ClassVar[frozenset[Field]] = frozenset({Field.LEVEL})

    @property
    def _channel_brightness(self) -> int | None:
        """Return brightness based on the LEVEL of the channel a command writes to."""
        return self.level_to_brightness(self._dp_level.value or _MIN_BRIGHTNESS)

    @property
    def _channel_is_on(self) -> bool:
        """Return on/off based on the LEVEL of the channel a command writes to."""
        level = self._dp_level.value
        return level is not None and level > _DIMMER_OFF

    @property
    def _commanded_brightness(self) -> int | None:
        """Return brightness based on the last commanded LEVEL (action channel)."""
        return self.level_to_brightness(self._effective_level or _MIN_BRIGHTNESS)

    @property
    def _commanded_is_on(self) -> bool | None:
        """Return on/off based on the last commanded LEVEL (action channel)."""
        level = self._effective_level
        return level is not None and level > _DIMMER_OFF

    @property
    def _effective_level(self) -> float | None:
        """
        Return the level used for state readings.

        For HmIP dimmers (``_dp_group_level`` parameter is ``LEVEL`` on the
        primary-1 channel) the action channel is the authoritative source;
        the state channel's semantics are device-specific (e.g. HmIP-FDT
        echoes a section summary on channel 1, not a 1:1 mirror). The HmIP
        path is therefore identical to the 2.7.0 lookup: ``_dp_level.value``,
        which already applies the optimistic value while a command is
        pending via ``_get_value`` (#3181).

        For RF dimmers (``_dp_group_level`` parameter is ``LEVEL_REAL``) the
        action channel streams intermediate ramp values, so the state
        channel is the stable mirror (#3166). The ramp window is bridged
        by the optimistic value and ``unconfirmed_last_value_send`` (#3177,
        #3178, #3179). When the action channel was modified more recently
        than the state channel last reported, use it instead — the state
        channel is about to catch up and the 4 ms gap would otherwise cause a
        flicker (#3177 follow-up). The state channel counts as reported when
        an event arrives, even with an unchanged value: the device sends
        ``LEVEL_REAL`` after every ``LEVEL`` event, and with virtual channels
        the output can stay where it was while the primary channel's own
        ``LEVEL`` changes, which showed the primary channel off while another
        channel held the output on (homematicip_local#1405). As a
        consequence, during a ramp not started by a command the primary
        channel shows the output it had until the ramp ends.

        A secondary channel of an RF dimmer with virtual channels reads its
        own ``LEVEL``: its ``LEVEL_REAL`` follows the output that all virtual
        channels drive together, so the state flipped between the own level
        and the output, whichever event came last (homematicip_local#1405).
        Only the primary channel reports the output, as with covers.
        """
        # HmIP dimmers: 2.7.0 behaviour — read the action channel directly
        # (optimistic priority is already applied inside _dp_level.value).
        if self._dp_group_level.parameter != Parameter.LEVEL_REAL:
            return self._dp_level.value

        # RF dimmer path below. Secondary virtual channels: own LEVEL only.
        if self.usage != DataPointUsage.CDP_PRIMARY:
            return self._dp_level.value
        if self._dp_level.is_optimistic:
            return self._dp_level.value
        if (pending := self._dp_level.unconfirmed_last_value_send) is not None:
            return pending
        level_value = self._dp_level.value
        group_level_value = self._dp_group_level.value
        if level_value is not None and group_level_value is not None:
            if self._dp_level.modified_at > self._dp_group_level.refreshed_at:
                return level_value
            return group_level_value
        if group_level_value is not None:
            return group_level_value
        return level_value

    @property
    def brightness(self) -> int | None:
        """Return the brightness of this light between min/max brightness."""
        return self.level_to_brightness(self._effective_level or _MIN_BRIGHTNESS)

    @property
    def brightness_pct(self) -> int | None:
        """Return the brightness in percent of this light."""
        return self.level_to_brightness_pct(self._effective_level or _MIN_BRIGHTNESS)

    @property
    def color_temp_kelvin(self) -> int | None:
        """Return the color temperature in kelvin."""
        return None

    @property
    def effect(self) -> str | None:
        """Return the current effect."""
        return None

    @property
    def effects(self) -> tuple[str, ...] | None:
        """Return the supported effects."""
        return None

    @property
    def group_brightness(self) -> int | None:
        """Return the group brightness of this light between min/max brightness."""
        if self._dp_group_level.value is not None:
            return self.level_to_brightness(self._dp_group_level.value)
        return None

    @property
    def group_brightness_pct(self) -> int | None:
        """Return the group brightness in percent of this light."""
        if self._dp_group_level.value is not None:
            return self.level_to_brightness_pct(self._dp_group_level.value)
        return None

    @property
    def has_color_temperature(self) -> bool:
        """Return True if light currently has color temperature."""
        return self.color_temp_kelvin is not None

    @property
    def has_effects(self) -> bool:
        """Return True if light currently has effects."""
        return self.effects is not None and len(self.effects) > 0

    @property
    def has_hs_color(self) -> bool:
        """Return True if light currently has hs color."""
        return self.hs_color is not None

    @property
    def hs_color(self) -> tuple[float, float] | None:
        """Return the hue and saturation color value [float, float]."""
        return None

    @property
    def is_on(self) -> bool | None:
        """Return true if dimmer is on."""
        level = self._effective_level
        return level is not None and level > _DIMMER_OFF

    @property
    def last_level(self) -> float | None:
        """Return the last non-default level value."""
        return self._dp_level.last_non_default_value

    @hm_property(cached=True)
    def capabilities(self) -> LightCapabilities:
        """Return the light capabilities."""
        return self._compute_capabilities()

    @override
    def is_state_change(self, **kwargs: Unpack[StateChangeArgs]) -> bool:
        """Check if the state changes due to kwargs."""
        if self.is_timer_state_change():
            return True
        if kwargs.get(_StateChangeArg.ON_TIME) is not None:
            return True
        if kwargs.get(_StateChangeArg.RAMP_TIME) is not None:
            return True
        # A command is dropped only when both the channel it writes (LEVEL) and the reported state
        # show the target. On the primary channel of an RF dimmer the state follows LEVEL_REAL, the
        # output of all virtual channels, which can equal the target while the own LEVEL differs;
        # dropping the command then left the own channel off (homematicip_local#1405). For HmIP
        # dimmers and secondary channels both values are the own LEVEL.
        if (
            kwargs.get(_StateChangeArg.ON) is not None
            and (self._commanded_is_on is not True or not self._channel_is_on)
            and len(kwargs) == 1
        ):
            return True
        if (
            kwargs.get(_StateChangeArg.OFF) is not None
            and (self._commanded_is_on is not False or self._channel_is_on)
            and len(kwargs) == 1
        ):
            return True
        if (brightness := kwargs.get("brightness")) is not None and (
            self._dp_level.has_diverging_command(value=self.brightness_to_level(brightness))
            or brightness != self._commanded_brightness
            or brightness != self._channel_brightness
        ):
            return True
        # The reported level is not the final one while an opposite command is unconfirmed.
        if kwargs.get(_StateChangeArg.OFF) is not None and self._dp_level.has_diverging_command(value=_DIMMER_OFF):
            return True
        if kwargs.get(_StateChangeArg.ON) is not None and any(
            level is not None and level <= _DIMMER_OFF for level in self._dp_level.pending_command_values
        ):
            return True
        if (hs_color := kwargs.get(_StateChangeArg.HS_COLOR)) is not None and hs_color != self.hs_color:
            return True
        if (
            color_temp_kelvin := kwargs.get(_StateChangeArg.COLOR_TEMP_KELVIN)
        ) is not None and color_temp_kelvin != self.color_temp_kelvin:
            return True
        if (effect := kwargs.get(_StateChangeArg.EFFECT)) is not None and effect != self.effect:
            return True
        return super().is_state_change(**kwargs)

    def set_last_level(self, *, value: float | None) -> None:
        """Set the last non-default level value."""
        self._dp_level.set_last_non_default_value(value=value)

    @bind_collector
    async def turn_off(
        self, *, collector: CallParameterCollector | None = None, **kwargs: Unpack[LightOffArgs]
    ) -> None:
        """Turn the light off."""
        self.reset_timer_on_time()
        if not self.is_state_change(off=True, **kwargs):
            return
        if kwargs.get("on_time") is None and kwargs.get("ramp_time") and self._dp_on_time.has_unit:
            await self._dp_on_time.send_value(value=_NOT_USED, collector=collector)
        if ramp_time := kwargs.get("ramp_time"):
            await self._dp_ramp_time.send_value(value=ramp_time, collector=collector)
        await self._dp_level.send_value(value=_DIMMER_OFF, collector=collector)

    @bind_collector
    async def turn_on(self, *, collector: CallParameterCollector | None = None, **kwargs: Unpack[LightOnArgs]) -> None:
        """Turn the light on."""
        if (on_time := kwargs.get("on_time")) is not None:
            self.set_timer_on_time(on_time=on_time)
        if not self.is_state_change(on=True, **kwargs):
            return

        if (timer := self.get_and_start_timer()) is not None:
            await self._dp_on_time.send_value(value=timer, collector=collector)
        elif self._resets_on_time_on_turn_on and self._dp_on_time.has_unit:
            await self._dp_on_time.send_value(value=_NOT_USED, collector=collector)
        if ramp_time := kwargs.get("ramp_time"):
            await self._dp_ramp_time.send_value(value=ramp_time, collector=collector)
        if not (brightness := kwargs.get("brightness", self._commanded_brightness)):
            brightness = int(_MAX_BRIGHTNESS)
        level = self.brightness_to_level(brightness)
        await self._dp_level.send_value(value=level, collector=collector)

    def _compute_capabilities(self) -> LightCapabilities:
        """Compute static capabilities based on DataPoint types."""
        return LightCapabilities(
            brightness=isinstance(self._dp_level, DpFloat),
            transition=self._dp_ramp_time.is_valid,
        )

    @override
    def _post_init(self) -> None:
        """Post action after initialisation of the data point fields."""
        super()._post_init()

        # The previous LEVEL can be reported once more right after a command, recorded for
        # HmIP-DRG-DALI. Taking it over flipped the state back and dropped
        # a turn_off sent before the confirmation. RF dimmers are covered by _effective_level.
        if self._device.product_group in (ProductGroup.HMIP, ProductGroup.HMIPW) and isinstance(
            self._dp_level, DpFloat
        ):
            self._dp_level.ignore_outdated_reports()


class CustomDpColorDimmer(CustomDpDimmer):
    """Class for Homematic dimmer with color data point."""

    __slots__ = ()  # Required to prevent __dict__ creation (descriptors are class-level)

    # Declarative data point field definitions
    _dp_color: Final = DataPointField(field=Field.COLOR, dpt=DpInteger)

    @property
    def hs_color(self) -> tuple[float, float] | None:
        """Return the hue and saturation color value [float, float]."""
        if (color := self._dp_color.value) is not None:
            if color >= 200:
                # 200 is a special case (white), so we have a saturation of 0.
                # Larger values are undefined.
                # For the sake of robustness we return "white" anyway.
                return _MIN_HUE, _MIN_SATURATION

            # For all other colors we assume saturation of 1
            return color / 200 * 360, _MAX_SATURATION
        return _MIN_HUE, _MIN_SATURATION

    @bind_collector
    async def turn_on(self, *, collector: CallParameterCollector | None = None, **kwargs: Unpack[LightOnArgs]) -> None:
        """Turn the light on."""
        if not self.is_state_change(on=True, **kwargs):
            return
        if (hs_color := kwargs.get("hs_color")) is not None:
            khue, ksaturation = hs_color
            hue = khue / 360
            saturation = ksaturation / _SATURATION_MULTIPLIER
            color = 200 if saturation < 0.1 else int(round(max(min(hue, 1), 0) * 199))
            await self._dp_color.send_value(value=color, collector=collector)
        await super().turn_on(collector=collector, **kwargs)


class CustomDpColorDimmerEffect(CustomDpColorDimmer):
    """Class for Homematic dimmer with color data point."""

    __slots__ = ()  # Required to prevent __dict__ creation (descriptors are class-level)

    _effects: tuple[str, ...] = (
        _EFFECT_OFF,
        "Slow color change",
        "Medium color change",
        "Fast color change",
        "Campemit",
        "Waterfall",
        "TV simulation",
    )

    # Declarative data point field definitions
    _dp_effect: Final = DataPointField(field=Field.PROGRAM, dpt=DpInteger)

    effects: Final = DelegatedProperty[tuple[str, ...] | None](path="_effects")

    @property
    def effect(self) -> str | None:
        """Return the current effect."""
        if self._dp_effect.value is not None:
            return self._effects[int(self._dp_effect.value)]
        return None

    @bind_collector
    async def turn_on(self, *, collector: CallParameterCollector | None = None, **kwargs: Unpack[LightOnArgs]) -> None:
        """Turn the light on."""
        if not self.is_state_change(on=True, **kwargs):
            return

        if "effect" not in kwargs and self.has_effects and self.effect != _EFFECT_OFF:
            await self._dp_effect.send_value(value=0, collector=collector, collector_order=5)

        if (
            self.has_effects
            and (effect := kwargs.get("effect")) is not None
            and (effect_idx := self._effects.index(effect)) is not None
        ):
            await self._dp_effect.send_value(value=effect_idx, collector=collector, collector_order=95)

        await super().turn_on(collector=collector, **kwargs)


class CustomDpColorTempDimmer(CustomDpDimmer):
    """Class for Homematic dimmer with color temperature."""

    __slots__ = ()  # Required to prevent __dict__ creation (descriptors are class-level)

    # Declarative data point field definitions
    _dp_color_level: Final = DataPointField(field=Field.COLOR_LEVEL, dpt=DpFloat)

    @property
    def color_temp_kelvin(self) -> int | None:
        """Return the color temperature in kelvin."""
        return math.floor(
            _MAX_KELVIN / int(_MAX_MIREDS - (_MAX_MIREDS - _MIN_MIREDS) * (self._dp_color_level.value or _DIMMER_OFF))
        )

    @bind_collector
    async def turn_on(self, *, collector: CallParameterCollector | None = None, **kwargs: Unpack[LightOnArgs]) -> None:
        """Turn the light on."""
        if not self.is_state_change(on=True, **kwargs):
            return
        if (color_temp_kelvin := kwargs.get("color_temp_kelvin")) is not None:
            color_level = (_MAX_MIREDS - math.floor(_MAX_KELVIN / color_temp_kelvin)) / (_MAX_MIREDS - _MIN_MIREDS)
            await self._dp_color_level.send_value(value=color_level, collector=collector)

        await super().turn_on(collector=collector, **kwargs)


class CustomDpIpRGBWLight(CustomDpDimmer):
    """Class for HomematicIP HmIP-RGBW light data point."""

    __slots__ = ()  # Required to prevent __dict__ creation (descriptors are class-level)

    # Declarative data point field definitions
    _dp_direction: Final = DataPointField(field=Field.DIRECTION, dpt=DpSensor[str | None])
    _dp_color_temperature_kelvin: Final = DataPointField(field=Field.COLOR_TEMPERATURE, dpt=DpInteger)
    _dp_device_operation_mode: Final = DataPointField(field=Field.DEVICE_OPERATION_MODE, dpt=DpSelect)
    _dp_effect: Final = DataPointField(field=Field.EFFECT, dpt=DpActionSelect)

    _dp_hs_color: Final = CombinedHsColorField(hue_field=Field.HUE, saturation_field=Field.SATURATION)
    _dp_hue: Final = DataPointField(field=Field.HUE, dpt=DpInteger)
    _dp_on_time = CombinedTimerField(value_field=Field.ON_TIME_VALUE, unit_field=Field.ON_TIME_UNIT)
    _dp_ramp_time = CombinedTimerField(value_field=Field.RAMP_TIME_VALUE, unit_field=Field.RAMP_TIME_UNIT)
    _dp_saturation: Final = DataPointField(field=Field.SATURATION, dpt=DpFloat)

    @property
    def _device_operation_mode(self) -> _DeviceOperationMode:
        """Return the device operation mode."""
        try:
            return _DeviceOperationMode(str(self._dp_device_operation_mode.value))
        except ValueError, AttributeError:
            # Fallback to a sensible default if the value is not set or unexpected
            return _DeviceOperationMode.RGBW

    @property
    def color_temp_kelvin(self) -> int | None:
        """Return the color temperature in kelvin."""
        if not self._dp_color_temperature_kelvin.value:
            return None
        return self._dp_color_temperature_kelvin.value

    @property
    def effects(self) -> tuple[str, ...] | None:
        """Return the supported effects."""
        return self._dp_effect.values or ()

    @property
    def has_color_temperature(self) -> bool:
        """Return True if light currently has color temperature (mode-dependent)."""
        return self._device_operation_mode == _DeviceOperationMode.TUNABLE_WHITE

    @property
    def has_effects(self) -> bool:
        """Return True if light currently has effects (mode-dependent)."""
        return (
            self._device_operation_mode != _DeviceOperationMode.PWM
            and self.effects is not None
            and len(self.effects) > 0
        )

    @property
    def has_hs_color(self) -> bool:
        """Return True if light currently has hs color (mode-dependent)."""
        return self._device_operation_mode in (
            _DeviceOperationMode.RGBW,
            _DeviceOperationMode.RGB,
        )

    @property
    def hs_color(self) -> tuple[float, float] | None:
        """Return the hue and saturation color value [float, float]."""
        return self._dp_hs_color.value

    @property
    def usage(self) -> DataPointUsage:
        """
        Return the data_point usage.

        Avoid creating data points that are not usable in selected device operation mode.
        """
        if (
            self._device_operation_mode in (_DeviceOperationMode.RGB, _DeviceOperationMode.RGBW)
            and self._channel.no in (2, 3, 4)
        ) or (self._device_operation_mode == _DeviceOperationMode.TUNABLE_WHITE and self._channel.no in (3, 4)):
            return DataPointUsage.NO_CREATE
        return self._get_data_point_usage()

    @bind_collector
    async def turn_on(self, *, collector: CallParameterCollector | None = None, **kwargs: Unpack[LightOnArgs]) -> None:
        """Turn the light on."""
        if on_time := (kwargs.get("on_time") or self.get_and_start_timer()):
            kwargs["on_time"] = on_time
        if not self.is_state_change(on=True, **kwargs):
            return
        if (hs_color := kwargs.get("hs_color")) is not None:
            await self._dp_hs_color.send_value(value=hs_color, collector=collector)
        if color_temp_kelvin := kwargs.get("color_temp_kelvin"):
            await self._dp_color_temperature_kelvin.send_value(value=color_temp_kelvin, collector=collector)
        if on_time is None and kwargs.get("ramp_time"):
            await self._dp_on_time.send_value(value=_NOT_USED, collector=collector)
        if self.has_effects and (effect := kwargs.get("effect")) is not None:
            await self._dp_effect.send_value(value=effect, collector=collector)

        await super().turn_on(collector=collector, **kwargs)


class CustomDpIpRGBWColorTempLight(CustomDpIpRGBWLight):
    """
    Class for HomematicIP HmIP-LSC light data point.

    The HmIP-LSC uses RGBW hardware but, unlike the HmIP-RGBW, has no
    ``DEVICE_OPERATION_MODE`` parameter. It supports full color (hue/saturation)
    *and* color temperature and switches between them at runtime. The device
    reports the currently inactive mode as an empty value — ``COLOR_TEMPERATURE``
    is empty while a color is set, and ``HUE`` is empty while a color temperature
    is set — so the active color mode is derived directly from which value is
    present. This mirrors how Home Assistant's own tplink/LIFX integrations
    report the color mode for lights that support both modes at once.
    """

    __slots__ = ()  # Required to prevent __dict__ creation (descriptors are class-level)

    @property
    def has_color_temperature(self) -> bool:
        """Return True if color temperature is the active color mode."""
        return self.color_temp_kelvin is not None

    @property
    def has_hs_color(self) -> bool:
        """Return True if hue/saturation is the active color mode."""
        return not self.has_color_temperature

    def _compute_capabilities(self) -> LightCapabilities:
        """Compute static capabilities. Both hs_color and color_temperature are always supported."""
        return LightCapabilities(
            brightness=isinstance(self._dp_level, DpFloat),
            transition=self._dp_ramp_time.is_valid,
            hs_color=True,
            color_temperature=True,
        )


class CustomDpIpDrgDaliLight(CustomDpDimmer):
    """Class for HomematicIP HmIP-DRG-DALI light data point."""

    __slots__ = ()  # Required to prevent __dict__ creation (descriptors are class-level)

    # Declarative data point field definitions
    _dp_color_temperature_kelvin: Final = DataPointField(field=Field.COLOR_TEMPERATURE, dpt=DpInteger)
    _dp_effect: Final = DataPointField(field=Field.EFFECT, dpt=DpActionSelect)
    _dp_hs_color: Final = CombinedHsColorField(hue_field=Field.HUE, saturation_field=Field.SATURATION)
    _dp_hue: Final = DataPointField(field=Field.HUE, dpt=DpInteger)
    _dp_on_time = CombinedTimerField(value_field=Field.ON_TIME_VALUE, unit_field=Field.ON_TIME_UNIT)
    _dp_ramp_time = CombinedTimerField(value_field=Field.RAMP_TIME_VALUE, unit_field=Field.RAMP_TIME_UNIT)
    _dp_saturation: Final = DataPointField(field=Field.SATURATION, dpt=DpFloat)

    @property
    def color_temp_kelvin(self) -> int | None:
        """Return the color temperature in kelvin."""
        if not self._dp_color_temperature_kelvin.value:
            return None
        return self._dp_color_temperature_kelvin.value

    @property
    def effects(self) -> tuple[str, ...] | None:
        """Return the supported effects."""
        return self._dp_effect.values or ()

    @property
    def hs_color(self) -> tuple[float, float] | None:
        """Return the hue and saturation color value [float, float]."""
        return self._dp_hs_color.value

    @bind_collector
    async def turn_on(self, *, collector: CallParameterCollector | None = None, **kwargs: Unpack[LightOnArgs]) -> None:
        """Turn the light on."""
        if not self.is_state_change(on=True, **kwargs):
            return
        if (hs_color := kwargs.get("hs_color")) is not None:
            await self._dp_hs_color.send_value(value=hs_color, collector=collector)
        if color_temp_kelvin := kwargs.get("color_temp_kelvin"):
            await self._dp_color_temperature_kelvin.send_value(value=color_temp_kelvin, collector=collector)
        if kwargs.get("on_time") is None and kwargs.get("ramp_time"):
            await self._dp_on_time.send_value(value=_NOT_USED, collector=collector)
        if self.has_effects and (effect := kwargs.get("effect")) is not None:
            await self._dp_effect.send_value(value=effect, collector=collector)

        await super().turn_on(collector=collector, **kwargs)


class CustomDpIpFixedColorLight(CustomDpDimmer):
    """Class for HomematicIP HmIP-BSL light data point."""

    __slots__ = ("_effect_list",)  # Keep instance variable, descriptors are class-level

    # Signal lights must reset the device-side ON_TIME duration on every plain
    # turn_on (#3111); RGBW/DRG-DALI must not (#3210).
    _resets_on_time_on_turn_on = True

    # Declarative data point field definitions
    _dp_channel_color: Final = DataPointField(field=Field.CHANNEL_COLOR, dpt=DpSensor[str | None])
    _dp_color: Final = DataPointField(field=Field.COLOR, dpt=DpSelect)
    _dp_effect: Final = DataPointField(field=Field.COLOR_BEHAVIOUR, dpt=DpSelect)
    _dp_on_time = CombinedTimerField(value_field=Field.ON_TIME_VALUE, unit_field=Field.ON_TIME_UNIT)
    _dp_ramp_time = CombinedTimerField(value_field=Field.RAMP_TIME_VALUE, unit_field=Field.RAMP_TIME_UNIT)

    _effect_list: tuple[str, ...]

    channel_color_name: Final = DelegatedProperty[str | None](path="_dp_channel_color.value")
    effects: Final = DelegatedProperty[tuple[str, ...] | None](path="_effect_list")

    @property
    def channel_hs_color(self) -> tuple[float, float] | None:
        """Return the channel hue and saturation color value [float, float]."""
        if self._dp_channel_color.value is not None:
            return FIXED_COLOR_TO_HS_CONVERTER.get(self._dp_channel_color.value, (_MIN_HUE, _MIN_SATURATION))
        return None

    @property
    def color_name(self) -> str | None:
        """Return the name of the color."""
        val = self._dp_color.value
        return val if isinstance(val, str) else None

    @property
    def effect(self) -> str | None:
        """Return the current effect."""
        if (effect := self._dp_effect.value) is not None and effect in self._effect_list:
            return effect if isinstance(effect, str) else None
        return None

    @property
    def hs_color(self) -> tuple[float, float] | None:
        """Return the hue and saturation color value [float, float]."""
        if (
            self._dp_color.value is not None
            and isinstance(self._dp_color.value, str)
            and (hs_color := FIXED_COLOR_TO_HS_CONVERTER.get(self._dp_color.value)) is not None
        ):
            return hs_color
        return _MIN_HUE, _MIN_SATURATION

    @bind_collector
    async def turn_on(self, *, collector: CallParameterCollector | None = None, **kwargs: Unpack[LightOnArgs]) -> None:
        """Turn the light on."""
        if not self.is_state_change(on=True, **kwargs):
            return
        if (hs_color := kwargs.get("hs_color")) is not None:
            simple_rgb_color = hs_color_to_fixed_converter(color=hs_color)
            await self._dp_color.send_value(value=simple_rgb_color, collector=collector)
        elif self.color_name in _NO_COLOR:
            await self._dp_color.send_value(value=FixedColor.WHITE, collector=collector)
        if (effect := kwargs.get("effect")) is not None and effect in self._effect_list:
            await self._dp_effect.send_value(value=effect, collector=collector)
        elif self._dp_effect.value not in self._effect_list:
            await self._dp_effect.send_value(value=_ColorBehaviour.ON, collector=collector)
        elif (color_behaviour := self._dp_effect.value) is not None:
            await self._dp_effect.send_value(value=color_behaviour, collector=collector)

        await super().turn_on(collector=collector, **kwargs)

    @override
    def _post_init(self) -> None:
        """Post action after initialisation of the data point fields."""
        super()._post_init()

        self._effect_list = (
            tuple(str(item) for item in self._dp_effect.values if item not in _EXCLUDE_FROM_COLOR_BEHAVIOUR)
            if (self._dp_effect and self._dp_effect.values)
            else ()
        )


def hs_color_to_fixed_converter(*, color: tuple[float, float]) -> str:
    """
    Convert the given color to the reduced color of the device.

    Device contains only 8 colors including white and black,
    so a conversion is required.
    """
    hue: int = int(color[0])
    if int(color[1]) < 5:
        return FixedColor.WHITE
    if 30 < hue <= 90:
        return FixedColor.YELLOW
    if 90 < hue <= 150:
        return FixedColor.GREEN
    if 150 < hue <= 210:
        return FixedColor.TURQUOISE
    if 210 < hue <= 270:
        return FixedColor.BLUE
    if 270 < hue <= 330:
        return FixedColor.PURPLE
    return FixedColor.RED


class CustomDpSoundPlayerLed(CustomDpDimmer):
    """Class for HomematicIP sound player LED data point (HmIP-MP3P channel 6)."""

    __slots__ = ()  # Required to prevent __dict__ creation (descriptors are class-level)

    # Additional declarative data point field definitions for LED channel
    # Note: _dp_level is inherited from CustomDpDimmer
    _dp_on_time = CombinedTimerField(value_field=Field.DURATION_VALUE, unit_field=Field.DURATION_UNIT)
    _dp_ramp_time = CombinedTimerField(value_field=Field.RAMP_TIME_VALUE, unit_field=Field.RAMP_TIME_UNIT)
    _dp_color: Final = DataPointField(field=Field.COLOR, dpt=DpSelect)
    _dp_on_time_list: Final = DataPointField(field=Field.ON_TIME_LIST, dpt=DpActionSelect)
    _dp_repetitions: Final = DataPointField(field=Field.REPETITIONS, dpt=DpActionSelect)
    _dp_direction: Final = DataPointField(field=Field.DIRECTION, dpt=DpSensor[str | None])

    # Expose available options via DelegatedProperty (from VALUE_LISTs)
    available_colors: Final = DelegatedProperty[tuple[str, ...] | None](path="_dp_color.values")

    @property
    def color_name(self) -> str | None:
        """Return the name of the color."""
        val = self._dp_color.value
        return val if isinstance(val, str) else None

    @property
    def hs_color(self) -> tuple[float, float] | None:
        """Return the hue and saturation color value [float, float]."""
        if (
            self._dp_color.value is not None
            and isinstance(self._dp_color.value, str)
            and (hs_color := FIXED_COLOR_TO_HS_CONVERTER.get(self._dp_color.value)) is not None
        ):
            return hs_color
        return _MIN_HUE, _MIN_SATURATION

    @bind_collector
    async def turn_off(
        self,
        *,
        collector: CallParameterCollector | None = None,
        **kwargs: Unpack[LightOffArgs],
    ) -> None:
        """Turn off the LED."""
        self.reset_timer_on_time()
        await self._dp_level.send_value(value=0.0, collector=collector)
        await self._dp_color.send_value(value=FixedColor.BLACK, collector=collector)
        await self._dp_on_time.send_value(value=0.0, collector=collector)

    @bind_collector
    async def turn_on(
        self,
        *,
        collector: CallParameterCollector | None = None,
        **kwargs: Unpack[SoundPlayerLedOnArgs],
    ) -> None:
        """
        Turn on the LED with optional color and brightness settings.

        API is comparable to CustomDpIpFixedColorLight.

        Args:
            collector: Optional call parameter collector.
            **kwargs: LED parameters from SoundPlayerLedOnArgs (extends LightOnArgs):
                brightness: Brightness 0-255 (converted to 0.0-1.0 for device).
                hs_color: Hue/saturation tuple for color selection.
                on_time: Duration in seconds (auto-converted to value+unit via CombinedTimerField).
                ramp_time: Ramp time in seconds (auto-converted to value+unit via CombinedTimerField).
                repetitions: 0=none, 1-14=count, -1=infinite (converted to VALUE_LIST).
                flash_time: Flash duration in ms (converted to nearest ON_TIME_LIST value).

        """
        # Handle timer like CustomDpDimmer: store if passed, then retrieve via get_and_start_timer
        if (on_time_arg := kwargs.get("on_time")) is not None:
            self.set_timer_on_time(on_time=on_time_arg)

        # Convert brightness from 0-255 to 0.0-1.0
        brightness_int = kwargs.get("brightness")
        brightness = self.brightness_to_level(brightness_int) if brightness_int is not None else 1.0

        # Use pre-set timer (from set_timer_on_time) or fall back to kwargs/default
        on_time = self.get_and_start_timer() or kwargs.get("on_time", 0.0)
        ramp_time = kwargs.get("ramp_time", 0.0)
        repetitions_value = _convert_repetitions(repetitions=kwargs.get("repetitions"))
        flash_time_value = _convert_flash_time_to_on_time_list(flash_time_ms=kwargs.get("flash_time"))

        # Handle color: convert hs_color or default to WHITE (like CustomDpIpFixedColorLight)
        if (hs_color := kwargs.get("hs_color")) is not None:
            color = hs_color_to_fixed_converter(color=hs_color)
        elif self.color_name in _NO_COLOR:
            color = FixedColor.WHITE
        else:
            color = self.color_name or FixedColor.WHITE

        # Send parameters - order matters for batching
        await self._dp_level.send_value(value=brightness, collector=collector)
        await self._dp_color.send_value(value=color, collector=collector)
        await self._dp_on_time_list.send_value(value=flash_time_value, collector=collector)
        await self._dp_repetitions.send_value(value=repetitions_value, collector=collector)
        await self._dp_ramp_time.send_value(value=ramp_time, collector=collector)
        await self._dp_on_time.send_value(value=on_time, collector=collector)


# =============================================================================
# DeviceProfileRegistry Registration
# =============================================================================

# Data-driven RF Dimmer registrations: (models, channels or None)
_RF_DIMMER_REGISTRATIONS: Final[tuple[tuple[str | tuple[str, ...], tuple[int, ...] | None], ...]] = (
    # Simple RF Dimmer (no specific channels)
    (("263 132", "263 134", "HSS-DX"), None),
    ("HM-LC-Dim1T-FM-LF", None),
    (("HM-LC-Dim1L-Pl-2", "HM-LC-Dim1T-Pl-2"), None),
    # RF Dimmer with specific channels
    ("HM-DW-WM", (1, 2, 3, 4)),
    ("HM-LC-Dim1T-DR", (1, 2, 3)),
    (("HM-LC-Dim2L-CV", "HM-LC-Dim2L-SM", "HM-LC-Dim2T-SM"), (1, 2)),
    (("HM-LC-Dim2L-SM-2", "HM-LC-Dim2T-SM-2"), (1, 2, 3, 4, 5, 6)),
    ("HMW-LC-Dim1L-DR", (3,)),
    ("OLIGO.smart.iq.HM", (1, 2, 3, 4, 5, 6)),
)

for _models, _channels in _RF_DIMMER_REGISTRATIONS:
    if _channels is not None:
        DeviceProfileRegistry.register(
            category=DataPointCategory.LIGHT,
            models=_models,
            data_point_class=CustomDpDimmer,
            profile_type=DeviceProfile.RF_DIMMER,
            channels=_channels,
        )
    else:
        DeviceProfileRegistry.register(
            category=DataPointCategory.LIGHT,
            models=_models,
            data_point_class=CustomDpDimmer,
            profile_type=DeviceProfile.RF_DIMMER,
        )

# RF Dimmer with virtual channels
DeviceProfileRegistry.register(
    category=DataPointCategory.LIGHT,
    models=(
        "263 133",
        "HM-LC-AO-SM",
        "HM-LC-Dim1L-CV",
        "HM-LC-Dim1L-CV-2",
        "HM-LC-Dim1L-Pl",
        "HM-LC-Dim1L-Pl-3",
        "HM-LC-Dim1PWM-CV",
        "HM-LC-Dim1PWM-CV-2",
        "HM-LC-Dim1T-CV",
        "HM-LC-Dim1T-CV-2",
        "HM-LC-Dim1T-FM",
        "HM-LC-Dim1T-FM-2",
        "HM-LC-Dim1T-Pl",
        "HM-LC-Dim1T-Pl-3",
        "HM-LC-Dim1TPBU-FM",
        "HM-LC-Dim1TPBU-FM-2",
    ),
    data_point_class=CustomDpDimmer,
    profile_type=DeviceProfile.RF_DIMMER_WITH_VIRT_CHANNEL,
)

# RF Dimmer with color temperature
DeviceProfileRegistry.register(
    category=DataPointCategory.LIGHT,
    models="HM-LC-DW-WM",
    data_point_class=CustomDpColorTempDimmer,
    profile_type=DeviceProfile.RF_DIMMER_COLOR_TEMP,
    channels=(1, 3, 5),
)

# RF Dimmer with color and effect
DeviceProfileRegistry.register(
    category=DataPointCategory.LIGHT,
    models="HM-LC-RGBW-WM",
    data_point_class=CustomDpColorDimmerEffect,
    profile_type=DeviceProfile.RF_DIMMER_COLOR,
)

# Data-driven IP Dimmer registrations: (models, channels)
_IP_DIMMER_REGISTRATIONS: Final[tuple[tuple[str | tuple[str, ...], tuple[int, ...]], ...]] = (
    ("ELV-SH-WUA", (2,)),
    # HmIP-BDT-I must precede HmIP-BDT: the first prefix match in registration order wins.
    ("HmIP-BDT-I", (5,)),
    ("HmIP-BDT", (4,)),
    ("HmIP-DRDI3", (5, 9, 13)),
    ("HmIP-FDT", (2,)),
    ("HmIP-PDT", (3,)),
    ("HmIP-UDI-PB2", (5,)),
    ("HmIP-WGT", (2,)),
    ("HmIP-WUA", (2,)),
    ("HmIPW-DRD3", (2, 6, 10)),
    ("HmIPW-WGT", (2,)),
)

for _models, _channels in _IP_DIMMER_REGISTRATIONS:
    DeviceProfileRegistry.register(
        category=DataPointCategory.LIGHT,
        models=_models,
        data_point_class=CustomDpDimmer,
        profile_type=DeviceProfile.IP_DIMMER,
        channels=_channels,
    )

# IP Fixed Color Light
DeviceProfileRegistry.register(
    category=DataPointCategory.LIGHT,
    models="HmIP-BSL",
    data_point_class=CustomDpIpFixedColorLight,
    profile_type=DeviceProfile.IP_FIXED_COLOR_LIGHT,
    channels=(8, 12),
)

# IP Simple Fixed Color Light (Wired)
DeviceProfileRegistry.register(
    category=DataPointCategory.LIGHT,
    models="HmIPW-WRC6",
    data_point_class=CustomDpIpFixedColorLight,
    profile_type=DeviceProfile.IP_SIMPLE_FIXED_COLOR_LIGHT_WIRED,
    channels=(7, 8, 9, 10, 11, 12, 13),
)

# IP Simple Fixed Color Light 230V
DeviceProfileRegistry.register(
    category=DataPointCategory.LIGHT,
    models="HmIP-WRC6-230",
    data_point_class=CustomDpIpFixedColorLight,
    profile_type=DeviceProfile.IP_SIMPLE_FIXED_COLOR_LIGHT_WIRED,
    channels=(12, 13, 14, 15, 16, 17, 18),
)

# IP RGBW Light (with DEVICE_OPERATION_MODE)
DeviceProfileRegistry.register(
    category=DataPointCategory.LIGHT,
    models="HmIP-RGBW",
    data_point_class=CustomDpIpRGBWLight,
    profile_type=DeviceProfile.IP_RGBW_LIGHT,
)

# IP RGBW Light without DEVICE_OPERATION_MODE (color + color temperature at once)
DeviceProfileRegistry.register(
    category=DataPointCategory.LIGHT,
    models="HmIP-LSC",
    data_point_class=CustomDpIpRGBWColorTempLight,
    profile_type=DeviceProfile.IP_RGBW_LIGHT,
)

# IP DRG DALI Light
DeviceProfileRegistry.register(
    category=DataPointCategory.LIGHT,
    models="HmIP-DRG-DALI",
    data_point_class=CustomDpIpDrgDaliLight,
    profile_type=DeviceProfile.IP_DRG_DALI,
    channels=tuple(range(1, 49)),
)

# HmIP-UDI-SMI55 (Universal Dimming Interface with motion sensor)
DeviceProfileRegistry.register(
    category=DataPointCategory.LIGHT,
    models="HmIP-UDI-SMI55",
    data_point_class=CustomDpDimmer,
    profile_type=DeviceProfile.IP_DIMMER,
    channels=(7,),
    extended=ExtendedDeviceConfig(
        additional_data_points={
            4: (
                Parameter.CURRENT_ILLUMINATION,
                Parameter.ILLUMINATION,
                Parameter.MOTION,
                Parameter.MOTION_DETECTION_ACTIVE,
                Parameter.RESET_MOTION,
            ),
        }
    ),
    schedule_channel_no=10,
)

# HmIP-SCTH230 (Dimmer with additional sensors)
DeviceProfileRegistry.register(
    category=DataPointCategory.LIGHT,
    models="HmIP-SCTH230",
    data_point_class=CustomDpDimmer,
    profile_type=DeviceProfile.IP_DIMMER,
    channels=(12,),
    extended=ExtendedDeviceConfig(
        additional_data_points={
            1: (Parameter.CONCENTRATION,),
            4: (Parameter.HUMIDITY, Parameter.ACTUAL_TEMPERATURE),
        }
    ),
)

# HBW-LC4-IN4-DR (Dimmer with additional inputs)
DeviceProfileRegistry.register(
    category=DataPointCategory.LIGHT,
    models="HBW-LC4-IN4-DR",
    data_point_class=CustomDpDimmer,
    profile_type=DeviceProfile.RF_DIMMER,
    channels=(5, 6, 7, 8),
    extended=ExtendedDeviceConfig(
        additional_data_points={
            1: (Parameter.PRESS_LONG, Parameter.PRESS_SHORT, Parameter.SENSOR),
            2: (Parameter.PRESS_LONG, Parameter.PRESS_SHORT, Parameter.SENSOR),
            3: (Parameter.PRESS_LONG, Parameter.PRESS_SHORT, Parameter.SENSOR),
            4: (Parameter.PRESS_LONG, Parameter.PRESS_SHORT, Parameter.SENSOR),
        }
    ),
)

# HBW-LC-RGBWW-IN6-DR (Complex device with multiple configs)
DeviceProfileRegistry.register_multiple(
    category=DataPointCategory.LIGHT,
    models="HBW-LC-RGBWW-IN6-DR",
    configs=(
        DeviceConfig(
            data_point_class=CustomDpDimmer,
            profile_type=DeviceProfile.RF_DIMMER,
            channels=(7, 8, 9, 10, 11, 12),
            extended=ExtendedDeviceConfig(
                additional_data_points={
                    (1, 2, 3, 4, 5, 6): (
                        Parameter.PRESS_LONG,
                        Parameter.PRESS_SHORT,
                        Parameter.SENSOR,
                    )
                },
            ),
        ),
        DeviceConfig(
            data_point_class=CustomDpColorDimmer,
            profile_type=DeviceProfile.RF_DIMMER_COLOR_FIXED,
            channels=(13,),
            extended=ExtendedDeviceConfig(fixed_channel_fields={15: {Field.COLOR: Parameter.COLOR}}),
        ),
        DeviceConfig(
            data_point_class=CustomDpColorDimmer,
            profile_type=DeviceProfile.RF_DIMMER_COLOR_FIXED,
            channels=(14,),
            extended=ExtendedDeviceConfig(fixed_channel_fields={16: {Field.COLOR: Parameter.COLOR}}),
        ),
    ),
)

# HmIP-MP3P LED Control (channel 6)
DeviceProfileRegistry.register(
    category=DataPointCategory.LIGHT,
    models="HmIP-MP3P",
    data_point_class=CustomDpSoundPlayerLed,
    profile_type=DeviceProfile.IP_SOUND_PLAYER_LED,
    channels=(6,),
)
