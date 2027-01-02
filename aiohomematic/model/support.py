# SPDX-License-Identifier: MIT
# Copyright (c) 2021-2026
"""Support for data points used within aiohomematic."""

from abc import abstractmethod
from collections.abc import Mapping
from enum import StrEnum
from functools import lru_cache
import logging
import math
from typing import Any, Final

from slugify import slugify

from aiohomematic.const import (
    ADDRESS_SEPARATOR,
    HUB_ADDRESS,
    HUB_SET_PATH_ROOT,
    HUB_STATE_PATH_ROOT,
    INSTALL_MODE_ADDRESS,
    PROGRAM_ADDRESS,
    PROGRAM_SET_PATH_ROOT,
    PROGRAM_STATE_PATH_ROOT,
    SET_PATH_ROOT,
    STATE_PATH_ROOT,
    SYSVAR_ADDRESS,
    SYSVAR_SET_PATH_ROOT,
    SYSVAR_STATE_PATH_ROOT,
    SYSVAR_TYPE,
    VIRTDEV_SET_PATH_ROOT,
    VIRTDEV_STATE_PATH_ROOT,
    VIRTUAL_REMOTE_ADDRESSES,
    DataPointUsage,
    Interface,
    ParameterData,
    ParameterType,
)
from aiohomematic.interfaces import ChannelProtocol, ConfigProviderProtocol
from aiohomematic.property_decorators import DelegatedProperty
from aiohomematic.support import to_bool

__all__ = [
    "ChannelNameData",
    "DataPointNameData",
    "HubPathData",
    "check_channel_is_the_only_primary_channel",
    "convert_value",
    "generate_channel_unique_id",
    "generate_unique_id",
    "get_channel_name_data",
    "get_custom_data_point_name",
    "get_data_point_name_data",
    "get_device_name",
    "get_event_name",
    "get_index_of_value_from_value_list",
    "get_value_from_value_list",
    "is_binary_sensor",
]


_LOGGER: Final = logging.getLogger(__name__)

# Address prefix of CCU-internal addresses (e.g. INT0001234). They repeat verbatim on
# every CCU, so their unique_id is namespaced by the central, at channel level too.
_INTERNAL_ADDRESS_PREFIX: Final = "INT000"

# Address prefix of CUxD devices (e.g. CUX2801001). CUxD hands out the same synthetic
# addresses on every CCU it runs on, so - like the internal and virtual-remote families -
# their unique_id is namespaced by the central, at channel level too. Without it, two CCUs
# bridged into one Home Assistant declare identical unique_ids and Home Assistant drops
# one CCU's entities, permanently once the payload is retained.
_CUXD_ADDRESS_PREFIX: Final = "CUX"

# dict with binary_sensor relevant value lists and the corresponding TRUE value
_BINARY_SENSOR_TRUE_VALUE_DICT_FOR_VALUE_LIST: Final[Mapping[tuple[str, ...], str]] = {
    ("CLOSED", "OPEN"): "OPEN",
    ("DRY", "RAIN"): "RAIN",
    ("STABLE", "NOT_STABLE"): "NOT_STABLE",
}

# The counterparts of the strings accepted by to_bool
_FALSE_STRINGS: Final[frozenset[str]] = frozenset({"n", "no", "f", "false", "off", "0"})


class ChannelNameData:
    """Dataclass for channel name parts."""

    __slots__ = (
        "channel_name",
        "device_name",
        "full_name",
        "sub_device_name",
    )

    def __init__(self, *, device_name: str, channel_name: str) -> None:
        """Initialize the DataPointNameData class."""
        self.device_name: Final = device_name
        self.channel_name: Final = self._get_channel_name(device_name=device_name, channel_name=channel_name)
        self.full_name = f"{device_name} {self.channel_name}".strip() if self.channel_name else device_name
        self.sub_device_name = channel_name or device_name

    @staticmethod
    def _get_channel_name(*, device_name: str, channel_name: str) -> str:
        """Return the channel_name of the data_point only name."""
        if device_name and channel_name and channel_name.startswith(device_name):
            c_name = channel_name.replace(device_name, "").strip()
            if c_name.startswith(ADDRESS_SEPARATOR):
                c_name = c_name[1:]
            return c_name
        return channel_name.strip()

    @staticmethod
    def empty() -> ChannelNameData:
        """Return an empty DataPointNameData."""
        return ChannelNameData(device_name="", channel_name="")


