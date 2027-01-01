# SPDX-License-Identifier: MIT
# Copyright (c) 2021-2026
"""
Central data cache for device/channel parameter values.

This module provides CentralDataCache which stores recently fetched device/channel
parameter values from interfaces for quick lookup and periodic refresh.

Cache expiration is **lazy** (checked on read via ``get_data()`` → ``_is_empty()``).
This avoids background task overhead for a small number of interface-keyed entries.
Stale data causes a cache miss → refresh cycle (self-healing).
"""

import asyncio
from collections.abc import Mapping
from datetime import datetime
import logging
from typing import Any, Final

from aiohomematic.const import INIT_DATETIME, MAX_CACHE_AGE, NO_CACHE_ENTRY, CallSource, Interface, ParamsetKey
from aiohomematic.interfaces import (
    CacheWithStatisticsProtocol,
    CentralInfoProtocol,
    ClientProviderProtocol,
    DataCacheProviderProtocol,
    DataCacheWriterProtocol,
    DataPointProviderProtocol,
    DeviceProviderProtocol,
)
from aiohomematic.property_decorators import DelegatedProperty
from aiohomematic.store.types import CacheName, CacheStatistics
from aiohomematic.support import changed_within_seconds

_LOGGER: Final = logging.getLogger(__name__)


