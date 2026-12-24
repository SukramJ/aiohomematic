# SPDX-License-Identifier: MIT
# Copyright (c) 2021-2026
"""
Unified connection recovery coordinator.

Overview
--------
This module provides the ConnectionRecoveryCoordinator which consolidates:
- SelfHealingCoordinator (event-driven triggers)
- RecoveryCoordinator (retry tracking, state transitions)
- BackgroundScheduler._check_connection (staged reconnection)

Into a single, event-driven recovery system.

Architecture
------------
The coordinator:
1. Subscribes to connection-related events (ConnectionLostEvent, CircuitBreakerTrippedEvent, CentralStateChangedEvent)
2. Executes staged recovery (TCP check → RPC check → warmup → reconnect → data load)
3. Tracks retry attempts with exponential backoff
4. Manages central state transitions (RECOVERING, RUNNING, DEGRADED, FAILED)
5. Provides heartbeat retry in FAILED state (including startup failures)

Event Flow
----------
::

    ConnectionLostEvent / CircuitBreakerTrippedEvent / CentralStateChangedEvent(FAILED)
        │
        ▼
    ConnectionRecoveryCoordinator
        │
        ├─► RecoveryStageChangedEvent (per stage transition)
        │
        ├─► RecoveryAttemptedEvent (per attempt)
        │
        └─► RecoveryCompletedEvent / RecoveryFailedEvent

    Startup Failure Flow:
    CentralState: INITIALIZING → FAILED (no clients) → Heartbeat Timer → Recovery

Public API
----------
- ConnectionRecoveryCoordinator: Main coordinator class
- MAX_RECOVERY_ATTEMPTS: Maximum retry attempts before FAILED state
- HEARTBEAT_RETRY_INTERVAL: Interval between heartbeat retries
- MAX_CONCURRENT_RECOVERIES: Maximum parallel recovery operations
"""

import asyncio
from dataclasses import dataclass, field
from datetime import datetime
import logging
import time
from typing import TYPE_CHECKING, Final

from aiohomematic.central.events import (
    CentralStateChangedEvent,
    RecoveryCompletedEvent,
    RecoveryFailedEvent,
    RecoveryStageChangedEvent,
    SystemStatusChangedEvent,
)
from aiohomematic.central.events.internal import (
    CircuitBreakerStateChangedEvent,
    CircuitBreakerTrippedEvent,
    ConnectionLostEvent,
    HeartbeatTimerFiredEvent,
    RecoveryAttemptedEvent,
)
from aiohomematic.client import CircuitState
from aiohomematic.const import (
    INTERFACES_REQUIRING_JSON_RPC_CLIENT,
    INTERFACES_REQUIRING_XML_RPC,
    CentralState,
    FailureReason,
    RecoveryStage,
    get_json_rpc_default_port,
)
from aiohomematic.metrics._protocols import RecoveryProviderForMetricsProtocol
from aiohomematic.store.types import IncidentSeverity, IncidentType

if TYPE_CHECKING:
    from collections.abc import Callable

    from aiohomematic.central.events import EventBus
    from aiohomematic.central.state_machine import CentralStateMachine
    from aiohomematic.interfaces import (
        CentralInfoProtocol,
        ClientProviderProtocol,
        ConfigProviderProtocol,
        CoordinatorProviderProtocol,
        DeviceDataRefresherProtocol,
        HubDataFetcherProtocol,
        IncidentRecorderProtocol,
        TaskSchedulerProtocol,
    )

_LOGGER: Final = logging.getLogger(__name__)

# Maximum number of recovery attempts before transitioning to FAILED
MAX_RECOVERY_ATTEMPTS: Final[int] = 8

# Interval between heartbeat retries in FAILED state (seconds)
HEARTBEAT_RETRY_INTERVAL: Final[float] = 60.0

# Base delay between recovery attempts (seconds)
BASE_RETRY_DELAY: Final[float] = 5.0

# Maximum delay between recovery attempts (seconds)
MAX_RETRY_DELAY: Final[float] = 60.0

# Maximum concurrent recovery operations
MAX_CONCURRENT_RECOVERIES: Final[int] = 2


@dataclass(slots=True)
class InterfaceRecoveryState:
    """
    State tracking for recovery of a single interface.

    Tracks attempt count, timing, stage progression, and history.
    """

    interface_id: str
    attempt_count: int = 0
    last_attempt: datetime | None = None
    last_success: datetime | None = None
    consecutive_failures: int = 0
    current_stage: RecoveryStage = RecoveryStage.IDLE
    stage_entered_at: datetime = field(default_factory=datetime.now)
    stages_completed: list[RecoveryStage] = field(default_factory=list)
    recovery_start_time: float | None = None

    @property
    def can_retry(self) -> bool:
        """Check if another retry attempt is allowed."""
        return self.attempt_count < MAX_RECOVERY_ATTEMPTS

    @property
    def next_retry_delay(self) -> float:
        """Calculate delay before next retry using exponential backoff."""
        if self.consecutive_failures == 0:
            return BASE_RETRY_DELAY
        # Exponential backoff: BASE * 2^(failures-1), capped at MAX
        delay: float = BASE_RETRY_DELAY * (2 ** (self.consecutive_failures - 1))
        return float(min(delay, MAX_RETRY_DELAY))

    def record_failure(self) -> None:
        """Record a failed recovery attempt."""
        self.consecutive_failures += 1
        self.last_attempt = datetime.now()
        self.attempt_count += 1

    def record_success(self) -> None:
        """Record a successful recovery attempt."""
        self.consecutive_failures = 0
        self.last_success = datetime.now()
        self.last_attempt = datetime.now()
        self.attempt_count += 1

    def reset(self) -> None:
        """Reset recovery state after successful recovery."""
        self.attempt_count = 0
        self.consecutive_failures = 0
        self.current_stage = RecoveryStage.IDLE
        self.stages_completed.clear()
        self.recovery_start_time = None

    def start_recovery(self) -> None:
        """Start a new recovery cycle."""
        self.recovery_start_time = time.perf_counter()
        self.current_stage = RecoveryStage.IDLE
        self.stage_entered_at = datetime.now()
        self.stages_completed.clear()

    def transition_to_stage(self, *, new_stage: RecoveryStage) -> float:
        """
        Transition to a new recovery stage.

        Args:
            new_stage: The new stage to transition to

        Returns:
            Duration in the old stage in milliseconds.

        """
        duration_ms = (datetime.now() - self.stage_entered_at).total_seconds() * 1000
        if self.current_stage not in (RecoveryStage.IDLE, RecoveryStage.RECOVERED, RecoveryStage.FAILED):
            self.stages_completed.append(self.current_stage)
        self.current_stage = new_stage
        self.stage_entered_at = datetime.now()
        return duration_ms


