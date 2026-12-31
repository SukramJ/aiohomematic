# SPDX-License-Identifier: MIT
# Copyright (c) 2021-2026
"""
Paramset description registry for persisting parameter metadata.

This module provides ParamsetDescriptionRegistry which persists paramset descriptions
per interface and channel, and offers helpers to query parameters, paramset keys
and related channel addresses.

Patching System
---------------
Some devices return incorrect paramset descriptions from the CCU (e.g., wrong MIN/MAX
values). This registry applies device-specific patches during ingestion to correct
these values. Patches are defined in aiohomematic.store.patches.

Cache Strategy
--------------
When the schema version is bumped (e.g., to add new patches), the cache is cleared
and rebuilt from the CCU. This ensures all patches are applied without complex
migration logic.
"""

from collections import defaultdict
from collections.abc import Mapping
import logging
from typing import TYPE_CHECKING, Any, Final

from aiohomematic.const import ADDRESS_SEPARATOR, ParameterData, ParamsetKey
from aiohomematic.interfaces import ParamsetDescriptionProviderProtocol, ParamsetDescriptionWriterProtocol
from aiohomematic.interfaces.model import DeviceRemovalInfoProtocol
from aiohomematic.property_decorators import DelegatedProperty
from aiohomematic.schemas import normalize_paramset_description
from aiohomematic.store.patches import ParamsetPatchMatcher
from aiohomematic.store.persistent.base import BasePersistentCache
from aiohomematic.store.types import InterfaceParamsetMap
from aiohomematic.support.address import get_split_channel_address

if TYPE_CHECKING:
    from aiohomematic.interfaces import ConfigProviderProtocol
    from aiohomematic.store.storage import StorageProtocol

_LOGGER: Final = logging.getLogger(__name__)