class CentralDataCache(DataCacheProviderProtocol, DataCacheWriterProtocol, CacheWithStatisticsProtocol):
    """
    Central cache for device/channel initial data.

    Expiration
    ----------
    Cache expiration is **lazy**: staleness is checked on every read via
    ``get_data()`` → ``_is_empty()``. When an interface's data exceeds
    ``MAX_CACHE_AGE``, the interface bucket is cleared and the caller
    receives ``NO_CACHE_ENTRY``, triggering a fresh ``getValue`` call.
    This design avoids a dedicated background sweep for a small number
    of interface-keyed entries and is self-healing (stale → miss → refresh).

    Initialization lifecycle
    ------------------------
    ``_is_initializing`` is ``True`` at construction and set to ``False``
    by ``set_initialization_complete()`` after device creation finishes.
    While ``True``, cache expiration is suppressed to prevent premature
    ``getValue`` calls when device creation takes longer than
    ``MAX_CACHE_AGE``.  If startup fails and the central stops, the flag
    remains ``True`` — this is benign because ``stop()`` clears the cache
    entirely via ``clear()``.

    Concurrency
    -----------
    This class assumes single asyncio event-loop execution. All dictionary
    operations are atomic under cooperative multitasking (no preemption
    between synchronous instructions). Composite operations (check-then-update)
    are safe because no ``await`` occurs between the check and the mutation.

    If Python free-threading (PEP 703) is adopted, these operations will
    need ``asyncio.Lock`` protection for composite sequences.
    """

    __slots__ = (
        "_central_info",
        "_client_provider",
        "_data_point_provider",
        "_device_provider",
        "_is_initializing",
        "_refresh_attempted_at",
        "_refresh_locks",
        "_refreshed_at",
        "_stats",
        "_value_cache",
    )

    def __init__(
        self,
        *,
        device_provider: DeviceProviderProtocol,
        client_provider: ClientProviderProtocol,
        data_point_provider: DataPointProviderProtocol,
        central_info: CentralInfoProtocol,
    ) -> None:
        """Initialize the central data cache."""
        self._device_provider: Final = device_provider
        self._client_provider: Final = client_provider
        self._data_point_provider: Final = data_point_provider
        self._central_info: Final = central_info
        self._stats: Final = CacheStatistics()
        # { key, value}
        self._value_cache: Final[dict[Interface, dict[str, Any]]] = {}
        self._refreshed_at: Final[dict[Interface, datetime]] = {}
        self._refresh_locks: Final[dict[Interface, asyncio.Lock]] = {}
        self._refresh_attempted_at: Final[dict[Interface, datetime]] = {}
        # During initialization, cache expiration is disabled to prevent
        # getValue calls when device creation takes longer than MAX_CACHE_AGE
        self._is_initializing: bool = True

    statistics: Final = DelegatedProperty[CacheStatistics](path="_stats")

    @property
    def name(self) -> CacheName:
        """Return the cache name."""
        return CacheName.DATA

    @property
    def size(self) -> int:
        """Return total number of entries in cache."""
        return sum(len(cache) for cache in self._value_cache.values())

    def add_data(self, *, interface: Interface, all_device_data: Mapping[str, Any]) -> None:
        """Add data to cache."""
        self._value_cache[interface] = dict(all_device_data)
        self._refreshed_at[interface] = datetime.now()

    def add_event_value(self, *, interface: Interface, channel_address: str, parameter: str, value: Any) -> None:
        """Replace a value of the snapshot by a newer one."""
        if values := self._value_cache.get(interface):
            values[f"{interface}.{channel_address}.{parameter}"] = value

    def cleanup(self) -> None:
        """Force expiration check on all interfaces."""
        for interface in list(self._value_cache):
            self._is_empty(interface=interface)

    def clear(self, *, interface: Interface | None = None) -> None:
        """Clear the cache."""
        if interface:
            self._value_cache[interface] = {}
            self._refreshed_at[interface] = INIT_DATETIME
            # An explicit invalidation warrants a new attempt, even if the last one
            # came back empty.
            self._refresh_attempted_at.pop(interface, None)
        else:
            for _interface in self._device_provider.interfaces:
                self.clear(interface=_interface)

    def get_data(
        self,
        *,
        interface: Interface,
        channel_address: str,
        parameter: str,
    ) -> Any:
        """Get data from cache."""
        if not self._is_empty(interface=interface) and (iface_cache := self._value_cache.get(interface)) is not None:
            result = iface_cache.get(f"{interface}.{channel_address}.{parameter}", NO_CACHE_ENTRY)
            if result != NO_CACHE_ENTRY:
                self._stats.record_hit()
            else:
                self._stats.record_miss()
            return result
        self._stats.record_miss()
        return NO_CACHE_ENTRY

    async def load(self, *, direct_call: bool = False, interface: Interface | None = None) -> None:
        """Fetch data from the backend."""
        _LOGGER.debug("load: Loading device data for %s", self._central_info.name)
        for client in self._client_provider.clients:
            if interface and interface != client.interface:
                continue
            if direct_call is False and changed_within_seconds(
                last_change=self._get_refreshed_at(interface=client.interface),
                max_age=int(MAX_CACHE_AGE / 3),
            ):
                # Skip only this interface: a fresh snapshot for one client must not
                # keep the remaining clients from being loaded.
                continue
            await client.fetch_all_device_data()

    async def refresh_data_point_data(
        self,
        *,
        paramset_key: ParamsetKey | None = None,
        interface: Interface | None = None,
        direct_call: bool = False,
        call_source: CallSource = CallSource.MANUAL_OR_SCHEDULED,
    ) -> None:
        """
        Refresh data_point data.

        Args:
            paramset_key: Optional paramset key to filter data points.
            interface: Optional interface to filter data points.
            direct_call: If True, bypass cache age checks.
            call_source: The call source for loading values.
                Use MANUAL_OR_SCHEDULED for periodic polling (default).
                Use HM_INIT only during initial device creation.

        """
        for dp in self._data_point_provider.get_readable_generic_data_points(
            paramset_key=paramset_key, interface=interface
        ):
            await dp.load_data_point_value(call_source=call_source, direct_call=direct_call)

    async def refresh_if_expired(self, *, interface: Interface) -> bool:
        """
        Reload the bulk snapshot for an interface if it has expired.

        The snapshot is taken once during ``start_clients()`` and expires after
        ``MAX_CACHE_AGE``. Consumers that read it later than that — Home Assistant adds
        its entities only after the platforms have been forwarded — would otherwise find
        an empty cache. Refetching is cheap (one ReGa script call) and does not touch the
        duty cycle.

        Returns:
            True if the interface holds usable data afterwards.

        """
        if not self._is_empty(interface=interface):
            return True
        async with self._get_refresh_lock(interface=interface):
            # A concurrent waiter may have refilled the bucket while we waited for the lock.
            if not self._is_empty(interface=interface):
                return True
            # A bulk fetch that comes back empty never advances _refreshed_at, because
            # fetch_all_device_data() only calls add_data() for a non-empty result. The
            # lock alone does not help: it coalesces concurrent callers, while the callers
            # here are serialized by the value cache semaphore. Without this marker every
            # data point would trigger its own ReGa script run.
            if changed_within_seconds(
                last_change=self._refresh_attempted_at.get(interface, INIT_DATETIME),
                max_age=int(MAX_CACHE_AGE / 3),
            ):
                return False
            self._refresh_attempted_at[interface] = datetime.now()
            await self.load(interface=interface)
            return not self._is_empty(interface=interface)

    def set_initialization_complete(self) -> None:
        """
        Mark initialization as complete, enabling cache expiration.

        Call this after device creation is finished to enable normal cache
        expiration behavior. During initialization, cache entries are kept
        regardless of age to avoid triggering getValue calls when device
        creation takes longer than MAX_CACHE_AGE.
        """
        self._is_initializing = False
        _LOGGER.debug(
            "SET_INITIALIZATION_COMPLETE: Cache expiration enabled for %s",
            self._central_info.name,
        )

    def _get_refresh_lock(self, *, interface: Interface) -> asyncio.Lock:
        """Return the per-interface lock that serializes bulk snapshot refreshes."""
        if (lock := self._refresh_locks.get(interface)) is None:
            lock = self._refresh_locks[interface] = asyncio.Lock()
        return lock

    def _get_refreshed_at(self, *, interface: Interface) -> datetime:
        """Return when cache has been refreshed."""
        return self._refreshed_at.get(interface, INIT_DATETIME)

    def _is_empty(self, *, interface: Interface) -> bool:
        """Return if cache is empty for the given interface."""
        # If there is no data stored for the requested interface, treat as empty.
        if not self._value_cache.get(interface):
            return True
        # Skip cache expiration during initialization to prevent getValue calls
        # when device creation takes longer than MAX_CACHE_AGE (15 seconds).
        if self._is_initializing:
            return False
        # Auto-expire stale cache by interface.
        if not changed_within_seconds(last_change=self._get_refreshed_at(interface=interface)):
            # Track eviction before clearing
            if (evicted_count := len(self._value_cache.get(interface, {}))) > 0:
                self._stats.record_eviction(count=evicted_count)
            self.clear(interface=interface)
            return True
        return False