class DataPointNameData(ChannelNameData):
    """Dataclass for data_point name parts."""

    __slots__ = (
        "name",
        "parameter_name",
        "translated_full_name",
        "translated_name",
    )

    def __init__(
        self,
        *,
        device_name: str,
        channel_name: str,
        parameter_name: str | None = None,
        parameter_translation: str | None = None,
    ) -> None:
        """Initialize the DataPointNameData class."""
        super().__init__(device_name=device_name, channel_name=channel_name)

        self.name: Final = self._get_data_point_name(
            device_name=device_name, channel_name=channel_name, parameter_name=parameter_name
        )
        self.full_name = f"{device_name} {self.name}".strip() if self.name else device_name
        self.parameter_name = parameter_name

        # Translated variants: use parameter_translation instead of parameter_name.
        # Only the parameter part is translated, channel_name stays as-is.
        # Empty string suppresses the parameter name entirely.
        if parameter_translation is not None:
            translated_dp_name = self._get_data_point_name(
                device_name=device_name,
                channel_name=channel_name,
                parameter_name=parameter_translation or None,
            )
            self.translated_name: str = translated_dp_name
            self.translated_full_name: str = (
                f"{device_name} {translated_dp_name}".strip() if translated_dp_name else device_name
            )
        else:
            self.translated_name = self.name
            self.translated_full_name = self.full_name

    @staticmethod
    def _get_channel_parameter_name(*, channel_name: str, parameter_name: str | None) -> str:
        """Return the channel parameter name of the data_point."""
        if channel_name and parameter_name:
            return f"{channel_name} {parameter_name}".strip()
        return channel_name.strip()

    @staticmethod
    def empty() -> DataPointNameData:
        """Return an empty DataPointNameData."""
        return DataPointNameData(device_name="", channel_name="")

    def _get_data_point_name(self, *, device_name: str, channel_name: str, parameter_name: str | None) -> str:
        """Return the name of the data_point only name."""
        channel_parameter_name = self._get_channel_parameter_name(
            channel_name=channel_name, parameter_name=parameter_name
        )
        if device_name and channel_parameter_name and channel_parameter_name.startswith(device_name):
            return channel_parameter_name[len(device_name) :].lstrip()
        return channel_parameter_name


class HubNameData:
    """Class for hub data_point name parts."""

    __slots__ = (
        "full_name",
        "name",
    )

    def __init__(self, *, name: str, central_name: str | None = None, channel_name: str | None = None) -> None:
        """Initialize the DataPointNameData class."""
        self.name: Final = name
        self.full_name = (
            f"{channel_name} {self.name}".strip() if channel_name else f"{central_name} {self.name}".strip()
        )

    @staticmethod
    def empty() -> HubNameData:
        """Return an empty HubNameData."""
        return HubNameData(name="")


def generate_translation_key(*, name: str) -> str:
    """Generate a translation key from a name."""
    return slugify(name).replace(".", "_").replace("-", "_")


def check_length_and_log(*, name: str | None, value: Any) -> Any:
    """Check the length of a data point and log if too long."""
    if isinstance(value, str) and len(value) > 255:
        _LOGGER.debug(
            "Value of data point %s exceedes maximum allowed length of 255 chars. Value will be limited to 255 chars",
            name,
        )
        return value[0:255:1]
    return value


def get_device_name(*, device_details_provider: Any, device_address: str, model: str) -> str:
    """Return the cached name for a device, or an auto-generated."""
    if name := device_details_provider.get_name(address=device_address):
        return name  # type: ignore[no-any-return]

    _LOGGER.debug(
        "GET_DEVICE_NAME: Using auto-generated name for %s %s",
        model,
        device_address,
    )
    return _get_generic_name(address=device_address, model=model)  # Already using keyword args


