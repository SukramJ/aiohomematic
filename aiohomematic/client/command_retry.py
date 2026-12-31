# SPDX-License-Identifier: MIT
# Copyright (c) 2021-2026
"""
Command retry handler for transient command failures.

Provides automatic retry with exponential backoff for set_value and put_paramset
operations that fail due to transient errors (network timeouts, temporary device
unreachability, DutyCycle exhaustion).

Key features:
- Exponential backoff with configurable limits
- Connection recovery awareness (waits for RecoveryCompletedEvent)
- Circuit breaker integration (aborts retry if breaker opens)
- Command tracking: a newer command supersedes older ones for an overlapping parameter
- Purge support (CRITICAL commands cancel all device retries)

Public API of this module is defined by __all__.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
import logging
import random
from typing import TYPE_CHECKING, Final

from aiohomematic.central.events.bus import RecoveryCompletedEvent
from aiohomematic.const import Parameter, ParamsetKey
from aiohomematic.exceptions import (
    AuthFailure,
    BaseHomematicException,
    CircuitBreakerOpenException,
    CommandSupersededError,
    InternalBackendException,
    NoConnectionException,
    UnsupportedException,
    ValidationException,
)

if TYPE_CHECKING:
    from xmlrpc.client import Fault as XmlRpcFault

    from aiohomematic.central.events.bus import EventBus
    from aiohomematic.const import DataPointKey, TimeoutConfig

_LOGGER: Final = logging.getLogger(__name__)

# XML-RPC fault codes that indicate transient failures
_RETRYABLE_FAULT_CODES: Final[frozenset[int]] = frozenset(
    {
        -1,  # UNREACH — device temporarily unreachable
        -8,  # INSUFFICIENT_DUTYCYCLE — DutyCycle exhausted
        -9,  # DEVICE_OUT_OF_RANGE — temporary RF problem
        -10,  # TRANSMISSION_PENDING — CCU already transmitting
    }
)

_FAULT_CODE_DUTY_CYCLE: Final = -8
_FAULT_CODE_TRANSMISSION_PENDING: Final = -10

# Jitter range applied to standard exponential backoff delays.
# ±20% prevents synchronized retry storms after mass failures.
_JITTER_FACTOR: Final = 0.2

# Non-retryable exceptions — permanent failures where retry cannot help
_NON_RETRYABLE_EXCEPTIONS: Final[tuple[type[BaseHomematicException], ...]] = (
    AuthFailure,
    CircuitBreakerOpenException,
    CommandSupersededError,
    UnsupportedException,
    ValidationException,
)


def is_retryable(*, exc: BaseException) -> bool:
    """
    Determine if an exception represents a transient failure worth retrying.

    Returns True for:
    - TimeoutError (RPC call timeout)
    - NoConnectionException (transient network failure)
    - InternalBackendException (CCU internal error)
    - ClientException wrapping a retryable XML-RPC fault code

    Returns False for:
    - AuthFailure, ValidationException, UnsupportedException (permanent)
    - CircuitBreakerOpenException (has own recovery)
    - CommandSupersededError (by design)
    """
    if isinstance(exc, _NON_RETRYABLE_EXCEPTIONS):
        return False
    if isinstance(exc, TimeoutError | NoConnectionException | InternalBackendException):
        return True
    # Check for wrapped XML-RPC fault codes in the __cause__ chain
    if isinstance(exc, BaseHomematicException) and (fault_code := _get_fault_code(exc=exc)) is not None:
        return fault_code in _RETRYABLE_FAULT_CODES
    return False


def _get_fault_code(*, exc: BaseException) -> int | None:
    """Extract XML-RPC fault code from exception __cause__ chain if present."""
    cause: BaseException | None = exc.__cause__
    while cause is not None:
        if hasattr(cause, "faultCode"):
            fault: XmlRpcFault = cause  # type: ignore[assignment]
            return int(fault.faultCode)
        cause = cause.__cause__
    return None


# VALUES parameters that command the same function of a channel under another name. A newer
# command for one of them replaces an older command for the others.
_LEVEL_PARAMETERS: Final[frozenset[str]] = frozenset({Parameter.LEVEL, Parameter.LEVEL_2, Parameter.LEVEL_SLATS})
_COMBINED_LEVEL_PARAMETERS: Final[frozenset[str]] = frozenset({Parameter.COMBINED_PARAMETER, Parameter.LEVEL_COMBINED})
_RF_MODE_PARAMETERS: Final[frozenset[str]] = frozenset(
    {
        Parameter.AUTO_MODE,
        Parameter.BOOST_MODE,
        Parameter.COMFORT_MODE,
        Parameter.LOWERING_MODE,
        Parameter.MANU_MODE,
        Parameter.PARTY_MODE_SUBMIT,
    }
)
_IP_MODE_PARAMETERS: Final[frozenset[str]] = frozenset(
    {Parameter.BOOST_MODE, Parameter.CONTROL_MODE, Parameter.SET_POINT_MODE}
)
# (parameters of the newer command, parameters of the older command it replaces)
_REPLACED_PARAMETERS: Final[tuple[tuple[frozenset[str], frozenset[str]], ...]] = (
    (_COMBINED_LEVEL_PARAMETERS, _LEVEL_PARAMETERS),
    (_LEVEL_PARAMETERS, _COMBINED_LEVEL_PARAMETERS),
    (frozenset({Parameter.STOP}), _LEVEL_PARAMETERS | _COMBINED_LEVEL_PARAMETERS),
    (_RF_MODE_PARAMETERS, _RF_MODE_PARAMETERS),
    (_IP_MODE_PARAMETERS, _IP_MODE_PARAMETERS),
    # MANU_MODE carries the target temperature.
    (frozenset({Parameter.MANU_MODE}), frozenset({Parameter.SET_TEMPERATURE})),
    (frozenset({Parameter.SET_TEMPERATURE}), frozenset({Parameter.MANU_MODE})),
)


def _get_replaced_parameters(*, parameters: frozenset[str]) -> frozenset[str]:
    """Return the VALUES parameters an older command must not set after one with the given parameters."""
    replaced = parameters
    for newer, older in _REPLACED_PARAMETERS:
        if parameters & newer:
            replaced |= older
    return replaced


class PendingCommand:
    """
    A command between its acceptance and its end.

    The parameters of a VALUES command belong together, so a newer command for one of them
    replaces it as a whole. Parameters of another paramset are independent settings: only the
    ones written by the newer command are left out of a retry.
    """

    __slots__ = (
        "channel_address",
        "is_dropped",
        "is_retryable",
        "parameters",
        "paramset_key",
        "superseded",
        "superseded_parameters",
    )

    def __init__(self, *, channel_address: str, paramset_key: str, parameters: frozenset[str]) -> None:
        """Initialize the command."""
        self.channel_address: Final = channel_address
        self.paramset_key: Final = paramset_key
        self.parameters: Final = parameters
        self.superseded: Final = asyncio.Event()
        self.superseded_parameters: Final[set[str]] = set()
        self.is_dropped: bool = False
        self.is_retryable: bool = False

    def supersede(self, *, parameters: frozenset[str] | None = None, drop: bool = False) -> bool:
        """
        Supersede the command, or some of its parameters. Return True if it is not repeated any more.

        With drop the command is not sent either, if it has not been sent yet.
        """
        self.superseded_parameters.update(self.parameters if parameters is None else parameters & self.parameters)
        if self.paramset_key != ParamsetKey.VALUES and not self.superseded_parameters.issuperset(self.parameters):
            return False
        if drop:
            self.is_dropped = True
        if self.superseded.is_set():
            return False
        self.superseded.set()
        return True


@dataclass(slots=True)
class CommandRetryMetrics:
    """Metrics for command retry tracking."""

    total_retries: int = 0
    """Total number of retry attempts."""

    successful_retries: int = 0
    """Retries that eventually succeeded."""

    exhausted_retries: int = 0
    """Retries that hit max_attempts without success."""

    recovery_waits: int = 0
    """Number of times waited for connection recovery."""

    recovery_wait_timeouts: int = 0
    """Recovery waits that timed out."""

    cancelled_retries: int = 0
    """Retries cancelled by supersede or purge."""

    def snapshot(self) -> CommandRetryMetrics:
        """Return an immutable copy of current metrics."""
        return CommandRetryMetrics(
            total_retries=self.total_retries,
            successful_retries=self.successful_retries,
            exhausted_retries=self.exhausted_retries,
            recovery_waits=self.recovery_waits,
            recovery_wait_timeouts=self.recovery_wait_timeouts,
            cancelled_retries=self.cancelled_retries,
        )


class CommandRetryHandler:
    """
    Retry handler for transient command failures.

    Integrates with:
    - Circuit Breaker: Aborts retry if circuit opens
    - Connection Recovery: Waits for RecoveryCompletedEvent on NoConnectionException
    - Command Throttle: Throttle is acquired once by the caller before retry begins
    - Optimistic Updates: Keeps optimistic value active during retries

    Concurrency
    -----------
    This class assumes single asyncio event-loop execution.
    Commands are registered in the order they are accepted, before any wait. A newer
    command supersedes every older one for an overlapping parameter of the channel,
    whether or not the newer one is retried itself. Cancellation is cooperative:
    the retry loop checks an ``asyncio.Event`` before each repetition and during
    each delay/recovery wait. External cancellation (purge, stop, supersede) sets
    the event, which causes the retry loop to raise ``CommandSupersededError``.
    The first attempt of a superseded command is still sent, because the throttle
    keeps the order per channel, unless the newer command bypasses the throttle.
    """

    __slots__ = (
        "_event_bus",
        "_interface_id",
        "_metrics",
        "_pending_commands",
        "_timeout_config",
    )

    def __init__(
        self,
        *,
        interface_id: str,
        timeout_config: TimeoutConfig,
        event_bus: EventBus,
    ) -> None:
        """Initialize command retry handler."""
        self._interface_id: Final = interface_id
        self._timeout_config: Final = timeout_config
        self._event_bus: Final = event_bus
        self._metrics: Final = CommandRetryMetrics()
        # Oldest command first
        self._pending_commands: Final[list[PendingCommand]] = []

    @property
    def active_retry_count(self) -> int:
        """Return number of currently active retries."""
        return sum(1 for command in self._pending_commands if command.is_retryable and not command.superseded.is_set())

    @property
    def enabled(self) -> bool:
        """Return if retry is globally enabled."""
        return self._timeout_config.command_retry_max_attempts > 0

    @property
    def metrics(self) -> CommandRetryMetrics:
        """Return current retry metrics."""
        return self._metrics

    def cancel_retries_for_device(self, *, device_address: str) -> int:
        """Cancel all pending commands for a device or channel. Return cancelled count."""
        prefix = f"{device_address}:"
        return self._cancel_commands(
            commands=[
                command
                for command in self._pending_commands
                if command.channel_address == device_address or command.channel_address.startswith(prefix)
            ]
        )

    def cancel_retries_for_dpk(self, *, dpk: DataPointKey) -> int:
        """Cancel pending commands for a specific data point. Return cancelled count."""
        return self._cancel_commands(
            commands=[
                command
                for command in self._pending_commands
                if command.channel_address == dpk.channel_address
                and command.paramset_key == dpk.paramset_key
                and dpk.parameter in command.parameters
            ]
        )

    def cancel_retries_for_interface(self) -> int:
        """Cancel all pending commands for this interface. Return cancelled count."""
        return self._cancel_commands(commands=list(self._pending_commands))

    async def execute_with_retry[T](
        self,
        *,
        operation: Callable[[], Awaitable[T]],
        dpk: DataPointKey,
        retry: bool = True,
        command: PendingCommand | None = None,
    ) -> T:
        """
        Execute an operation with retry on transient failures.

        Args:
            operation: Async callable (zero-arg) to execute.
            dpk: DataPointKey identifying the target data point (for logging).
            retry: Per-call override. False disables retry for this call.
            command: The command registered by the caller. Without it, one is registered
                for the data point for the duration of this call.

        Returns:
            The result of the operation.

        Raises:
            CommandSupersededError: If a newer command supersedes this retry.
            The last exception if all retries are exhausted or error is non-retryable.

        """
        if command is not None:
            return await self._execute(operation=operation, dpk=dpk, retry=retry, command=command)
        command = self.register_command(
            channel_address=dpk.channel_address,
            paramset_key=dpk.paramset_key,
            parameters=frozenset({dpk.parameter}),
        )
        try:
            return await self._execute(operation=operation, dpk=dpk, retry=retry, command=command)
        finally:
            self.release_command(command=command)

    def register_command(
        self, *, channel_address: str, paramset_key: str, parameters: frozenset[str], drop_unsent: bool = False
    ) -> PendingCommand:
        """
        Register a new command and supersede the older ones it replaces.

        paramset_key is the address of the peer for a link paramset. With drop_unsent, older
        commands that still wait for their first attempt are not sent at all.
        The caller has to release the command when it has ended.
        """
        replaced = _get_replaced_parameters(parameters=parameters) if paramset_key == ParamsetKey.VALUES else parameters
        for older in self._pending_commands:
            if (
                older.channel_address == channel_address
                and older.paramset_key == paramset_key
                and older.parameters & replaced
                and older.supersede(parameters=replaced, drop=drop_unsent)
            ):
                self._metrics.cancelled_retries += 1
                _LOGGER.debug(  # i18n-log: ignore
                    "COMMAND_RETRY: Superseding command for %s/%s",
                    channel_address,
                    ", ".join(sorted(older.parameters)),
                )
        command = PendingCommand(channel_address=channel_address, paramset_key=paramset_key, parameters=parameters)
        self._pending_commands.append(command)
        return command

    def release_command(self, *, command: PendingCommand) -> None:
        """Forget a command that has ended."""
        if command in self._pending_commands:
            self._pending_commands.remove(command)

    def _calculate_delay(self, *, attempt: int, exc: BaseException) -> float:
        """Calculate delay before next retry using exponential backoff with jitter."""
        tc = self._timeout_config
        fault_code = _get_fault_code(exc=exc)

        # Special delay for DutyCycle exhaustion (fixed — physically determined)
        if fault_code == _FAULT_CODE_DUTY_CYCLE:
            return tc.command_retry_duty_cycle_delay

        # Special delay for transmission pending (fixed — short wait for CCU)
        if fault_code == _FAULT_CODE_TRANSMISSION_PENDING:
            return tc.command_retry_transmission_pending_delay

        # Standard exponential backoff with ±20% jitter
        delay = tc.command_retry_base_delay * (tc.command_retry_backoff_factor ** (attempt - 1))
        delay = min(delay, tc.command_retry_max_delay)
        jitter = delay * random.uniform(-_JITTER_FACTOR, _JITTER_FACTOR)  # noqa: S311  # nosec B311 - backoff jitter, not security-sensitive
        return max(0.0, delay + jitter)

    def _cancel_commands(self, *, commands: list[PendingCommand]) -> int:
        """Cancel the commands, including those still waiting for their first attempt. Return cancelled count."""
        cancelled = sum(1 for command in commands if command.supersede(drop=True))
        self._metrics.cancelled_retries += cancelled
        return cancelled

    async def _execute[T](
        self, *, operation: Callable[[], Awaitable[T]], dpk: DataPointKey, retry: bool, command: PendingCommand
    ) -> T:
        """Execute the operation of a registered command."""
        max_attempts = self._timeout_config.command_retry_max_attempts

        # A command that bypasses the throttle has overtaken this one before it was sent
        if command.is_dropped:
            raise CommandSupersededError

        # Short-circuit: retry disabled globally or per-call
        if not retry or max_attempts <= 0:
            return await operation()

        cancel_event = command.superseded
        command.is_retryable = True

        try:
            last_exception: BaseException | None = None

            for attempt in range(1, max_attempts + 1):
                # Check for cancellation before each repetition
                if attempt > 1 and cancel_event.is_set():
                    raise CommandSupersededError

                try:
                    result = await operation()
                except BaseException as exc:
                    last_exception = exc

                    # Non-retryable — raise immediately
                    if not is_retryable(exc=exc):
                        raise

                    # A newer command has replaced this one while it was being sent
                    if cancel_event.is_set():
                        raise CommandSupersededError from exc

                    # Last attempt — raise
                    if attempt >= max_attempts:
                        self._metrics.exhausted_retries += 1
                        _LOGGER.warning(  # i18n-log: ignore
                            "COMMAND_RETRY: Exhausted %d attempts for %s/%s — last error: %s",
                            max_attempts,
                            dpk.channel_address,
                            dpk.parameter,
                            exc,
                        )
                        raise

                    # Calculate delay
                    delay = self._calculate_delay(attempt=attempt, exc=exc)
                    self._metrics.total_retries += 1

                    _LOGGER.debug(  # i18n-log: ignore
                        "COMMAND_RETRY: Attempt %d/%d for %s/%s failed (%s), retrying in %.1fs",
                        attempt,
                        max_attempts,
                        dpk.channel_address,
                        dpk.parameter,
                        type(exc).__name__,
                        delay,
                    )

                    # For NoConnectionException: wait for recovery event instead of blind delay
                    if isinstance(exc, NoConnectionException):
                        if not await self._wait_for_recovery(cancel_event=cancel_event):
                            # Recovery timed out — raise last error
                            raise
                    else:
                        await self._interruptible_sleep(delay=delay, cancel_event=cancel_event)
                else:
                    # Success on retry — log and record
                    if attempt > 1:
                        self._metrics.successful_retries += 1
                        _LOGGER.info(  # i18n-log: ignore
                            "COMMAND_RETRY: Succeeded for %s/%s after %d attempts",
                            dpk.channel_address,
                            dpk.parameter,
                            attempt,
                        )
                    return result

            # Should not reach here, but satisfy type checker
            assert last_exception is not None  # noqa: S101
            raise last_exception
        finally:
            command.is_retryable = False

    async def _interruptible_sleep(self, *, delay: float, cancel_event: asyncio.Event) -> None:
        """Sleep for *delay* seconds, raising CommandSupersededError if cancelled."""
        try:
            async with asyncio.timeout(delay):
                await cancel_event.wait()
            # cancel_event was set before timeout — command superseded
            raise CommandSupersededError
        except TimeoutError:
            # Normal: delay elapsed without cancellation
            pass

    async def _wait_for_recovery(self, *, cancel_event: asyncio.Event) -> bool:
        """
        Wait for connection recovery event instead of blind retry.

        Return True if recovery completed, False if timed out.

        Raises:
            CommandSupersededError: If the cancel_event is set during the wait.

        """
        self._metrics.recovery_waits += 1
        recovery_event = asyncio.Event()
        max_wait = self._timeout_config.command_retry_recovery_wait

        def _on_recovery(*, event: RecoveryCompletedEvent) -> None:
            if event.interface_id == self._interface_id or event.interface_id is None:
                recovery_event.set()

        unsub = self._event_bus.subscribe(
            event_type=RecoveryCompletedEvent,
            event_key=None,
            handler=_on_recovery,
        )
        recovery_task = asyncio.create_task(recovery_event.wait())
        cancel_task = asyncio.create_task(cancel_event.wait())
        try:
            _done, _pending = await asyncio.wait(
                {recovery_task, cancel_task},
                timeout=max_wait,
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            for t in (recovery_task, cancel_task):
                t.cancel()
            await asyncio.gather(recovery_task, cancel_task, return_exceptions=True)
            unsub()

        if cancel_event.is_set():
            raise CommandSupersededError
        if recovery_event.is_set():
            return True
        # Timeout — neither recovery nor cancellation
        self._metrics.recovery_wait_timeouts += 1
        _LOGGER.debug(  # i18n-log: ignore
            "COMMAND_RETRY: Recovery wait timed out after %.1fs for %s",
            max_wait,
            self._interface_id,
        )
        return False