class ParamsetDescriptionRegistry(
    BasePersistentCache, ParamsetDescriptionProviderProtocol, ParamsetDescriptionWriterProtocol
):
    """Registry for paramset descriptions."""

    # Bump version when patching logic changes.
    # When version increases, cache is cleared and rebuilt from CCU.
    # Version history:
    #   1: Initial schema
    #   2: Normalized OPERATIONS and FLAGS to integers
    #   3: Added paramset patching system for device-specific corrections
    #   4: Added HmIP-FWI CODE_ID MAX patch (#3238)
    SCHEMA_VERSION: int = 4

    __slots__ = ("_address_parameter_cache",)

    def __init__(
        self,
        *,
        storage: StorageProtocol,
        config_provider: ConfigProviderProtocol,
    ) -> None:
        """
        Initialize the paramset description cache.

        Args:
            storage: Storage instance for persistence.
            config_provider: Provider for configuration access.

        """
        # {(device_address, parameter), [channel_no]}
        self._address_parameter_cache: Final[dict[tuple[str, str], set[int | None]]] = {}
        super().__init__(
            storage=storage,
            config_provider=config_provider,
        )

    raw_paramset_descriptions: Final = DelegatedProperty[
        Mapping[str, Mapping[str, Mapping[ParamsetKey, Mapping[str, ParameterData]]]]
    ](path="_raw_paramset_descriptions")

    @property
    def _raw_paramset_descriptions(self) -> InterfaceParamsetMap:
        """Return the raw paramset descriptions (alias to _content)."""
        return self._content

    @property
    def size(self) -> int:
        """Return total number of paramset descriptions in cache."""
        return sum(
            len(channel_paramsets)
            for interface_paramsets in self._raw_paramset_descriptions.values()
            for channel_paramsets in interface_paramsets.values()
        )

    def add(
        self,
        *,
        interface_id: str,
        channel_address: str,
        paramset_key: ParamsetKey,
        paramset_description: dict[str, ParameterData],
        device_type: str,
    ) -> None:
        """
        Add paramset description to cache (normalized and patched).

        The paramset description goes through two phases:
        1. Type normalization (OPERATIONS, FLAGS to integers, etc.)
        2. Device-specific patching for incorrect values (MIN/MAX fixes, etc.)

        Args:
            interface_id: Interface identifier.
            channel_address: Channel address (e.g., "VCU0000001:1").
            paramset_key: Paramset key (MASTER, VALUES, etc.).
            paramset_description: Raw paramset description from CCU.
            device_type: Device TYPE from DeviceDescription for patch matching.

        Raises:
            ValueError: If the address cannot be parsed. The cache is unchanged then.

        """
        # Check the address before anything is stored: what is stored here is also saved.
        get_split_channel_address(channel_address=channel_address)

        # Phase 1: Type normalization
        normalized = normalize_paramset_description(paramset=paramset_description)

        # Phase 2: Apply device-specific patches
        matcher = ParamsetPatchMatcher(device_type=device_type)
        patched = matcher.apply_patches(
            channel_address=channel_address,
            paramset_key=paramset_key,
            paramset_description=normalized,
        )

        self._raw_paramset_descriptions[interface_id][channel_address][paramset_key] = patched
        self._add_address_parameter(channel_address=channel_address, paramsets=[patched])

    def get_channel_addresses_by_paramset_key(
        self, *, interface_id: str, device_address: str
    ) -> Mapping[ParamsetKey, list[str]]:
        """Get device channel addresses."""
        channel_addresses: dict[ParamsetKey, list[str]] = {}
        interface_paramset_descriptions = self._raw_paramset_descriptions[interface_id]
        for (
            channel_address,
            paramset_descriptions,
        ) in interface_paramset_descriptions.items():
            if channel_address.startswith(device_address):
                for p_key in paramset_descriptions:
                    if (paramset_key := ParamsetKey(p_key)) not in channel_addresses:
                        channel_addresses[paramset_key] = []
                    channel_addresses[paramset_key].append(channel_address)

        return channel_addresses

    def get_channel_nos_for_parameter(self, *, channel_address: str, parameter: str) -> frozenset[int | None]:
        """Get the channel numbers of the device that provide the parameter."""
        if ADDRESS_SEPARATOR not in channel_address:
            return frozenset()
        return frozenset(
            self._address_parameter_cache.get(
                (get_split_channel_address(channel_address=channel_address)[0], parameter), ()
            )
        )

    def get_channel_paramset_descriptions(
        self, *, interface_id: str, channel_address: str
    ) -> Mapping[ParamsetKey, Mapping[str, ParameterData]]:
        """Get paramset descriptions for a channel from cache."""
        return self._raw_paramset_descriptions[interface_id].get(channel_address, {})

    def get_parameter_data(
        self, *, interface_id: str, channel_address: str, paramset_key: ParamsetKey, parameter: str
    ) -> ParameterData | None:
        """Get parameter_data from cache."""
        return self._raw_paramset_descriptions[interface_id][channel_address][paramset_key].get(parameter)

    def get_paramset_descriptions(
        self, *, interface_id: str, channel_address: str, paramset_key: ParamsetKey
    ) -> Mapping[str, ParameterData]:
        """Get paramset descriptions from cache."""
        return self._raw_paramset_descriptions[interface_id][channel_address][paramset_key]

    def get_paramset_keys(self, *, interface_id: str, channel_address: str) -> tuple[ParamsetKey, ...]:
        """Get paramset_keys from paramset descriptions cache."""
        return tuple(self._raw_paramset_descriptions[interface_id][channel_address])

    def has_interface_id(self, *, interface_id: str) -> bool:
        """Return if interface is in paramset_descriptions cache."""
        return interface_id in self._raw_paramset_descriptions

    def has_parameter(
        self, *, interface_id: str, channel_address: str, paramset_key: ParamsetKey, parameter: str
    ) -> bool:
        """Check if a parameter exists in the paramset description."""
        try:
            return parameter in self._raw_paramset_descriptions[interface_id][channel_address][paramset_key]
        except KeyError:
            return False

    def is_in_multiple_channels(self, *, channel_address: str, parameter: str) -> bool:
        """Check if parameter is in multiple channels per device."""
        if ADDRESS_SEPARATOR not in channel_address:
            return False
        if channels := self._address_parameter_cache.get(
            (get_split_channel_address(channel_address=channel_address)[0], parameter)
        ):
            return len(channels) > 1
        return False

    def register_additional_parameter(self, *, channel_address: str, parameter: str) -> None:
        """Register a parameter for the multi-channel detection cache."""
        device_address, channel_no = get_split_channel_address(channel_address=channel_address)
        self._address_parameter_cache.setdefault((device_address, parameter), set()).add(channel_no)

    def remove_device(self, *, device: DeviceRemovalInfoProtocol) -> None:
        """Remove device paramset descriptions from cache."""
        if interface := self._raw_paramset_descriptions.get(device.interface_id):
            for channel_address in device.channels:
                if channel_address in interface:
                    del self._raw_paramset_descriptions[device.interface_id][channel_address]

    def _add_address_parameter(self, *, channel_address: str, paramsets: list[dict[str, Any]]) -> None:
        """Add address parameter to cache."""
        device_address, channel_no = get_split_channel_address(channel_address=channel_address)
        cache = self._address_parameter_cache
        for paramset in paramsets:
            if not paramset:
                continue
            for parameter in paramset:
                cache.setdefault((device_address, parameter), set()).add(channel_no)

    def _clear_content(self) -> None:
        """Clear the in-memory content including indexes."""
        super()._clear_content()
        self._address_parameter_cache.clear()

    def _create_empty_content(self) -> dict[str, Any]:
        """Create empty content structure."""
        return defaultdict(lambda: defaultdict(lambda: defaultdict(dict)))

    def _init_address_parameter_list(self) -> None:
        """
        Initialize a device_address/parameter list.

        Used to identify, if a parameter name exists is in multiple channels.
        """
        for channel_paramsets in self._raw_paramset_descriptions.values():
            for channel_address, paramsets in channel_paramsets.items():
                self._add_address_parameter(channel_address=channel_address, paramsets=list(paramsets.values()))

    def _prepare_loaded_content(self, *, data: dict[str, Any]) -> dict[str, Any]:
        """Return the loaded paramset descriptions normalized, without metadata keys."""
        return {
            interface_id: {
                channel_address: {
                    paramset_key_str: normalize_paramset_description(paramset=paramset_desc)
                    for paramset_key_str, paramset_desc in paramsets.items()
                }
                for channel_address, paramsets in channels.items()
            }
            for interface_id, channels in data.items()
            if not interface_id.startswith("_")
        }

    def _process_loaded_content(self, *, data: dict[str, Any]) -> None:
        """Rebuild indexes from prepared data."""
        # Convert loaded regular dicts back to nested defaultdicts.
        # After JSON deserialization, _content is updated with regular dicts,
        # which breaks the defaultdict behavior for new keys.
        # We need to rebuild the proper defaultdict structure.
        self._content.clear()
        self._content.update(self._create_empty_content())
        for interface_id, channels in data.items():
            for channel_address, paramsets in channels.items():
                try:
                    get_split_channel_address(channel_address=channel_address)
                except ValueError:
                    _LOGGER.warning(  # i18n-log: ignore
                        "CACHE_LOAD: Ignoring paramset descriptions with the invalid address %s for %s",
                        channel_address,
                        interface_id,
                    )
                    continue
                for paramset_key_str, paramset_desc in paramsets.items():
                    self._content[interface_id][channel_address][ParamsetKey(paramset_key_str)] = paramset_desc

        self._address_parameter_cache.clear()
        self._init_address_parameter_list()