def _get_generic_name(*, address: str, model: str) -> str:
    """Return auto-generated device/channel name."""
    return f"{model}_{address}"


def get_channel_name_data(*, channel: ChannelProtocol) -> ChannelNameData:
    """Get name for data_point."""
    if channel_base_name := _get_base_name_from_channel_or_device(channel=channel):
        return ChannelNameData(
            device_name=channel.device.name,
            channel_name=channel_base_name,
        )

    _LOGGER.debug(
        "GET_CHANNEL_NAME_DATA: Using unique_id for %s %s",
        channel.device.model,
        channel.address,
    )
    return ChannelNameData.empty()


class PathData:
    """The data point path data."""

    @property
    @abstractmethod
    def set_path(self) -> str:
        """Return the base set path of the data_point."""

    @property
    @abstractmethod
    def state_path(self) -> str:
        """Return the base state path of the data_point."""


class DataPointPathData(PathData):
    """The data point path data."""

    __slots__ = (
        "_set_path",
        "_state_path",
    )

    def __init__(
        self,
        *,
        interface: Interface | None,
        address: str,
        channel_no: int | None,
        kind: str,
        name: str | None = None,
    ):
        """Initialize the path data."""
        path_item: Final = f"{address.upper()}/{channel_no}/{kind.upper()}"
        self._set_path: Final = (
            f"{VIRTDEV_SET_PATH_ROOT if interface == Interface.CCU_JACK else SET_PATH_ROOT}/{path_item}"
        )
        self._state_path: Final = (
            f"{VIRTDEV_STATE_PATH_ROOT if interface == Interface.CCU_JACK else STATE_PATH_ROOT}/{path_item}"
        )

    set_path: Final = DelegatedProperty[str](path="_set_path")
    state_path: Final = DelegatedProperty[str](path="_state_path")


class ProgramPathData(PathData):
    """The program path data."""

    __slots__ = (
        "_set_path",
        "_state_path",
    )

    def __init__(self, *, pid: str):
        """Initialize the path data."""
        self._set_path: Final = f"{PROGRAM_SET_PATH_ROOT}/{pid}"
        self._state_path: Final = f"{PROGRAM_STATE_PATH_ROOT}/{pid}"

    set_path: Final = DelegatedProperty[str](path="_set_path")
    state_path: Final = DelegatedProperty[str](path="_state_path")


class SysvarPathData(PathData):
    """The sysvar path data."""

    __slots__ = (
        "_set_path",
        "_state_path",
    )

    def __init__(self, *, vid: str):
        """Initialize the path data."""
        self._set_path: Final = f"{SYSVAR_SET_PATH_ROOT}/{vid}"
        self._state_path: Final = f"{SYSVAR_STATE_PATH_ROOT}/{vid}"

    set_path: Final = DelegatedProperty[str](path="_set_path")
    state_path: Final = DelegatedProperty[str](path="_state_path")


class HubPathData(PathData):
    """The hub path data."""

    __slots__ = (
        "_set_path",
        "_state_path",
    )

    def __init__(self, *, name: str):
        """Initialize the path data."""
        self._set_path: Final = f"{HUB_SET_PATH_ROOT}/{name}"
        self._state_path: Final = f"{HUB_STATE_PATH_ROOT}/{name}"

    set_path: Final = DelegatedProperty[str](path="_set_path")
    state_path: Final = DelegatedProperty[str](path="_state_path")


