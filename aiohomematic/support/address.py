# SPDX-License-Identifier: MIT
# Copyright (c) 2021-2026
"""
Address parsing and validation utilities for Homematic device/channel addresses.

Public API of this module is defined by __all__.
"""

from collections.abc import Mapping
from functools import lru_cache
import re
import secrets
import string
from types import MappingProxyType
from typing import Final

from aiohomematic.const import (
    ADDRESS_SEPARATOR,
    CHANNEL_ADDRESS_PATTERN,
    DEVICE_ADDRESS_PATTERN,
    VIRTUAL_REMOTE_ADDRESSES,
    ParamsetKey,
)

__all__ = [
    "AddressRandomizer",
    "get_channel_address",
    "get_channel_no",
    "get_device_address",
    "get_split_channel_address",
    "is_channel_address",
    "is_device_address",
    "is_paramset_key",
    "randomize_characters",
]

# Team addresses carry this in front of the device address (e.g. *MEQ0123456:1).
_TEAM_PREFIX: Final = "*"
# Internal addresses (e.g. INT0001234) are recognised by this prefix, so it is kept.
_INTERNAL_ADDRESS_PREFIX: Final = "INT000"
_SERIAL_PATTERN: Final = re.compile(r"^[A-Z]{3}[0-9]{7}$")
_HEX_ADDRESS_PATTERN: Final = re.compile(r"^[0-9A-F]{12,}$")
_RANDOM_ADDRESS_PREFIX: Final = "VCU"
_MAX_ATTEMPTS: Final = 100


def get_channel_address(*, device_address: str, channel_no: int | None) -> str:
    """Return the channel address."""
    return device_address if channel_no is None else f"{device_address}:{channel_no}"


def get_device_address(*, address: str) -> str:
    """Return the device part of an address."""
    return get_split_channel_address(channel_address=address)[0]


def get_channel_no(*, address: str) -> int | None:
    """Return the channel part of an address."""
    return get_split_channel_address(channel_address=address)[1]


def is_channel_address(*, address: str) -> bool:
    """Check if it is a channel address."""
    return CHANNEL_ADDRESS_PATTERN.match(address) is not None


def is_device_address(*, address: str) -> bool:
    """Check if it is a device address."""
    return DEVICE_ADDRESS_PATTERN.match(address) is not None


def is_paramset_key(*, paramset_key: ParamsetKey | str) -> bool:
    """Check if it is a paramset key."""
    return isinstance(paramset_key, ParamsetKey) or (isinstance(paramset_key, str) and paramset_key in ParamsetKey)


@lru_cache(maxsize=4096)
def get_split_channel_address(*, channel_address: str) -> tuple[str, int | None]:
    """
    Return the device part of an address.

    Cached to avoid redundant parsing across layers when repeatedly handling
    the same channel addresses.
    """
    if ADDRESS_SEPARATOR in channel_address:
        device_address, channel_no = channel_address.split(ADDRESS_SEPARATOR)
        if channel_no in (None, "None"):
            return device_address, None
        return device_address, int(channel_no)
    return channel_address, None


def randomize_characters(*, text: str) -> str:
    """
    Return the text with every letter and digit replaced by a random one of the same class.

    Upper case, lower case and digits keep their class. All other ASCII characters are
    kept, letters outside of ASCII become a lower case letter.
    """
    result: list[str] = []
    for character in text:
        if character in string.digits:
            result.append(secrets.choice(string.digits))
        elif character in string.ascii_uppercase:
            result.append(secrets.choice(string.ascii_uppercase))
        elif character in string.ascii_lowercase or not character.isascii():
            result.append(secrets.choice(string.ascii_lowercase))
        else:
            result.append(character)
    return "".join(result)


class AddressRandomizer:
    """
    Map device addresses one-to-one to fresh random addresses.

    The same address always gets the same replacement, two addresses never share one,
    and a replacement never equals an address registered before. The leading ``*`` of a
    team and the channel number are kept, as are the addresses of the virtual remotes,
    which are the same on every backend.

    Without a prefix the replacement has the form of the original. With a prefix every
    replacement is the prefix followed by seven digits.
    """

    __slots__ = ("_known", "_mapping", "_prefix", "_used")

    def __init__(self, *, prefix: str | None = None) -> None:
        """Initialize the randomizer."""
        self._prefix: Final = prefix
        self._known: Final[set[str]] = set()
        self._mapping: Final[dict[str, str]] = {}
        self._used: Final[set[str]] = set()

    @staticmethod
    def _split(*, address: str) -> tuple[str, str, str]:
        """Return team prefix, device address and channel suffix (with separator)."""
        team_prefix = _TEAM_PREFIX if address.startswith(_TEAM_PREFIX) else ""
        device_address, separator, channel = address[len(team_prefix) :].partition(ADDRESS_SEPARATOR)
        return team_prefix, device_address, f"{separator}{channel}"

    @property
    def mapping(self) -> Mapping[str, str]:
        """Return the mapping of the registered device addresses to their replacements."""
        for device_address in self._known:
            self._replace_device_address(device_address=device_address)
        return MappingProxyType(self._mapping)

    def is_known(self, *, address: str) -> bool:
        """Return whether the device part of the address is registered."""
        return self._split(address=address)[1] in self._known

    def register(self, *, address: str) -> None:
        """Register an address, so that no replacement becomes equal to it."""
        if (device_address := self._split(address=address)[1]) and device_address not in VIRTUAL_REMOTE_ADDRESSES:
            self._known.add(device_address)

    def replace(self, *, address: str) -> str:
        """Return the replacement of a device, channel or team address."""
        team_prefix, device_address, channel = self._split(address=address)
        if not device_address or device_address in VIRTUAL_REMOTE_ADDRESSES:
            return address
        return f"{team_prefix}{self._replace_device_address(device_address=device_address)}{channel}"

    def _create_random_address(self, *, device_address: str) -> str:
        """Return a random address, by default in the form of the given one."""
        if self._prefix is not None:
            return f"{self._prefix}{secrets.randbelow(10_000_000):07}"
        if _HEX_ADDRESS_PATTERN.match(device_address):
            return "".join(secrets.choice("0123456789ABCDEF") for _ in device_address)
        keep = 0
        if device_address.startswith(_INTERNAL_ADDRESS_PREFIX):
            keep = len(_INTERNAL_ADDRESS_PREFIX)
        elif _SERIAL_PATTERN.match(device_address):
            keep = 3
        return device_address[:keep] + randomize_characters(text=device_address[keep:])

    def _replace_device_address(self, *, device_address: str) -> str:
        """Return the replacement of a device address."""
        if (existing := self._mapping.get(device_address)) is not None:
            return existing
        self._known.add(device_address)
        attempts = 0
        replacement = device_address
        while replacement in self._known or replacement in self._used:
            attempts += 1
            # The form of the original can run out of free values, then it is not kept.
            replacement = (
                self._create_random_address(device_address=device_address)
                if attempts <= _MAX_ATTEMPTS
                else f"{_RANDOM_ADDRESS_PREFIX}{secrets.randbelow(10_000_000):07}"
            )
        self._mapping[device_address] = replacement
        self._used.add(replacement)
        return replacement