class ConnectionRecoveryCoordinator(RecoveryProviderForMetricsProtocol):
    """
    Unified coordinator for connection recovery.

    Consolidates:
    - SelfHealingCoordinator (event-driven triggers)
    - RecoveryCoordinator (retry tracking, state transitions)
    - BackgroundScheduler._check_connection (staged reconnection)

    Thread Safety
    -------------
    This class is designed for single-threaded asyncio use.
    All event handlers and recovery operations run in the same event loop.

    Example Usage
    -------------
        coordinator = ConnectionRecoveryCoordinator(
            central_info=central,
            config_provider=central,
            client_provider=central,
            coordinator_provider=central,
            device_data_refresher=central,
            event_bus=central.event_bus,
            task_scheduler=central,
            hub_data_fetcher=central.hub_coordinator,
            state_machine=central.state_machine,
        )

        # Recovery happens automatically via events

        # To stop:
        coordinator.stop()

    """

    __slots__ = (
        "_active_recoveries",
        "_central_info",
        "_client_provider",
        "_config_provider",
        "_coordinator_provider",
        "_device_data_refresher",
        "_event_bus",
        "_failed_interfaces",
        "_heartbeat_task",
        "_hub_data_fetcher",
        "_in_failed_state",
        "_incident_recorder",
        "_recovery_semaphore",
        "_recovery_states",
        "_shutdown",
        "_state_machine",
        "_task_scheduler",
        "_unsubscribers",
    )

    def __init__(
        self,
        *,
        central_info: CentralInfoProtocol,
        config_provider: ConfigProviderProtocol,
        client_provider: ClientProviderProtocol,
        coordinator_provider: CoordinatorProviderProtocol,
        device_data_refresher: DeviceDataRefresherProtocol,
        event_bus: EventBus,
        task_scheduler: TaskSchedulerProtocol,
        hub_data_fetcher: HubDataFetcherProtocol | None = None,
        state_machine: CentralStateMachine | None = None,
        incident_recorder: IncidentRecorderProtocol | None = None,
    ) -> None:
        """
        Initialize the connection recovery coordinator.

        Args:
            central_info: Central system information
            config_provider: Configuration provider
            client_provider: Client lookup provider
            coordinator_provider: Coordinator provider for client coordinator access
            device_data_refresher: Device data refresh operations
            event_bus: Event bus for subscriptions and publishing
            task_scheduler: Task scheduler for async operations
            hub_data_fetcher: Optional hub data fetcher for refreshing hub data after recovery
            state_machine: Optional central state machine
            incident_recorder: Optional incident recorder for diagnostic events

        """
        self._central_info: Final = central_info
        self._config_provider: Final = config_provider
        self._client_provider: Final = client_provider
        self._coordinator_provider: Final = coordinator_provider
        self._device_data_refresher: Final = device_data_refresher
        self._event_bus: Final = event_bus
        self._task_scheduler: Final = task_scheduler
        self._hub_data_fetcher = hub_data_fetcher
        self._state_machine = state_machine
        self._incident_recorder = incident_recorder

        # Recovery state tracking
        self._recovery_states: dict[str, InterfaceRecoveryState] = {}
        self._active_recoveries: set[str] = set()
        # Interfaces that only the heartbeat retries: regular retries used up, failed heartbeat run or failed startup
        self._failed_interfaces: set[str] = set()
        self._recovery_semaphore = asyncio.Semaphore(MAX_CONCURRENT_RECOVERIES)
        self._in_failed_state: bool = False
        self._shutdown: bool = False
        self._heartbeat_task: asyncio.Task[None] | None = None
        self._unsubscribers: list[Callable[[], None]] = []

        # Subscribe to connection-related events
        self._subscribe_to_events()

        _LOGGER.debug("CONNECTION_RECOVERY: Coordinator initialized for %s", self._central_info.name)

    @property
    def in_recovery(self) -> bool:
        """Return True if any recovery is in progress."""
        return bool(self._active_recoveries)

    @property
    def recovery_states(self) -> dict[str, InterfaceRecoveryState]:
        """Return recovery states for all tracked interfaces."""
        return self._recovery_states.copy()

    def get_recovery_state(self, *, interface_id: str) -> InterfaceRecoveryState | None:
        """Return recovery state for a specific interface."""
        return self._recovery_states.get(interface_id)

    def set_state_machine(self, *, state_machine: CentralStateMachine) -> None:
        """Set the state machine reference."""
        self._state_machine = state_machine

    def stop(self) -> None:
        """Stop the coordinator and unsubscribe from events."""
        self._shutdown = True

        # Cancel heartbeat task if running
        if self._heartbeat_task and not self._heartbeat_task.done():
            self._heartbeat_task.cancel()

        # Unsubscribe from all events
        for unsub in self._unsubscribers:
            unsub()
        self._unsubscribers.clear()

        _LOGGER.debug("CONNECTION_RECOVERY: Coordinator stopped for %s", self._central_info.name)

    async def _check_rpc_available(self, *, interface_id: str) -> bool:
        """Check if RPC interface is available."""
        try:
            client = self._client_provider.get_client(interface_id=interface_id)

            # For JSON-RPC-only interfaces (CUxD, CCU-Jack), use check_connection_availability
            # which internally calls Interface.isPresent via JSON-RPC
            if client.interface in INTERFACES_REQUIRING_JSON_RPC_CLIENT - INTERFACES_REQUIRING_XML_RPC:
                return await client.check_connection_availability(handle_ping_pong=False)

            # For XML-RPC interfaces, use system.listMethods via proxy
            # pylint: disable=protected-access
            # Get the proxy - it may be directly on the client or on the backend
            proxy = None
            if hasattr(client, "_proxy"):
                proxy = client._proxy
            elif hasattr(client, "_backend") and hasattr(client._backend, "_proxy"):
                proxy = client._backend._proxy

            if proxy is not None and hasattr(proxy, "system"):
                # Reset the transport before checking - the HTTP connection may be
                # in an inconsistent state (e.g., ResponseNotReady) after connection loss.
                # This forces a fresh TCP connection for the RPC check.
                if hasattr(proxy, "_reset_transport"):
                    proxy._reset_transport()

                result = await proxy.system.listMethods()
                return bool(result)

            _LOGGER.debug(
                "CONNECTION_RECOVERY: No suitable proxy found for RPC check on %s",
                interface_id,
            )
        except Exception as ex:  # noqa: BLE001 - RPC health probe; any failure means unhealthy
            _LOGGER.debug(
                "CONNECTION_RECOVERY: RPC check failed for %s: %s",
                interface_id,
                ex,
            )
        return False

    async def _check_tcp_port_available(self, *, host: str, port: int) -> bool:
        """Check if a TCP port is available (non-invasive connectivity check)."""
        try:
            _reader, writer = await asyncio.wait_for(
                asyncio.open_connection(host, port),
                timeout=2.0,
            )
            writer.close()
            await writer.wait_closed()
        except TimeoutError, OSError:
            return False
        return True

    async def _complete_recovery(self, *, interface_id: str, state: InterfaceRecoveryState) -> None:
        """Record a successful recovery, reset its state and announce the restored connection."""
        self._failed_interfaces.discard(interface_id)
        state.record_success()
        # Record incident before reset (preserves recovery metrics)
        self._record_connection_restored_incident(interface_id=interface_id, state=state)
        await self._emit_recovery_completed(interface_id=interface_id, state=state)
        state.reset()
        # Emit connection_state event to notify integration of connection restored
        # This clears the repair notification created when recovery started
        await self._event_bus.publish(
            event=SystemStatusChangedEvent(
                timestamp=datetime.now(),
                connection_state=(interface_id, True),
            )
        )

    async def _emit_recovery_attempt(
        self,
        *,
        interface_id: str,
        state: InterfaceRecoveryState,
        success: bool,
        error_message: str | None = None,
    ) -> None:
        """Emit a recovery attempt event."""
        await self._event_bus.publish(
            event=RecoveryAttemptedEvent(
                timestamp=datetime.now(),
                interface_id=interface_id,
                attempt_number=state.attempt_count,
                max_attempts=MAX_RECOVERY_ATTEMPTS,
                stage_reached=state.current_stage,
                success=success,
                error_message=error_message,
            )
        )

    async def _emit_recovery_completed(
        self,
        *,
        interface_id: str,
        state: InterfaceRecoveryState,
    ) -> None:
        """Emit a recovery completed event."""
        duration_ms = (time.perf_counter() - state.recovery_start_time) * 1000 if state.recovery_start_time else 0.0

        await self._event_bus.publish(
            event=RecoveryCompletedEvent(
                timestamp=datetime.now(),
                interface_id=interface_id,
                central_name=self._central_info.name,
                total_attempts=state.attempt_count,
                total_duration_ms=duration_ms,
                stages_completed=tuple(state.stages_completed),
            )
        )

    async def _emit_recovery_failed(
        self,
        *,
        interface_id: str,
        state: InterfaceRecoveryState,
    ) -> None:
        """Emit a recovery failed event."""
        duration_ms = (time.perf_counter() - state.recovery_start_time) * 1000 if state.recovery_start_time else 0.0

        await self._event_bus.publish(
            event=RecoveryFailedEvent(
                timestamp=datetime.now(),
                interface_id=interface_id,
                central_name=self._central_info.name,
                total_attempts=state.attempt_count,
                total_duration_ms=duration_ms,
                last_stage_reached=state.current_stage,
                failure_reason=FailureReason.UNKNOWN,
                requires_manual_intervention=True,
            )
        )

    async def _execute_recovery_stages(self, *, interface_id: str) -> bool:
        """
        Execute staged recovery for an interface.

        Returns True if recovery succeeded, False otherwise.
        """
        if interface_id not in self._recovery_states:
            return False

        timeout_config = self._config_provider.config.timeout_config

        # Check if client exists - different recovery paths for startup vs runtime failures
        client_exists = False
        try:
            self._client_provider.get_client(interface_id=interface_id)
            client_exists = True
        except Exception:  # noqa: BLE001 - client lookup must not abort recovery path selection; treat any failure as "no client yet"
            client_exists = False

        try:
            # Stage: DETECTING → COOLDOWN
            await self._transition_stage(interface_id=interface_id, new_stage=RecoveryStage.COOLDOWN)
            await asyncio.sleep(timeout_config.reconnect_initial_cooldown)

            # Stage: COOLDOWN → TCP_CHECKING
            await self._transition_stage(interface_id=interface_id, new_stage=RecoveryStage.TCP_CHECKING)
            if not await self._stage_tcp_check(interface_id=interface_id):
                return False

            if client_exists:
                # Runtime failure - client exists but lost connection
                # Do full RPC validation before reconnecting

                # Stage: TCP_CHECKING → RPC_CHECKING
                await self._transition_stage(interface_id=interface_id, new_stage=RecoveryStage.RPC_CHECKING)
                if not await self._stage_rpc_check(interface_id=interface_id):
                    return False

                # Stage: RPC_CHECKING → WARMING_UP
                await self._transition_stage(interface_id=interface_id, new_stage=RecoveryStage.WARMING_UP)
                await asyncio.sleep(timeout_config.reconnect_warmup_delay)

                # Stage: WARMING_UP → STABILITY_CHECK
                await self._transition_stage(interface_id=interface_id, new_stage=RecoveryStage.STABILITY_CHECK)
                if not await self._stage_stability_check(interface_id=interface_id):
                    return False
            else:
                # Startup failure - client never created
                # Skip RPC/Warmup/Stability checks - client doesn't exist yet
                _LOGGER.info(  # i18n-log: ignore
                    "CONNECTION_RECOVERY: Startup failure for %s - skipping RPC checks, proceeding to client creation",
                    interface_id,
                )

            # Stage: (STABILITY_CHECK or TCP_CHECKING) → RECONNECTING
            await self._transition_stage(interface_id=interface_id, new_stage=RecoveryStage.RECONNECTING)
            if not await self._stage_reconnect(interface_id=interface_id):
                return False

            # Stage: RECONNECTING → DATA_LOADING
            await self._transition_stage(interface_id=interface_id, new_stage=RecoveryStage.DATA_LOADING)
            if not await self._stage_data_load(interface_id=interface_id):
                return False

            # Stage: DATA_LOADING → RECOVERED
            await self._transition_stage(interface_id=interface_id, new_stage=RecoveryStage.RECOVERED)

        except asyncio.CancelledError:
            _LOGGER.debug("CONNECTION_RECOVERY: Recovery cancelled for %s", interface_id)
            raise
        except Exception:
            _LOGGER.exception(  # i18n-log: ignore
                "CONNECTION_RECOVERY: Exception during recovery of %s",
                interface_id,
            )
            return False
        else:
            return True

    def _get_client_port(self, *, interface_id: str) -> int | None:
        """Get the port for a client."""
        try:
            client = self._client_provider.get_client(interface_id=interface_id)
            # Access internal config to get port - pylint: disable=protected-access
            # InterfaceClient stores config in _interface_config directly
            if hasattr(client, "_interface_config"):
                port = client._interface_config.port
                return port if isinstance(port, int) else None
            # ClientCCU stores config in _config.interface_config
            if hasattr(client, "_config") and hasattr(client._config, "interface_config"):
                port = client._config.interface_config.port
                return port if isinstance(port, int) else None
        except Exception:  # noqa: BLE001, S110 - port lookup must survive any client-structure or attribute error; return None to trigger config fallback
            pass
        return None

    def _get_interfaces_for_heartbeat(self) -> list[str]:
        """
        Return all interfaces the heartbeat has to recover.

        These are all failed interfaces, even if their client reports available, and interfaces without
        an available client. An interface with a recovery in progress is left alone.
        """
        interface_ids: list[str] = []
        for iid, state in self._recovery_states.items():
            if iid in self._active_recoveries:
                continue
            if iid in self._failed_interfaces or not state.can_retry:
                interface_ids.append(iid)
                continue
            try:
                if not self._client_provider.get_client(interface_id=iid).available:
                    interface_ids.append(iid)
            except Exception:  # noqa: BLE001 - heartbeat scan must not abort on any client-lookup failure; treat as needing recovery
                interface_ids.append(iid)
        return interface_ids

    async def _handle_max_retries_reached(self, *, interface_id: str) -> None:
        """Handle when max retries are reached for an interface."""
        self._in_failed_state = True
        self._failed_interfaces.add(interface_id)
        self._active_recoveries.discard(interface_id)
        self._transition_after_recovery(recovered=False, failed_interface_id=interface_id)

        if state := self._recovery_states.get(interface_id):
            await self._emit_recovery_failed(interface_id=interface_id, state=state)

        # Start heartbeat timer if not already running
        self._start_heartbeat_timer()

        _LOGGER.error(  # i18n-log: ignore
            "CONNECTION_RECOVERY: FAILED state entered for %s - max retries reached. "
            "Will retry every %d seconds via heartbeat.",
            interface_id,
            int(HEARTBEAT_RETRY_INTERVAL),
        )

    def _has_connected_interface(self) -> bool:
        """Return True if a client is available for an interface that is not failed."""
        return any(
            self._client_provider.get_client(interface_id=interface_id).available
            for interface_id in self._client_provider.interface_ids
            if interface_id not in self._failed_interfaces
        )

    async def _heartbeat_loop(self) -> None:
        """Heartbeat loop for FAILED state retries. Only one loop runs at a time."""
        # The task scheduler does not return the task, so the loop registers itself.
        if self._heartbeat_task and not self._heartbeat_task.done():
            return
        self._heartbeat_task = current_task = asyncio.current_task()

        try:
            while self._in_failed_state and not self._shutdown:
                await asyncio.sleep(HEARTBEAT_RETRY_INTERVAL)

                # Re-check conditions after sleep (state may have changed during await)
                if not self._in_failed_state or self._shutdown:
                    return  # type: ignore[unreachable]

                if failed_interfaces := self._get_interfaces_for_heartbeat():
                    # Reset attempt counts to allow retry
                    for iid in failed_interfaces:
                        self._recovery_states[iid].attempt_count = MAX_RECOVERY_ATTEMPTS - 1

                    # Emit heartbeat event
                    await self._event_bus.publish(
                        event=HeartbeatTimerFiredEvent(
                            timestamp=datetime.now(),
                            central_name=self._central_info.name,
                            interface_ids=tuple(failed_interfaces),
                        )
                    )
        finally:
            # A stopped loop may end after its successor has registered
            if self._heartbeat_task is current_task:
                self._heartbeat_task = None

    def _is_known_interface(self, *, interface_id: str) -> bool:
        """Return True if a client or an interface configuration exists for the interface_id."""
        return self._client_provider.has_client(interface_id=interface_id) or any(
            interface_config.interface_id == interface_id
            for interface_config in self._config_provider.config.enabled_interface_configs
        )

    def _on_central_state_changed(self, *, event: CentralStateChangedEvent) -> None:
        """
        Handle central state changed event.

        Starts recovery when central transitions to FAILED state due to
        startup failures (no clients connected). This ensures automatic
        reconnection even when the backend wasn't available at startup.
        """
        if self._shutdown:
            return

        # Only act when transitioning TO failed state
        if event.new_state != CentralState.FAILED:
            return

        # Check if this is a startup failure (no clients connected)
        # vs a runtime failure (clients existed but lost connection)
        # Note: trigger format is "no clients connected (<context>)" e.g.
        # "no clients connected (start() completed)" — use startswith for robust matching.
        if event.old_state == CentralState.INITIALIZING and (
            event.trigger is not None and event.trigger.startswith("no clients connected")
        ):
            _LOGGER.info(  # i18n-log: ignore
                "CONNECTION_RECOVERY: Central FAILED during startup (reason: %s), "
                "starting heartbeat retry for automatic reconnection",
                event.trigger,
            )

            # Enter failed state and start heartbeat timer
            self._in_failed_state = True
            self._start_heartbeat_timer()

            # Get all configured interfaces to initialize recovery state
            for interface_config in self._config_provider.config.enabled_interface_configs:
                if (interface_id := interface_config.interface_id) not in self._recovery_states:
                    self._recovery_states[interface_id] = InterfaceRecoveryState(interface_id=interface_id)
                self._failed_interfaces.add(interface_id)

    def _on_circuit_breaker_state_changed(self, *, event: CircuitBreakerStateChangedEvent) -> None:
        """Handle circuit breaker state change event."""
        if self._shutdown:
            return

        # Only act on recovery: HALF_OPEN → CLOSED
        if event.old_state == CircuitState.HALF_OPEN and event.new_state == CircuitState.CLOSED:
            # The shared JSON-RPC client reports the backend URL, which has no interface data to refresh.
            if not self._is_known_interface(interface_id=event.interface_id):
                return

            _LOGGER.info(  # i18n-log: ignore
                "CONNECTION_RECOVERY: Circuit breaker recovered for %s, triggering data refresh",
                event.interface_id,
            )
            # Schedule data refresh for the recovered interface
            iid = event.interface_id

            async def refresh_data() -> None:
                await self._refresh_interface_data(interface_id=iid)

            self._task_scheduler.create_task(
                target=refresh_data,
                name=f"recovery_refresh_{event.interface_id}",
            )

    def _on_circuit_breaker_tripped(self, *, event: CircuitBreakerTrippedEvent) -> None:
        """Handle circuit breaker tripped event."""
        if self._shutdown:
            return

        interface_id = event.interface_id

        _LOGGER.warning(  # i18n-log: ignore
            "CONNECTION_RECOVERY: Circuit breaker tripped for %s after %d failures",
            interface_id,
            event.failure_count,
        )

        # The breaker of the shared JSON-RPC client reports the backend URL instead of an interface.
        # There is nothing to reconnect for it: the breaker closes by itself once requests succeed.
        if not self._is_known_interface(interface_id=interface_id):
            return

        # Circuit breaker trip indicates connection issues - start recovery if not already.
        # A failed interface is left to the heartbeat.
        if interface_id not in self._active_recoveries and interface_id not in self._failed_interfaces:

            async def start_recovery_cb() -> None:
                await self._start_recovery(interface_id=interface_id)

            self._task_scheduler.create_task(
                target=start_recovery_cb,
                name=f"recovery_cb_{interface_id}",
            )

    def _on_connection_lost(self, *, event: ConnectionLostEvent) -> None:
        """Handle connection lost event."""
        if self._shutdown:
            return

        # Skip if already recovering this interface
        if (interface_id := event.interface_id) in self._active_recoveries:
            _LOGGER.debug(
                "CONNECTION_RECOVERY: %s already recovering, skipping duplicate event",
                interface_id,
            )
            return

        # The connection check reports a failed interface again and again while others keep the central operational
        if interface_id in self._failed_interfaces:
            _LOGGER.debug("CONNECTION_RECOVERY: %s is retried by the heartbeat, skipping event", interface_id)
            return

        _LOGGER.info(  # i18n-log: ignore
            "CONNECTION_RECOVERY: Connection lost for %s (reason: %s), starting recovery",
            interface_id,
            event.reason,
        )

        # Record incident for diagnostic purposes
        self._record_connection_lost_incident(event=event)

        # Start recovery for this interface
        async def start_recovery() -> None:
            await self._start_recovery(interface_id=interface_id)

        self._task_scheduler.create_task(
            target=start_recovery,
            name=f"recovery_{interface_id}",
        )

    def _on_heartbeat_timer_fired(self, *, event: HeartbeatTimerFiredEvent) -> None:
        """Handle heartbeat timer fired event."""
        if self._shutdown or not self._in_failed_state:
            return

        _LOGGER.info(  # i18n-log: ignore
            "CONNECTION_RECOVERY: Heartbeat retry for %s with %d failed interfaces",
            event.central_name,
            len(event.interface_ids),
        )

        # Start recovery for all failed interfaces
        self._task_scheduler.create_task(
            target=lambda: self._recover_all_interfaces(interface_ids=list(event.interface_ids)),
            name="heartbeat_recovery",
        )

    def _record_connection_lost_incident(self, *, event: ConnectionLostEvent) -> None:
        """Record a CONNECTION_LOST incident for diagnostics."""
        if (incident_recorder := self._incident_recorder) is None:
            return

        interface_id = event.interface_id
        reason = event.reason
        detected_at = event.detected_at.isoformat() if event.detected_at else None

        # Gather client state information if available
        client_state: str | None = None
        circuit_breaker_state: str | None = None
        try:
            if client := self._client_provider.get_client(interface_id=interface_id):
                client_state = client.state.state.value if hasattr(client.state, "state") else None
                # pylint: disable=protected-access
                if hasattr(client, "_circuit_breaker") and client._circuit_breaker:
                    circuit_breaker_state = client._circuit_breaker.state.value
                # pylint: enable=protected-access
        except Exception:  # noqa: BLE001, S110 - incident recording must never fail on client-state probing; proceed with best-effort context
            pass

        # Get recovery state if available
        recovery_attempt_count = 0
        if (recovery_state := self._recovery_states.get(interface_id)) is not None:
            recovery_attempt_count = recovery_state.attempt_count

        context = {
            "reason": reason,
            "detected_at": detected_at,
            "client_state": client_state,
            "circuit_breaker_state": circuit_breaker_state,
            "recovery_attempt_count": recovery_attempt_count,
            "active_recoveries": list(self._active_recoveries),
            "in_failed_state": self._in_failed_state,
        }

        async def _record() -> None:
            try:
                await incident_recorder.record_incident(
                    incident_type=IncidentType.CONNECTION_LOST,
                    severity=IncidentSeverity.ERROR,
                    message=f"Connection lost for {interface_id}: {reason}",
                    interface_id=interface_id,
                    context=context,
                )
            except Exception as err:  # noqa: BLE001 - incident recording must never fail the recovery flow  # pragma: no cover
                _LOGGER.debug(
                    "CONNECTION_RECOVERY: Failed to record connection lost incident for %s: %s",
                    interface_id,
                    err,
                )

        # Schedule the async recording via task scheduler
        self._task_scheduler.create_task(
            target=_record(),
            name=f"record_connection_lost_incident_{interface_id}",
        )

    def _record_connection_restored_incident(
        self,
        *,
        interface_id: str,
        state: InterfaceRecoveryState,
    ) -> None:
        """Record a CONNECTION_RESTORED incident for diagnostics."""
        if (incident_recorder := self._incident_recorder) is None:
            return

        # Calculate recovery duration
        duration_ms = (time.perf_counter() - state.recovery_start_time) * 1000 if state.recovery_start_time else 0.0

        # Gather client state information if available
        client_state: str | None = None
        circuit_breaker_state: str | None = None
        try:
            if client := self._client_provider.get_client(interface_id=interface_id):
                client_state = client.state.state.value if hasattr(client.state, "state") else None
                # pylint: disable=protected-access
                if hasattr(client, "_circuit_breaker") and client._circuit_breaker:
                    circuit_breaker_state = client._circuit_breaker.state.value
                # pylint: enable=protected-access
        except Exception:  # noqa: BLE001, S110 - incident recording must never fail on client-state probing; proceed with best-effort context
            pass

        context = {
            "total_attempts": state.attempt_count,
            "total_duration_ms": round(duration_ms, 2),
            "stages_completed": [s.value for s in state.stages_completed],
            "client_state": client_state,
            "circuit_breaker_state": circuit_breaker_state,
            "was_in_failed_state": self._in_failed_state,
        }

        async def _record() -> None:
            try:
                await incident_recorder.record_incident(
                    incident_type=IncidentType.CONNECTION_RESTORED,
                    severity=IncidentSeverity.INFO,
                    message=f"Connection restored for {interface_id} after {state.attempt_count} attempt(s)",
                    interface_id=interface_id,
                    context=context,
                )
            except Exception as err:  # noqa: BLE001 - incident recording must never fail the recovery flow  # pragma: no cover
                _LOGGER.debug(
                    "CONNECTION_RECOVERY: Failed to record connection restored incident for %s: %s",
                    interface_id,
                    err,
                )

        # Schedule the async recording via task scheduler
        self._task_scheduler.create_task(
            target=_record(),
            name=f"record_connection_restored_incident_{interface_id}",
        )

    async def _recover_all_interfaces(self, *, interface_ids: list[str]) -> None:
        """Recover multiple interfaces with throttling."""
        if self._shutdown:
            return

        # Another recovery may have started for an interface since the heartbeat fired
        if not (interface_ids := [iid for iid in interface_ids if iid not in self._active_recoveries]):
            return

        # Drive the central state machine through RECOVERING before running the
        # stages. VALID_CENTRAL_TRANSITIONS forbids FAILED -> RUNNING and
        # FAILED -> DEGRADED, so without this hop the final transitions below
        # would silently no-op on startup-failure recoveries triggered by the
        # heartbeat loop (central stays FAILED forever, entities stay
        # unavailable until the integration is reloaded).
        self._active_recoveries.update(interface_ids)
        try:
            self._transition_to_recovering()

            async def throttled_recovery(interface_id: str) -> bool:
                async with self._recovery_semaphore:
                    if (state := self._recovery_states.get(interface_id)) is not None:
                        state.start_recovery()
                    return await self._execute_recovery_stages(interface_id=interface_id)

            # Run recoveries in parallel with throttling
            tasks = [throttled_recovery(iid) for iid in interface_ids]
            results = await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            for iid in interface_ids:
                self._active_recoveries.discard(iid)

        for iid, result in zip(interface_ids, results, strict=True):
            if result is not True:
                self._failed_interfaces.add(iid)
            elif (state := self._recovery_states.get(iid)) is not None:
                await self._complete_recovery(interface_id=iid, state=state)

        self._transition_after_recovery(recovered=any(result is True for result in results))

    async def _refresh_hub_data_after_recovery(self) -> None:
        """Refresh hub data (system update, programs, sysvars) after recovery."""
        if self._hub_data_fetcher is None:
            return

        _LOGGER.debug(
            "CONNECTION_RECOVERY: Refreshing hub data for %s",
            self._central_info.name,
        )

        # Refresh system update data first - most important after CCU restart/update
        try:
            await self._hub_data_fetcher.fetch_system_update_data(scheduled=False)
            _LOGGER.debug("CONNECTION_RECOVERY: System update data refreshed")
        except Exception:
            _LOGGER.debug(  # i18n-log: ignore
                "CONNECTION_RECOVERY: Failed to refresh system update data",
                exc_info=True,
            )

        # Refresh programs if enabled
        if self._config_provider.config.enable_program_scan:
            try:
                await self._hub_data_fetcher.fetch_program_data(scheduled=False)
                _LOGGER.debug("CONNECTION_RECOVERY: Program data refreshed")
            except Exception:
                _LOGGER.debug(  # i18n-log: ignore
                    "CONNECTION_RECOVERY: Failed to refresh program data",
                    exc_info=True,
                )

        # Refresh sysvars if enabled
        if self._config_provider.config.enable_sysvar_scan:
            try:
                await self._hub_data_fetcher.fetch_sysvar_data(scheduled=False)
                _LOGGER.debug("CONNECTION_RECOVERY: Sysvar data refreshed")
            except Exception:
                _LOGGER.debug(  # i18n-log: ignore
                    "CONNECTION_RECOVERY: Failed to refresh sysvar data",
                    exc_info=True,
                )

    async def _refresh_interface_data(self, *, interface_id: str) -> None:
        """Refresh data for a specific interface after recovery."""
        try:
            client = self._client_provider.get_client(interface_id=interface_id)
            await self._reload_availability_state(interface_id=interface_id)
            await self._device_data_refresher.load_and_refresh_data_point_data(interface=client.interface)
            _LOGGER.debug("CONNECTION_RECOVERY: Data refresh completed for %s", interface_id)
        except Exception:
            _LOGGER.exception(  # i18n-log: ignore
                "CONNECTION_RECOVERY: Data refresh failed for %s",
                interface_id,
            )

    async def _reload_availability_state(self, *, interface_id: str) -> None:
        """
        Re-measure the availability of every device of an interface.

        The backend sends UN_REACH only on change, so a device that became
        reachable again while the connection was down is never announced. Doing
        this before the data load also matters for the load itself: the value
        cache refuses to read parameters of a device it considers unavailable.
        """
        await asyncio.gather(
            *(
                device.reload_availability_state()
                for device in self._coordinator_provider.device_registry.devices
                if device.interface_id == interface_id
            ),
            return_exceptions=True,
        )

    async def _stage_data_load(self, *, interface_id: str) -> bool:
        """Stage: Re-measure availability, load device and paramset data, then refresh hub data."""
        try:
            client = self._client_provider.get_client(interface_id=interface_id)
            interface = client.interface
            await self._reload_availability_state(interface_id=interface_id)
            await self._device_data_refresher.load_and_refresh_data_point_data(interface=interface)
        except Exception:
            _LOGGER.exception(  # i18n-log: ignore
                "CONNECTION_RECOVERY: Data load failed for %s",
                interface_id,
            )
            return False

        _LOGGER.info(  # i18n-log: ignore
            "CONNECTION_RECOVERY: Data load completed for %s",
            interface_id,
        )

        # Refresh hub data after successful reconnect
        # This ensures System Update, Programs, and Sysvars reflect CCU state
        # (e.g., after CCU performed firmware update during disconnect)
        if self._hub_data_fetcher is not None:
            await self._refresh_hub_data_after_recovery()

        return True

    async def _stage_reconnect(self, *, interface_id: str) -> bool:
        """Stage: Perform full client reconnection or creation."""
        # Try to get existing client
        try:
            client = self._client_provider.get_client(interface_id=interface_id)
        except Exception:  # noqa: BLE001 - client-lookup failure means startup-failure path; any exception selects the creation branch
            # Client doesn't exist (startup failure) - try to create just this client
            _LOGGER.info(  # i18n-log: ignore
                "CONNECTION_RECOVERY: Client %s doesn't exist, attempting to create",
                interface_id,
            )
            try:
                # Find the InterfaceConfig for this interface_id
                interface_config = None
                for config in self._config_provider.config.enabled_interface_configs:
                    if config.interface_id == interface_id:
                        interface_config = config
                        break

                if interface_config is None:
                    _LOGGER.warning(  # i18n-log: ignore
                        "CONNECTION_RECOVERY: No interface config found for %s",
                        interface_id,
                    )
                    return False

                # Call _create_client() directly to create just this one client
                # pylint: disable=protected-access
                if await self._coordinator_provider.client_coordinator._create_client(
                    interface_config=interface_config
                ):
                    # Verify the client was created
                    try:
                        if (
                            client := self._client_provider.get_client(interface_id=interface_id)
                        ) is not None and client.available:
                            _LOGGER.info(  # i18n-log: ignore
                                "CONNECTION_RECOVERY: Client %s created and available",
                                interface_id,
                            )
                            return True
                    except Exception:  # noqa: BLE001, S110 - post-create verification is best-effort; any failure falls through to retry
                        pass

                _LOGGER.warning(  # i18n-log: ignore
                    "CONNECTION_RECOVERY: Failed to create client for %s",
                    interface_id,
                )
            except Exception:
                _LOGGER.exception(  # i18n-log: ignore
                    "CONNECTION_RECOVERY: Exception creating client for %s",
                    interface_id,
                )
            return False
        else:
            # Client exists - perform reconnect
            try:
                await client.reconnect()
            except Exception:
                _LOGGER.exception(  # i18n-log: ignore
                    "CONNECTION_RECOVERY: Reconnect exception for %s",
                    interface_id,
                )
                return False

            if client.available:
                _LOGGER.info(  # i18n-log: ignore
                    "CONNECTION_RECOVERY: Reconnect succeeded for %s",
                    interface_id,
                )
                return True

            _LOGGER.warning(  # i18n-log: ignore
                "CONNECTION_RECOVERY: Reconnect failed for %s - client not available",
                interface_id,
            )
            return False

    async def _stage_rpc_check(self, *, interface_id: str) -> bool:
        """Stage: Check RPC service availability."""
        if await self._check_rpc_available(interface_id=interface_id):
            _LOGGER.info(  # i18n-log: ignore
                "CONNECTION_RECOVERY: RPC service available for %s",
                interface_id,
            )
            return True

        _LOGGER.warning(  # i18n-log: ignore
            "CONNECTION_RECOVERY: RPC service not available for %s",
            interface_id,
        )
        return False

    async def _stage_stability_check(self, *, interface_id: str) -> bool:
        """Stage: Confirm RPC stability after warmup."""
        if await self._check_rpc_available(interface_id=interface_id):
            _LOGGER.info(  # i18n-log: ignore
                "CONNECTION_RECOVERY: RPC service stable for %s",
                interface_id,
            )
            return True

        _LOGGER.warning(  # i18n-log: ignore
            "CONNECTION_RECOVERY: RPC unstable after warmup for %s",
            interface_id,
        )
        return False

    async def _stage_tcp_check(self, *, interface_id: str) -> bool:
        """Stage: Check TCP port availability."""
        timeout_config = self._config_provider.config.timeout_config
        config = self._config_provider.config
        host = config.host

        # Get the port to check
        # If port not found from client (e.g., startup failure - client doesn't exist),
        # try to get it from the interface configuration or check if JSON-RPC interface
        if (port := self._get_client_port(interface_id=interface_id)) is None:
            # First try: get from interface configuration
            for interface_config in config.enabled_interface_configs:
                if interface_config.interface_id == interface_id:
                    port = interface_config.port
                    # For JSON-RPC-only interfaces, use JSON-RPC port
                    if (
                        interface_config.interface
                        in INTERFACES_REQUIRING_JSON_RPC_CLIENT - INTERFACES_REQUIRING_XML_RPC
                    ):
                        port = get_json_rpc_default_port(tls=config.tls)
                        _LOGGER.debug(
                            "CONNECTION_RECOVERY: Using JSON-RPC port %d for %s",
                            port,
                            interface_id,
                        )
                    break

            # Second try: if port still not found, try getting client interface type
            # This handles cases where client exists but port wasn't in config
            if port is None:
                try:
                    client = self._client_provider.get_client(interface_id=interface_id)
                    if client.interface in INTERFACES_REQUIRING_JSON_RPC_CLIENT - INTERFACES_REQUIRING_XML_RPC:
                        port = get_json_rpc_default_port(tls=config.tls)
                        _LOGGER.debug(
                            "CONNECTION_RECOVERY: Using JSON-RPC port %d for %s",
                            port,
                            interface_id,
                        )
                except Exception:  # noqa: BLE001, S110 - port fallback is best-effort; any client-lookup failure means no port determinable
                    pass

            # Still no port found?
            if port is None:
                _LOGGER.warning(  # i18n-log: ignore
                    "CONNECTION_RECOVERY: No port configured for %s, skipping TCP check",
                    interface_id,
                )
                return False

        start_time = time.perf_counter()
        while (time.perf_counter() - start_time) < timeout_config.reconnect_tcp_check_timeout:
            if await self._check_tcp_port_available(host=host, port=port):
                _LOGGER.info(  # i18n-log: ignore
                    "CONNECTION_RECOVERY: TCP port available for %s (%s:%d)",
                    interface_id,
                    host,
                    port,
                )
                return True
            await asyncio.sleep(2.0)  # Check every 2 seconds

        _LOGGER.warning(  # i18n-log: ignore
            "CONNECTION_RECOVERY: TCP check timeout for %s",
            interface_id,
        )
        return False

    def _start_heartbeat_timer(self) -> None:
        """Start the heartbeat timer for FAILED state retries."""
        if self._heartbeat_task and not self._heartbeat_task.done():
            return  # Already running

        self._task_scheduler.create_task(
            target=self._heartbeat_loop,
            name="heartbeat_timer",
        )

    async def _start_recovery(self, *, interface_id: str) -> None:
        """Start recovery for a single interface."""
        if self._shutdown:
            return

        # Get or create recovery state
        if (state := self._recovery_states.get(interface_id)) is None:
            state = InterfaceRecoveryState(interface_id=interface_id)
            self._recovery_states[interface_id] = state

        # Check if max retries reached
        if not state.can_retry:
            _LOGGER.warning(  # i18n-log: ignore
                "CONNECTION_RECOVERY: Max retries (%d) reached for %s",
                MAX_RECOVERY_ATTEMPTS,
                interface_id,
            )
            await self._handle_max_retries_reached(interface_id=interface_id)
            return

        # Mark as active recovery
        self._active_recoveries.add(interface_id)
        state.start_recovery()

        # Transition central to RECOVERING
        self._transition_to_recovering()

        # Emit connection_state event to notify integration of connection issue
        # This ensures users see a repair notification immediately when recovery starts
        await self._event_bus.publish(
            event=SystemStatusChangedEvent(
                timestamp=datetime.now(),
                connection_state=(interface_id, False),
            )
        )

        # Clear JSON-RPC session to force re-authentication
        # This prevents auth errors from stale sessions during recovery
        # get_client raises for a client that was never created
        if self._client_provider.has_client(interface_id=interface_id):
            self._client_provider.get_client(interface_id=interface_id).clear_json_rpc_session()

        try:
            async with self._recovery_semaphore:
                success = await self._execute_recovery_stages(interface_id=interface_id)

            if success:
                await self._complete_recovery(interface_id=interface_id, state=state)
                # Remove from active recoveries BEFORE checking transition state
                # This ensures _transition_after_recovery() sees correct active_recoveries count
                self._active_recoveries.discard(interface_id)
                self._transition_after_recovery(recovered=True)
            else:
                state.record_failure()
                await self._emit_recovery_attempt(interface_id=interface_id, state=state, success=False)

                # Note: record_failure() above incremented attempt_count, may now exceed max
                if not state.can_retry:
                    await self._handle_max_retries_reached(  # type: ignore[unreachable]
                        interface_id=interface_id
                    )
                else:
                    # Schedule retry with backoff
                    delay = state.next_retry_delay
                    _LOGGER.info(  # i18n-log: ignore
                        "CONNECTION_RECOVERY: Scheduling retry for %s in %.1fs",
                        interface_id,
                        delay,
                    )
                    await asyncio.sleep(delay)
                    if not self._shutdown:
                        await self._start_recovery(interface_id=interface_id)

        finally:
            # Ensure cleanup on failure/exception (safe to call twice, discard is idempotent)
            self._active_recoveries.discard(interface_id)

    def _stop_heartbeat_timer(self) -> None:
        """Stop the heartbeat timer."""
        if self._heartbeat_task and not self._heartbeat_task.done():
            self._heartbeat_task.cancel()
            self._heartbeat_task = None

    def _subscribe_to_events(self) -> None:
        """Subscribe to connection-related events."""
        self._unsubscribers.append(
            self._event_bus.subscribe(
                event_type=CentralStateChangedEvent,
                event_key=None,
                handler=self._on_central_state_changed,
            )
        )
        self._unsubscribers.append(
            self._event_bus.subscribe(
                event_type=ConnectionLostEvent,
                event_key=None,
                handler=self._on_connection_lost,
            )
        )
        self._unsubscribers.append(
            self._event_bus.subscribe(
                event_type=CircuitBreakerTrippedEvent,
                event_key=None,
                handler=self._on_circuit_breaker_tripped,
            )
        )
        self._unsubscribers.append(
            self._event_bus.subscribe(
                event_type=CircuitBreakerStateChangedEvent,
                event_key=None,
                handler=self._on_circuit_breaker_state_changed,
            )
        )
        self._unsubscribers.append(
            self._event_bus.subscribe(
                event_type=HeartbeatTimerFiredEvent,
                event_key=None,
                handler=self._on_heartbeat_timer_fired,
            )
        )

    def _transition_after_recovery(self, *, recovered: bool, failed_interface_id: str | None = None) -> None:
        """
        Transition central state after a recovery has ended.

        Args:
            recovered: At least one interface was recovered
            failed_interface_id: Interface to report if the central is FAILED

        """
        # The last active recovery decides
        if self._active_recoveries:
            return

        if not self._failed_interfaces:
            self._transition_to_running()
            self._in_failed_state = False
            self._stop_heartbeat_timer()
        # Failed interfaces remain with the heartbeat
        elif recovered or self._has_connected_interface():
            self._transition_to_degraded(failed_count=len(self._failed_interfaces))
        else:
            self._transition_to_failed(interface_id=failed_interface_id or min(self._failed_interfaces))

    async def _transition_stage(self, *, interface_id: str, new_stage: RecoveryStage) -> None:
        """Transition to a new recovery stage and emit event."""
        if (state := self._recovery_states.get(interface_id)) is None:
            return

        if (old_stage := state.current_stage) == new_stage:
            return

        duration_ms = state.transition_to_stage(new_stage=new_stage)

        await self._event_bus.publish(
            event=RecoveryStageChangedEvent(
                timestamp=datetime.now(),
                interface_id=interface_id,
                old_stage=old_stage,
                new_stage=new_stage,
                duration_in_old_stage_ms=duration_ms,
                attempt_number=state.attempt_count + 1,
            )
        )

    def _transition_to_degraded(self, *, failed_count: int) -> None:
        """Transition central to DEGRADED state."""
        if self._state_machine is None:
            return

        if self._state_machine.can_transition_to(target=CentralState.DEGRADED):
            self._state_machine.transition_to(
                target=CentralState.DEGRADED,
                reason=f"Partial recovery: {failed_count} interface(s) still failed",
            )

    def _transition_to_failed(self, *, interface_id: str) -> None:
        """Transition central to FAILED state."""
        if self._state_machine is None:
            return

        if self._state_machine.can_transition_to(target=CentralState.FAILED):
            self._state_machine.transition_to(
                target=CentralState.FAILED,
                reason=f"Max retries reached for {interface_id}",
                failure_reason=FailureReason.UNKNOWN,
                failure_interface_id=interface_id,
            )

    def _transition_to_recovering(self) -> None:
        """Transition central to RECOVERING state."""
        if self._state_machine is None:
            return

        if self._state_machine.can_transition_to(target=CentralState.RECOVERING):
            self._state_machine.transition_to(
                target=CentralState.RECOVERING,
                reason="Connection recovery in progress",
            )

    def _transition_to_running(self) -> None:
        """Transition central to RUNNING state."""
        if self._state_machine is None:
            return

        if self._state_machine.can_transition_to(target=CentralState.RUNNING):
            self._state_machine.transition_to(
                target=CentralState.RUNNING,
                reason="All interfaces recovered successfully",
            )