def get_data_point_name_data(
    *,
    channel: ChannelProtocol,
    parameter: str,
    parameter_translation: str | None = None,
) -> DataPointNameData:
    """Get name for data_point."""
    if channel_name := _get_base_name_from_channel_or_device(channel=channel):
        p_name = parameter.title().replace("_", " ")
        name_has_channel_no = _check_channel_name_with_channel_no(name=channel_name)
        c_postfix = ""
        if (
            channel.no not in (0, None)
            and channel.device.paramset_description_provider.is_in_multiple_channels(
                channel_address=channel.address, parameter=parameter
            )
            and (
                name_has_channel_no
                or _is_channel_name_ambiguous(channel=channel, parameter=parameter, channel_name=channel_name)
            )
        ):
            c_postfix = f" ch{channel.no}"

        c_name = channel_name.split(ADDRESS_SEPARATOR)[0] if name_has_channel_no else channel_name
        return DataPointNameData(
            device_name=channel.device.name,
            channel_name=c_name,
            parameter_name=f"{p_name}{c_postfix}",
            parameter_translation=f"{parameter_translation}{c_postfix}".strip()
            if parameter_translation is not None
            else None,
        )

    _LOGGER.debug(
        "GET_DATA_POINT_NAME: Using unique_id for %s %s %s",
        channel.device.model,
        channel.address,
        parameter,
    )
    return DataPointNameData.empty()


def get_hub_data_point_name_data(
    *,
    channel: ChannelProtocol | None,
    legacy_name: str,
    central_name: str,
) -> HubNameData:
    """Get name for hub data_point."""
    if not channel:
        return HubNameData(
            central_name=central_name,
            name=legacy_name,
        )
    if channel_name := _get_base_name_from_channel_or_device(channel=channel):
        p_name = (
            legacy_name.replace("_", " ")
            .replace(channel.address, "")
            .replace(str(channel.ise_id), "")
            .replace(str(channel.device.ise_id), "")
            .strip()
        )

        if _check_channel_name_with_channel_no(name=channel_name):
            channel_name = channel_name.split(":")[0]

        return HubNameData(channel_name=channel_name, name=p_name)

    _LOGGER.debug(
        "GET_DATA_POINT_NAME: Using unique_id for %s %s %s",
        channel.device.model,
        channel.address,
        legacy_name,
    )
    return HubNameData.empty()


def get_event_name(
    *,
    channel: ChannelProtocol,
    parameter: str,
    parameter_translation: str | None = None,
) -> DataPointNameData:
    """Get name for event."""
    if channel_name := _get_base_name_from_channel_or_device(channel=channel):
        p_name = parameter.title().replace("_", " ")
        if _check_channel_name_with_channel_no(name=channel_name):
            c_name = "" if channel.no in (0, None) else f" ch{channel.no}"
            event_name = DataPointNameData(
                device_name=channel.device.name,
                channel_name=c_name,
                parameter_name=p_name,
                parameter_translation=parameter_translation,
            )
        else:
            event_name = DataPointNameData(
                device_name=channel.device.name,
                channel_name=channel_name,
                parameter_name=p_name,
                parameter_translation=parameter_translation,
            )
        return event_name

    _LOGGER.debug(
        "GET_EVENT_NAME: Using unique_id for %s %s %s",
        channel.device.model,
        channel.address,
        parameter,
    )
    return DataPointNameData.empty()


def get_custom_data_point_name(
    *,
    channel: ChannelProtocol,
    is_only_primary_channel: bool,
    ignore_multiple_channels_for_name: bool,
    usage: DataPointUsage,
    postfix: str = "",
    postfix_translation: str | None = None,
) -> DataPointNameData:
    """Get name for custom data_point."""
    if channel_name := _get_base_name_from_channel_or_device(channel=channel):
        if (is_only_primary_channel or ignore_multiple_channels_for_name) and _check_channel_name_with_channel_no(
            name=channel_name
        ):
            return DataPointNameData(
                device_name=channel.device.name,
                channel_name=channel_name.split(ADDRESS_SEPARATOR)[0],
                parameter_name=postfix,
                parameter_translation=postfix_translation,
            )
        if _check_channel_name_with_channel_no(name=channel_name):
            c_name = channel_name.split(ADDRESS_SEPARATOR)[0]
            p_name = channel_name.split(ADDRESS_SEPARATOR)[1]
            marker = "ch" if usage == DataPointUsage.CDP_PRIMARY else "vch"
            p_name = f"{marker}{p_name}"
            return DataPointNameData(device_name=channel.device.name, channel_name=c_name, parameter_name=p_name)
        return DataPointNameData(device_name=channel.device.name, channel_name=channel_name)

    _LOGGER.debug(
        "GET_CUSTOM_DATA_POINT_NAME: Using unique_id for %s %s %s",
        channel.device.model,
        channel.address,
        channel.no,
    )
    return DataPointNameData.empty()


