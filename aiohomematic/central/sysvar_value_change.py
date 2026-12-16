# SPDX-License-Identifier: MIT
# Copyright (c) 2021-2026
"""
Receive system variable values through ValueChange.* long polling.

Opt-in via OptionalSettings.SYSVAR_VALUE_CHANGE. The listener subscribes a ValueChange
client on the backend, polls it in a loop and writes the pushed values to the existing
system variable data points. The periodic system variable scan keeps running: it creates
and removes data points, which the push does not signal.

A backend without the ValueChange.* methods ends the listener at once; system variables
are then read by the periodic scan only, as without the setting.
"""

import asyncio
import contextlib
import logging
from time import monotonic
from typing import Final

from aiohomematic import i18n
from aiohomematic.const import (
    IGNORE_SYSVARS_BY_ID,
    VALUE_CHANGE_NO_FREE_CLIENT_RETRY,
    VALUE_CHANGE_READY_CHECK_INTERVAL,
    VALUE_CHANGE_RETRY_INITIAL,
    VALUE_CHANGE_RETRY_MAX,
    VALUE_CHANGE_STRUCTURE_SCAN_MIN_INTERVAL,
    VALUE_CHANGE_UNSUBSCRIBE_TIMEOUT,
    CentralState,
    SysvarValueChange,
)
from aiohomematic.exceptions import BaseHomematicException, ValueChangeException
from aiohomematic.interfaces import (
    CentralInfoProtocol,
    ConfigProviderProtocol,
    HubDataFetcherProtocol,
    HubDataPointManagerProtocol,
    PrimaryClientProviderProtocol,
    SysvarValueChangeClientProtocol,
    SysvarValueChangeSinkProtocol,
)
from aiohomematic.support import extract_exc_args

_LOGGER: Final = logging.getLogger(__name__)

# ValueChange error codes handled by the listener.
_CODE_UNKNOWN_CLIENT: Final = 404
_CODE_NO_FREE_CLIENT: Final = 409