def generate_unique_id(
    *,
    config_provider: ConfigProviderProtocol,
    address: str,
    parameter: str | None = None,
    prefix: str | None = None,
) -> str:
    """
    Build unique identifier from address and parameter.

    The central id is prepended for every address family that repeats verbatim across
    CCUs: the hub pseudo-addresses, internal addresses, virtual remotes and CUxD.
    Prefix is used for events and buttons.
    """
    unique_id = address.replace(ADDRESS_SEPARATOR, "_").replace("-", "_")
    if parameter:
        unique_id = f"{unique_id}_{parameter}"

    if prefix:
        unique_id = f"{prefix}_{unique_id}"
    if (
        address in (HUB_ADDRESS, INSTALL_MODE_ADDRESS, PROGRAM_ADDRESS, SYSVAR_ADDRESS)
        or address.startswith((_INTERNAL_ADDRESS_PREFIX, _CUXD_ADDRESS_PREFIX))
        or address.split(ADDRESS_SEPARATOR, maxsplit=1)[0] in VIRTUAL_REMOTE_ADDRESSES
    ):
        return f"{config_provider.config.central_id}_{unique_id}".lower()
    return f"{unique_id}".lower()


def generate_channel_unique_id(
    *,
    config_provider: ConfigProviderProtocol,
    address: str,
) -> str:
    """
    Build unique identifier for a channel from address.

    The central id is prepended for internal addresses, virtual remotes and CUxD, whose
    channels repeat verbatim across CCUs. The unique id of an event group is built on this one.
    """
    unique_id = address.replace(ADDRESS_SEPARATOR, "_").replace("-", "_")
    if (
        address.startswith((_INTERNAL_ADDRESS_PREFIX, _CUXD_ADDRESS_PREFIX))
        or address.split(ADDRESS_SEPARATOR, maxsplit=1)[0] in VIRTUAL_REMOTE_ADDRESSES
    ):
        return f"{config_provider.config.central_id}_{unique_id}".lower()
    return unique_id.lower()


def _get_base_name_from_channel_or_device(*, channel: ChannelProtocol) -> str | None:
    """Get the name from channel if it's not default, otherwise from device."""
    # Access device details provider through channel's device
    name = channel.device.device_details_provider.get_name(address=channel.address)
    if name is None or _is_default_channel_name(name=name, model=channel.device.model, address=channel.address):
        return channel.device.name if channel.no is None else f"{channel.device.name}:{channel.no}"
    return name


def _is_default_channel_name(*, name: str, model: str, address: str) -> bool:
    """
    Check if name is the one the CCU generated: "<model> <channel address>".

    The CCU keeps the name it generated when the device was paired, and the model it reports can carry a suffix that name
    does not have ("HmIP-eTRV-2" in the name, "HmIP-eTRV-2 I9F" as the model). So the model without trailing words counts
    as well.
    """
    words = model.split(" ")
    return any(name == f"{' '.join(words[:count])} {address}" for count in range(1, len(words) + 1))


def _is_channel_name_ambiguous(*, channel: ChannelProtocol, parameter: str, channel_name: str) -> bool:
    """Check if another channel providing the same parameter resolves to the same channel name."""
    channel_nos = channel.device.paramset_description_provider.get_channel_nos_for_parameter(
        channel_address=channel.address, parameter=parameter
    )
    return any(
        other.no in channel_nos and _get_base_name_from_channel_or_device(channel=other) == channel_name
        for other in channel.device.channels.values()
        if other.address != channel.address
    )


def _check_channel_name_with_channel_no(*, name: str) -> bool:
    """Check if name contains channel and this is an int."""
    if name.count(ADDRESS_SEPARATOR) == 1:
        channel_part = name.split(ADDRESS_SEPARATOR)[1]
        try:
            int(channel_part)
        except ValueError:
            return False
        return True
    return False


def convert_value(*, value: Any, target_type: ParameterType, value_list: tuple[str, ...] | None) -> Any:
    """
    Convert a value to target_type with safe memoization.

    Return None for a BOOL that is neither true nor false, for an index outside of the
    value list of a BOOL, and for a number that is not finite.

    To avoid redundant conversions across layers, we use an internal
    LRU-cached helper for hashable inputs. For unhashable inputs, we
    fall back to a direct conversion path.
    """
    # Normalize value_list to tuple to ensure hashability where possible
    norm_value_list: tuple[str, ...] | None = tuple(value_list) if isinstance(value_list, list) else value_list
    try:
        # This will be cached if all arguments are hashable
        return _convert_value_cached(value=value, target_type=target_type, value_list=norm_value_list)
    except TypeError:
        # Fallback non-cached path if any argument is unhashable
        return _convert_value_noncached(value=value, target_type=target_type, value_list=norm_value_list)


# typed: 1, 1.0 and True are equal, but a text or an unconverted value keeps the difference
@lru_cache(maxsize=2048, typed=True)
def _convert_value_cached(*, value: Any, target_type: ParameterType, value_list: tuple[str, ...] | None) -> Any:
    return _convert_value_noncached(value=value, target_type=target_type, value_list=value_list)


def _convert_value_noncached(*, value: Any, target_type: ParameterType, value_list: tuple[str, ...] | None) -> Any:
    if value is None:
        return None
    if target_type == ParameterType.BOOL:
        if value_list:
            # relevant for ENUMs retyped to a BOOL
            return _get_binary_sensor_value(value=value, value_list=value_list)
        return _get_bool_value(value=value)
    if target_type in (ParameterType.FLOAT, ParameterType.INTEGER):
        if not math.isfinite(number := float(value)):
            return None
        return number if target_type == ParameterType.FLOAT else int(number)
    if target_type == ParameterType.STRING:
        return str(value)
    return value


def is_binary_sensor(*, parameter_data: ParameterData) -> bool:
    """Check, if the sensor is a binary_sensor."""
    if parameter_data["TYPE"] == ParameterType.BOOL:
        return True
    if value_list := parameter_data.get("VALUE_LIST"):
        return tuple(value_list) in _BINARY_SENSOR_TRUE_VALUE_DICT_FOR_VALUE_LIST
    return False


def _get_binary_sensor_value(*, value: int, value_list: tuple[str, ...]) -> bool | None:
    """Return the value of a binary_sensor, or None for an index outside of the value list."""
    if not 0 <= value < len(value_list):
        return None
    if true_value := _BINARY_SENSOR_TRUE_VALUE_DICT_FOR_VALUE_LIST.get(value_list):
        return value_list[value] == true_value
    return False


def _get_bool_value(*, value: Any) -> bool | None:
    """Return the bool of a reported or commanded value, or None if it is neither true nor false."""
    if isinstance(value, str):
        if to_bool(value=value):
            return True
        if value.strip().lower() in _FALSE_STRINGS:
            return False
        try:
            value = float(value)
        except ValueError:
            return None
    if value == 1:
        return True
    if value == 0:
        return False
    return None


def check_channel_is_the_only_primary_channel(
    *,
    current_channel_no: int | None,
    primary_channel: int | None,
    device_has_multiple_channels: bool,
) -> bool:
    """Check if this channel is the only primary channel."""
    return bool(primary_channel == current_channel_no and device_has_multiple_channels is False)


def get_value_from_value_list(*, value: SYSVAR_TYPE, value_list: tuple[str, ...] | list[str] | None) -> str | None:
    """Check if value is in value list."""
    if value is not None and isinstance(value, int) and value_list is not None and value < len(value_list):
        return value_list[int(value)]
    return None


def get_index_of_value_from_value_list(
    *, value: SYSVAR_TYPE, value_list: tuple[str, ...] | list[str] | None
) -> int | None:
    """Check if value is in value list."""
    if value is not None and isinstance(value, str | StrEnum) and value_list is not None and value in value_list:
        return value_list.index(value)

    return None