class SysvarValueChangeListener:
    """Keep system variable values current through ValueChange long polling."""

    __slots__ = (
        "_active",
        "_central_info",
        "_client_id",
        "_config_provider",
        "_failure_logged",
        "_foreign_vids",
        "_hub_data_fetcher",
        "_hub_data_point_manager",
        "_last_triggered_scan",
        "_primary_client_provider",
        "_resubscribed",
        "_retry_delay",
        "_sysvar_sink",
        "_task",
        "_value_change_client",
        "_value_change_supported",
    )

    def __init__(
        self,
        *,
        central_info: CentralInfoProtocol,
        config_provider: ConfigProviderProtocol,
        primary_client_provider: PrimaryClientProviderProtocol,
        value_change_client: SysvarValueChangeClientProtocol,
        sysvar_sink: SysvarValueChangeSinkProtocol,
        hub_data_fetcher: HubDataFetcherProtocol,
        hub_data_point_manager: HubDataPointManagerProtocol,
    ) -> None:
        """Initialize the listener."""
        self._central_info: Final = central_info
        self._config_provider: Final = config_provider
        self._primary_client_provider: Final = primary_client_provider
        self._value_change_client: Final = value_change_client
        self._sysvar_sink: Final = sysvar_sink
        self._hub_data_fetcher: Final = hub_data_fetcher
        self._hub_data_point_manager: Final = hub_data_point_manager
        self._active: bool = False
        self._task: asyncio.Task[None] | None = None
        self._client_id: str | None = None
        # ids that never get a data point (filtered or ignored); they do not trigger a scan
        self._foreign_vids: Final[set[str]] = set(IGNORE_SYSVARS_BY_ID)
        self._last_triggered_scan: float = 0.0
        self._retry_delay: float = VALUE_CHANGE_RETRY_INITIAL
        self._failure_logged: bool = False
        # a 404 was answered by an immediate resubscribe, no successful poll since
        self._resubscribed: bool = False
        # result of the last ValueChange probe; None until a probe answered
        self._value_change_supported: bool | None = None

    @property
    def _ready(self) -> bool:
        """Return if the primary client is usable and a first system variable scan completed."""
        client = self._primary_client_provider.primary_client
        return (
            client is not None
            and client.available
            and self._central_info.state in (CentralState.RUNNING, CentralState.DEGRADED)
            and self._sysvar_sink.sysvar_scan_generation > 0
        )

    @property
    def is_active(self) -> bool:
        """Return if the listener has been started and not stopped."""
        return self._active

    @property
    def value_change_supported(self) -> bool | None:
        """
        Return the result of the last ValueChange probe.

        True when the backend offers the ValueChange.* methods, False when it lacks them,
        None while no probe has answered (setting off, central not ready, or every probe
        failed with a transport error).
        """
        return self._value_change_supported

    async def start(self) -> None:
        """Start the listener task."""
        if self._active:
            return
        self._active = True
        self._task = asyncio.create_task(self._run(), name=f"sysvar_value_change_{self._central_info.name}")

    async def stop(self) -> None:
        """Stop the listener task and unregister its ValueChange client."""
        if not self._active:
            return
        self._active = False
        if self._task and not self._task.done():
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
        self._task = None
        await self._discard_client()

    async def _apply(self, *, changes: tuple[SysvarValueChange, ...]) -> None:
        """Write the values; trigger a system variable scan for ids without a data point."""
        if not changes:
            return
        unknown = self._sysvar_sink.apply_sysvar_value_changes(changes=changes) - self._foreign_vids
        if not unknown or monotonic() - self._last_triggered_scan < VALUE_CHANGE_STRUCTURE_SCAN_MIN_INTERVAL:
            return
        # an id without a data point: a new system variable or a filtered one
        self._last_triggered_scan = monotonic()
        generation = self._sysvar_sink.sysvar_scan_generation
        await self._hub_data_fetcher.fetch_sysvar_data(scheduled=False)
        if self._sysvar_sink.sysvar_scan_generation != generation:
            self._foreign_vids.update(
                vid for vid in unknown if self._hub_data_point_manager.get_sysvar_data_point(vid=vid) is None
            )

    async def _discard_client(self) -> None:
        """Unregister the current ValueChange client, if any, without raising."""
        if (client_id := self._client_id) is None:
            return
        self._client_id = None
        # any failure: the client is gone for us either way, and stop() must reach the scheduler stop
        with contextlib.suppress(Exception):
            async with asyncio.timeout(VALUE_CHANGE_UNSUBSCRIBE_TIMEOUT):
                await self._value_change_client.unsubscribe_value_changes(client_id=client_id)

    async def _listen(self) -> None:
        """Subscribe, read all values and poll until the listener is stopped or not ready."""
        timer = self._config_provider.config.schedule_timer_config
        self._client_id = client_id = await self._value_change_client.subscribe_value_changes(
            max_wait_ms=timer.sysvar_value_change_max_wait_ms,
            min_wait_ms=timer.sysvar_value_change_min_wait_ms,
        )
        # values changed before the subscribe, or while no client existed
        await self._resync()
        while self._active and self._ready:
            result = await self._value_change_client.poll_value_changes(
                client_id=client_id, max_wait_ms=timer.sysvar_value_change_max_wait_ms
            )
            self._retry_delay = VALUE_CHANGE_RETRY_INITIAL
            self._resubscribed = False
            if self._failure_logged:  # only a completed poll proves the path works again
                _LOGGER.info(i18n.tr(key="log.central.sysvar_value_change.recovered", name=self._central_info.name))
                self._failure_logged = False
            await self._apply(changes=result.changes)
            if result.lost > 0:  # buffer overflow: the oldest changes are gone
                await self._resync()

    def _log_failed_once(self, *, exc: Exception, delay: float) -> None:
        """Log a failed subscribe or poll, once per failure period."""
        self._log_failure_once(
            message=i18n.tr(
                key="log.central.sysvar_value_change.failed",
                name=self._central_info.name,
                reason=extract_exc_args(exc=exc),
                seconds=int(delay),
            )
        )

    def _log_failure_once(self, *, message: str) -> None:
        """Log a warning unless one was logged since the last recovery."""
        if not self._failure_logged:
            _LOGGER.warning(message)
            self._failure_logged = True

    def _next_retry_delay(self) -> float:
        """Return the current retry delay and double it for the next failure."""
        delay = self._retry_delay
        self._retry_delay = min(self._retry_delay * 2, VALUE_CHANGE_RETRY_MAX)
        return delay

    async def _resync(self) -> None:
        """Read the current values of all system variables of the client."""
        if self._client_id is None:
            return
        result = await self._value_change_client.get_subscribed_values(client_id=self._client_id)
        await self._apply(changes=result.changes)

    async def _run(self) -> None:
        """Run the listener loop until stopped."""
        self._retry_delay = VALUE_CHANGE_RETRY_INITIAL
        self._failure_logged = False
        self._resubscribed = False
        while self._active:
            if not self._ready:
                await asyncio.sleep(VALUE_CHANGE_READY_CHECK_INTERVAL)
                continue
            try:
                self._value_change_supported = await self._value_change_client.is_value_change_supported()
                if not self._value_change_supported:
                    _LOGGER.info(
                        i18n.tr(key="log.central.sysvar_value_change.unsupported", name=self._central_info.name)
                    )
                    return
                await self._listen()
                await self._discard_client()  # not ready any more
                continue
            except ValueChangeException as exc:
                if exc.code == _CODE_UNKNOWN_CLIENT and not self._resubscribed:
                    # unknown client (expired, unsubscribed or bound to another session): new client, then resync
                    self._client_id = None
                    self._resubscribed = True
                    continue
                if exc.code == _CODE_NO_FREE_CLIENT:
                    delay = VALUE_CHANGE_NO_FREE_CLIENT_RETRY
                    self._log_failure_once(
                        message=i18n.tr(
                            key="log.central.sysvar_value_change.no_free_client",
                            name=self._central_info.name,
                            reason=extract_exc_args(exc=exc),
                            seconds=int(delay),
                        )
                    )
                else:
                    delay = self._next_retry_delay()
                    self._log_failed_once(exc=exc, delay=delay)
            except BaseHomematicException as exc:  # timeout, no connection, auth, circuit breaker open
                delay = self._next_retry_delay()
                self._log_failed_once(exc=exc, delay=delay)
            except Exception as exc:  # noqa: BLE001 - the background listener must never end on an unexpected error
                delay = self._next_retry_delay()
                self._log_failed_once(exc=exc, delay=delay)
            # A failed poll may still run on the backend and take changes; its client is
            # never polled again. The next round subscribes anew and reads all values.
            await self._discard_client()
            await asyncio.sleep(delay)
