# SPDX-License-Identifier: MIT
# Copyright (c) 2021-2026
"""
Client coordinator for managing client lifecycle and operations.

This module provides centralized client management including creation,
initialization, connection management, and lifecycle operations.

The ClientCoordinator provides:
- Client creation and registration
- Client initialization and deinitialization
- Primary client selection
- Client lifecycle management (start/stop)
- Client availability checking
"""

import asyncio
from collections.abc import Set as AbstractSet
import logging
from typing import Final

from aiohomematic import client as hmcl, i18n
from aiohomematic.central.events.internal import HealthRecordedEvent
from aiohomematic.client._rpc_errors import exception_to_failure_reason
from aiohomematic.const import (
    PRIMARY_CLIENT_CANDIDATE_INTERFACES,
    STOP_SIGN_OFF_TIMEOUT,
    ClientState,
    FailureReason,
    Interface,
    ProxyInitState,
)
from aiohomematic.exceptions import AioHomematicException, AuthFailure, BaseHomematicException
from aiohomematic.interfaces import (
    CentralInfoProtocol,
    ClientCoordinationProtocol,
    ClientFactoryProtocol,
    ClientProtocol,
    ClientProviderProtocol,
    ConfigProviderProtocol,
    CoordinatorProviderProtocol,
    EventBusProviderProtocol,
    SystemInfoProviderProtocol,
)
from aiohomematic.interfaces.central import HealthTrackerProtocol
from aiohomematic.property_decorators import DelegatedProperty
from aiohomematic.support import extract_exc_args

_LOGGER: Final = logging.getLogger(__name__)


class ClientCoordinator(ClientCoordinationProtocol, ClientProviderProtocol):
    """Coordinator for client lifecycle and operations."""

    __slots__ = (
        "_central_info",
        "_client_factory",
        "_clients",
        "_clients_started",
        "_config_provider",
        "_coordinator_provider",
        "_event_bus_provider",
        "_finish_start_lock",
        "_finished_interface_ids",
        "_health_tracker",
        "_last_failure_interface_id",
        "_last_failure_reason",
        "_primary_client",
        "_system_info_provider",
        "_unsubscribe_health_record",
    )

    def __init__(
        self,
        *,
        client_factory: ClientFactoryProtocol,
        central_info: CentralInfoProtocol,
        config_provider: ConfigProviderProtocol,
        coordinator_provider: CoordinatorProviderProtocol,
        event_bus_provider: EventBusProviderProtocol,
        health_tracker: HealthTrackerProtocol,
        system_info_provider: SystemInfoProviderProtocol,
    ) -> None:
        """
        Initialize the client coordinator.

        Args:
        ----
            client_factory: Factory for creating client instances
            central_info: Provider for central system information
            config_provider: Provider for configuration access
            coordinator_provider: Provider for accessing other coordinators
            event_bus_provider: Provider for EventBus access
            health_tracker: Health tracker for client health monitoring
            system_info_provider: Provider for system information

        """
        self._client_factory: Final = client_factory
        self._central_info: Final = central_info
        self._config_provider: Final = config_provider
        self._coordinator_provider: Final = coordinator_provider
        self._event_bus_provider: Final = event_bus_provider
        self._health_tracker: Final = health_tracker
        self._system_info_provider: Final = system_info_provider

        # {interface_id, client}
        self._clients: Final[dict[str, ClientProtocol]] = {}
        self._clients_started: bool = False
        self._finish_start_lock: Final = asyncio.Lock()
        # Interfaces whose devices are built. The state of the client does not tell: a reconnect changes it, too.
        self._finished_interface_ids: Final[set[str]] = set()
        self._primary_client: ClientProtocol | None = None

        # Track last failure for propagation to central state machine
        self._last_failure_reason: FailureReason = FailureReason.NONE
        self._last_failure_interface_id: str | None = None

        # Subscribe to health record events from circuit breakers
        self._unsubscribe_health_record = self._event_bus_provider.event_bus.subscribe(
            event_type=HealthRecordedEvent,
            event_key=None,
            handler=self._on_health_record_event,
        )

    clients_started: Final = DelegatedProperty[bool](path="_clients_started")
    last_failure_interface_id: Final = DelegatedProperty[str | None](path="_last_failure_interface_id")
    last_failure_reason: Final = DelegatedProperty[FailureReason](path="_last_failure_reason")

    @property
    def all_clients_active(self) -> bool:
        """Check if all configured clients exist and are active."""
        count_client = len(self._clients)
        return count_client > 0 and count_client == len(self._config_provider.config.enabled_interface_configs)

    @property
    def available(self) -> bool:
        """
        Return if the backend is available.

        The hub data come from the primary client. Another interface that is down only concerns
        its own devices. Without a primary client all clients have to be available.
        """
        if (primary_client := self.primary_client) is not None:
            return primary_client.available
        return bool(self._clients) and all(client.available for client in self._clients.values())

    @property
    def clients(self) -> tuple[ClientProtocol, ...]:
        """Return all clients."""
        return tuple(self._clients.values())

    @property
    def has_clients(self) -> bool:
        """Check if any clients exist."""
        return len(self._clients) > 0

    @property
    def interface_ids(self) -> frozenset[str]:
        """Return all associated interface IDs."""
        return frozenset(self._clients)

    @property
    def interfaces(self) -> frozenset[Interface]:
        """Return all associated interfaces."""
        return frozenset(client.interface for client in self._clients.values())

    @property
    def is_alive(self) -> bool:
        """Return if all clients have alive callbacks."""
        return all(client.is_callback_alive() for client in self._clients.values())

    @property
    def missing_interface_ids(self) -> tuple[str, ...]:
        """Return the enabled interfaces whose start is not finished, e.g. because they could not be reached."""
        return tuple(
            config.interface_id
            for config in self._config_provider.config.enabled_interface_configs
            if config.interface_id not in self._clients or config.interface_id not in self._finished_interface_ids
        )

    @property
    def poll_clients(self) -> tuple[ClientProtocol, ...]:
        """Return clients that need to poll data."""
        return tuple(client for client in self._clients.values() if not client.capabilities.push_updates)

    @property
    def primary_client(self) -> ClientProtocol | None:
        """Return the primary client of the backend."""
        if self._primary_client is not None:
            return self._primary_client
        if client := self._get_primary_client():
            self._primary_client = client
        return self._primary_client

    async def finish_start(self) -> bool:
        """
        Do what has to follow the creation of a client.

        Called by the start, and again when an interface joins later or a former attempt got no
        answer: everything in here is either repeatable or skipped once it is done.

        Returns
        -------
            True if the existing clients are initialized, False if the backend did not answer

        """
        async with self._finish_start_lock:
            new_interface_ids = self._clients.keys() - self._finished_interface_ids
            if self._clients_started and not new_interface_ids:
                return True

            if primary_client := self.primary_client:
                self._health_tracker.set_primary_interface(interface=primary_client.interface)
                _LOGGER.debug(
                    "FINISH_START: Set primary interface to %s on health tracker",
                    primary_client.interface,
                )

            # Names and values, before the backend reports devices
            try:
                await self._coordinator_provider.cache_coordinator.load_all()
            except AuthFailure:
                raise
            except BaseHomematicException as bhexc:
                self._last_failure_reason = exception_to_failure_reason(exc=bhexc)
                _LOGGER.warning(  # i18n-log: ignore
                    "FINISH_START: No data from the backend of %s, trying again later: %s",
                    self._central_info.name,
                    extract_exc_args(exc=bhexc),
                )
                return False

            # Initialize clients (sets them to CONNECTED state)
            await self._init_clients(interface_ids=new_interface_ids)

            # Create devices from cache BEFORE hub init - required for sysvar-to-channel association
            await self._coordinator_provider.device_coordinator.check_and_create_devices_from_cache()

            # Enable cache expiration now that device creation is complete.
            # During device creation, cache expiration was disabled to prevent getValue
            # calls when device creation takes longer than MAX_CACHE_AGE (15 seconds).
            self._coordinator_provider.cache_coordinator.set_data_cache_initialization_complete()

            # Initialize hub (requires connected clients and devices to fetch programs/sysvars)
            await self._coordinator_provider.hub_coordinator.init_hub()

            self._finished_interface_ids.update(new_interface_ids & self._clients.keys())
            self._clients_started = True
            return True

    def get_client(self, *, interface_id: str | None = None, interface: Interface | None = None) -> ClientProtocol:
        """
        Return a client by interface_id or interface.

        Args:
        ----
            interface_id: Interface identifier (e.g., "ccu-main-BidCos-RF")
            interface: Interface type (e.g., Interface.BIDCOS_RF)

        Returns:
        -------
            Client instance

        Raises:
        ------
            AioHomematicException: If neither parameter is provided or client not found

        """
        if interface_id is None and interface is None:
            raise AioHomematicException(
                i18n.tr(
                    key="exception.central.get_client.no_parameter",
                    name=self._central_info.name,
                )
            )

        # If interface_id is provided, use it directly
        if interface_id is not None:
            if not self.has_client(interface_id=interface_id):
                raise AioHomematicException(
                    i18n.tr(
                        key="exception.central.get_client.interface_missing",
                        interface_id=interface_id,
                        name=self._central_info.name,
                    )
                )
            return self._clients[interface_id]

        # If interface is provided, find client by interface type
        for client in self._clients.values():
            if client.interface == interface:
                return client

        raise AioHomematicException(
            i18n.tr(
                key="exception.central.get_client.interface_type_missing",
                interface=interface,
                name=self._central_info.name,
            )
        )

    def has_client(self, *, interface_id: str) -> bool:
        """
        Check if client exists.

        Args:
        ----
            interface_id: Interface identifier

        Returns:
        -------
            True if client exists, False otherwise

        """
        return interface_id in self._clients

    async def restart_clients(self) -> None:
        """Restart all clients."""
        _LOGGER.debug("RESTART_CLIENTS: Restarting clients for %s", self._central_info.name)
        await self.stop_clients()
        if await self.start_clients():
            _LOGGER.info(
                i18n.tr(
                    key="log.central.restart_clients.restarted",
                    name=self._central_info.name,
                )
            )

    async def start_client(self, *, interface_id: str) -> bool:
        """
        Start the client of an interface that could not be reached before.

        Returns
        -------
            True if the client exists and is available

        """
        if interface_id not in self._clients:
            interface_config = next(
                (
                    config
                    for config in self._config_provider.config.enabled_interface_configs
                    if config.interface_id == interface_id
                ),
                None,
            )
            if interface_config is None or not await self._create_client(interface_config=interface_config):
                return False
        await self.finish_start()
        return (client := self._clients.get(interface_id)) is not None and client.available

    async def start_clients(self) -> bool:
        """
        Start the clients of all interfaces that can be reached.

        An interface that cannot be reached does not keep the others from working. It is left to
        the connection recovery, which calls start_client.

        Returns
        -------
            True if clients were started, False otherwise

        """
        # Clear previous failure info before attempting to start
        self._last_failure_reason = FailureReason.NONE
        self._last_failure_interface_id = None

        if not await self._create_clients():
            return False
        return await self.finish_start()

    async def stop_clients(self, *, sign_off: bool = True) -> None:
        """
        Stop all clients.

        The backend gets a limited time to confirm the de-initialization. What belongs to this
        process is released in any case.

        Args:
        ----
            sign_off: False to only release what belongs to this process

        """
        _LOGGER.debug("STOP_CLIENTS: Stopping clients for %s", self._central_info.name)

        # Unsubscribe from health record events
        self._unsubscribe_health_record()
        _LOGGER.debug("STOP_CLIENTS: Unsubscribed from health record events")

        try:
            if sign_off:
                async with asyncio.timeout(STOP_SIGN_OFF_TIMEOUT):
                    await self._de_init_clients()
        except TimeoutError:
            _LOGGER.warning(  # i18n-log: ignore
                "STOP_CLIENTS: No answer to the de-initialization from the backend of %s", self._central_info.name
            )
        finally:
            clients = tuple(self._clients.values())
            # Unregister clients from health tracker before stopping
            for client in clients:
                self._health_tracker.unregister_client(interface_id=client.interface_id)
                _LOGGER.debug("STOP_CLIENTS: Unregistered client %s from health tracker", client.interface_id)

            results = await asyncio.gather(*(client.stop() for client in clients), return_exceptions=True)
            for client, result in zip(clients, results, strict=True):
                if isinstance(result, Exception):
                    _LOGGER.error(  # i18n-log: ignore
                        "STOP_CLIENTS: Stopping %s failed: %s", client.interface_id, extract_exc_args(exc=result)
                    )

            _LOGGER.debug("STOP_CLIENTS: Clearing existing clients.")
            self._clients.clear()
            self._finished_interface_ids.clear()
            self._clients_started = False
            self._primary_client = None

    def _calculate_startup_retry_delay(self, *, attempt: int) -> float:
        """
        Calculate exponential backoff delay for startup retry attempts.

        Args:
        ----
            attempt: Current attempt number (1-indexed)

        Returns:
        -------
            Delay in seconds, capped at startup_max_init_retry_delay

        """
        timeout_config = self._config_provider.config.timeout_config
        delay = timeout_config.startup_init_retry_delay * (timeout_config.reconnect_backoff_factor ** (attempt - 1))
        return min(delay, timeout_config.startup_max_init_retry_delay)

    async def _create_client(self, *, interface_config: hmcl.InterfaceConfig) -> bool:
        """
        Create a single client with retry logic for startup resilience.

        This method implements a 3-stage defensive validation approach:
        1. TCP Pre-Flight Check (first attempt only): Wait for port availability
        2. Client Creation & RPC Validation: Create client and verify backend communication
        3. Retry with Exponential Backoff: Retry on transient errors before failing

        Args:
        ----
            interface_config: Interface configuration

        Returns:
        -------
            True if client was created successfully, False otherwise

        """
        timeout_config = self._config_provider.config.timeout_config
        max_attempts = timeout_config.startup_max_init_attempts

        for attempt in range(1, max_attempts + 1):
            try:
                # Stage 1: TCP Pre-Flight Check (first attempt only)
                # Skip for JSON-RPC-only interfaces (CUxD, CCU-Jack) which have port=None
                if attempt == 1 and interface_config.port:
                    tcp_ready = await self._wait_for_tcp_ready(
                        host=self._config_provider.config.host,
                        port=interface_config.port,
                        max_wait_seconds=timeout_config.reconnect_tcp_check_timeout,
                        check_interval=timeout_config.reconnect_tcp_check_interval,
                    )
                    if not tcp_ready:
                        _LOGGER.warning(
                            i18n.tr(
                                key="log.central.startup.tcp_not_ready",
                                interface_id=interface_config.interface_id,
                            )
                        )
                        # Don't retry if TCP never becomes available
                        self._last_failure_reason = FailureReason.NETWORK
                        self._last_failure_interface_id = interface_config.interface_id
                        return False

                # Stage 2: Client Creation & RPC Validation
                if client := await self._client_factory.create_client_instance(
                    interface_config=interface_config,
                ):
                    _LOGGER.debug(
                        "CREATE_CLIENT: Adding client %s to %s (attempt %d/%d)",
                        client.interface_id,
                        self._central_info.name,
                        attempt,
                        max_attempts,
                    )
                    self._clients[client.interface_id] = client

                    # Register client with health tracker
                    self._health_tracker.register_client(
                        interface_id=client.interface_id,
                        interface=client.interface,
                    )
                    _LOGGER.debug(
                        "CREATE_CLIENT: Registered client %s with health tracker",
                        client.interface_id,
                    )
                    return True

            except AuthFailure as auth_exc:
                # Stage 3: Retry with Exponential Backoff
                if attempt < max_attempts:
                    retry_delay = self._calculate_startup_retry_delay(attempt=attempt)
                    _LOGGER.warning(
                        i18n.tr(
                            key="log.central.startup.auth_retry",
                            interface_id=interface_config.interface_id,
                            attempt=attempt,
                            max_attempts=max_attempts,
                            delay=retry_delay,
                            reason=extract_exc_args(exc=auth_exc),
                        )
                    )
                    await asyncio.sleep(retry_delay)
                    continue

                # Last attempt exhausted - true auth error
                _LOGGER.error(
                    i18n.tr(
                        key="log.central.startup.auth_failed",
                        interface_id=interface_config.interface_id,
                        max_attempts=max_attempts,
                        reason=extract_exc_args(exc=auth_exc),
                    )
                )
                self._last_failure_reason = FailureReason.AUTH
                self._last_failure_interface_id = interface_config.interface_id
                return False

            except BaseHomematicException as bhexc:  # pragma: no cover
                # Non-auth errors: fail immediately without retry
                self._last_failure_reason = exception_to_failure_reason(exc=bhexc)
                self._last_failure_interface_id = interface_config.interface_id
                _LOGGER.error(
                    i18n.tr(
                        key="log.central.create_client.no_connection",
                        interface_id=interface_config.interface_id,
                        reason=extract_exc_args(exc=bhexc),
                    )
                )
                return False

        return False

    async def _create_clients(self) -> bool:
        """
        Create all configured clients.

        Returns
        -------
            True if at least one client was created, False otherwise

        """
        if len(self._clients) > 0:
            _LOGGER.error(
                i18n.tr(
                    key="log.central.create_clients.already_created",
                    name=self._central_info.name,
                )
            )
            return False

        if len(self._config_provider.config.enabled_interface_configs) == 0:
            _LOGGER.error(
                i18n.tr(
                    key="log.central.create_clients.no_interfaces",
                    name=self._central_info.name,
                )
            )
            return False

        # Pre-flight check: Verify JSON-RPC port is available (CCU uses JSON-RPC for hub operations)
        # This check happens once before creating any client
        if (json_port := self._config_provider.config.json_port) and json_port > 0:
            timeout_config = self._config_provider.config.timeout_config
            json_port_ready = await self._wait_for_tcp_ready(
                host=self._config_provider.config.host,
                port=json_port,
                max_wait_seconds=timeout_config.reconnect_tcp_check_timeout,
                check_interval=timeout_config.reconnect_tcp_check_interval,
            )
            if not json_port_ready:
                _LOGGER.warning(
                    i18n.tr(
                        key="log.central.startup.json_port_not_ready",
                        host=self._config_provider.config.host,
                        port=json_port,
                    )
                )
                self._last_failure_reason = FailureReason.NETWORK
                return False

        # Create primary clients first
        for interface_config in self._config_provider.config.enabled_interface_configs:
            if interface_config.interface in PRIMARY_CLIENT_CANDIDATE_INTERFACES:
                await self._create_client(interface_config=interface_config)

        # Create secondary clients in parallel (each interface is independent)
        secondary_configs: list[hmcl.InterfaceConfig] = []
        for interface_config in self._config_provider.config.enabled_interface_configs:
            if interface_config.interface not in PRIMARY_CLIENT_CANDIDATE_INTERFACES:
                if (
                    self.primary_client is not None
                    and (available_interfaces := self.primary_client.system_information.available_interfaces)
                    and interface_config.interface not in available_interfaces
                ):
                    _LOGGER.error(
                        i18n.tr(
                            key="log.central.create_clients.interface_not_available",
                            interface=interface_config.interface,
                            name=self._central_info.name,
                        )
                    )
                    interface_config.disable()
                    continue
                secondary_configs.append(interface_config)

        await asyncio.gather(*(self._create_client(interface_config=ic) for ic in secondary_configs))

        if not self.all_clients_active:
            _LOGGER.warning(
                i18n.tr(
                    key="log.central.create_clients.created_count_failed",
                    created=len(self._clients),
                    total=len(self._config_provider.config.enabled_interface_configs),
                )
            )
            if not self._clients:
                return False

        if self.primary_client is None:
            _LOGGER.warning(
                i18n.tr(
                    key="log.central.create_clients.no_primary_identified",
                    name=self._central_info.name,
                )
            )
            return True

        _LOGGER.debug("CREATE_CLIENTS successful for %s", self._central_info.name)
        return True

    async def _de_init_clients(self) -> None:
        """De-initialize all clients."""

        async def _deinit_single_client(name: str, client: ClientProtocol) -> None:
            if await client.deinit_proxy():
                _LOGGER.debug("DE_INIT_CLIENTS: Proxy de-initialized: %s", name)

        clients = tuple(self._clients.items())
        results = await asyncio.gather(
            *(_deinit_single_client(name=name, client=client) for name, client in clients), return_exceptions=True
        )
        for (name, _), result in zip(clients, results, strict=True):
            if isinstance(result, Exception):
                _LOGGER.error(  # i18n-log: ignore
                    "DE_INIT_CLIENTS: De-initializing %s failed: %s", name, extract_exc_args(exc=result)
                )

    def _get_primary_client(self) -> ClientProtocol | None:
        """
        Get the primary client.

        Only candidate interfaces qualify. A JSON-only client (CUxD, CCU-Jack) carries a
        dummy serial and must never stand in for the primary client, e.g. while the CCU
        is still booting and only JSON-RPC answers (#3462).

        Returns
        -------
            Primary client or None if no candidate client exists

        """
        candidates = [
            client for client in self._clients.values() if client.interface in PRIMARY_CLIENT_CANDIDATE_INTERFACES
        ]
        for client in candidates:
            if client.available:
                return client
        return candidates[0] if candidates else None

    async def _init_clients(self, *, interface_ids: AbstractSet[str]) -> None:
        """Initialize the clients of these interfaces."""
        # First pass: remove unavailable interfaces (must be sequential - modifies dict).
        # Only the primary client knows the interfaces. Without it the list is empty, which says nothing
        # about the others. They are checked when it joins, so this pass concerns all clients.
        available_interfaces = self._system_info_provider.system_information.available_interfaces
        for client in self.clients if available_interfaces else ():
            if client.interface not in available_interfaces:
                _LOGGER.debug(
                    "INIT_CLIENTS failed: Interface: %s is not available for the backend %s",
                    client.interface,
                    self._central_info.name,
                )
                del self._clients[client.interface_id]
                # Nothing to wait for, as opposed to an interface that cannot be reached
                for interface_config in self._config_provider.config.enabled_interface_configs:
                    if interface_config.interface_id == client.interface_id:
                        interface_config.disable()
                self._health_tracker.unregister_client(interface_id=client.interface_id)
                await client.stop()
        # A client that a reconnect has connected in the meantime is registered already
        clients = tuple(
            client
            for client in self._clients.values()
            if client.interface_id in interface_ids and client.state == ClientState.INITIALIZED
        )

        # Second pass: drop registrations a previous process left behind. All interfaces use the
        # same callback URL, so this ends before the first of them registers.
        await asyncio.gather(*(client.release_callback_url() for client in clients))

        # Third pass: initialize proxies in parallel (each interface is independent)
        async def _init_single_client(client: ClientProtocol) -> None:
            if await client.init_proxy() == ProxyInitState.INIT_SUCCESS:
                _LOGGER.debug(
                    "INIT_CLIENTS: client %s initialized for %s", client.interface_id, self._central_info.name
                )

        await asyncio.gather(*(_init_single_client(client=client) for client in clients))

    def _on_health_record_event(self, *, event: HealthRecordedEvent) -> None:
        """
        Handle health record events from circuit breakers.

        Args:
        ----
            event: Health record event with interface_id and success status

        """
        if event.success:
            self._health_tracker.record_successful_request(interface_id=event.interface_id)
        else:
            self._health_tracker.record_failed_request(interface_id=event.interface_id)

    async def _wait_for_tcp_ready(
        self,
        *,
        host: str,
        port: int,
        max_wait_seconds: float,
        check_interval: float,
    ) -> bool:
        """
        Wait for TCP port to become available during startup.

        Args:
        ----
            host: Host to check
            port: Port to check
            max_wait_seconds: Maximum time to wait (from TimeoutConfig.reconnect_tcp_check_timeout)
            check_interval: Interval between checks (from TimeoutConfig.reconnect_tcp_check_interval)

        Returns:
        -------
            True if port is available, False if timeout exceeded

        """
        start_time = asyncio.get_event_loop().time()
        attempt = 0

        while (asyncio.get_event_loop().time() - start_time) < max_wait_seconds:
            attempt += 1
            try:
                # Attempt TCP connection
                _, writer = await asyncio.wait_for(
                    asyncio.open_connection(host, port),
                    timeout=check_interval,
                )
                writer.close()
                await writer.wait_closed()

            except (OSError, TimeoutError) as exc:
                _LOGGER.debug(
                    i18n.tr(
                        key="log.central.startup.tcp_check_failed",
                        host=host,
                        port=port,
                        attempt=attempt,
                        reason=str(exc),
                    )
                )
                await asyncio.sleep(check_interval)
            else:
                _LOGGER.debug(
                    i18n.tr(
                        key="log.central.startup.tcp_ready",
                        host=host,
                        port=port,
                        attempt=attempt,
                    )
                )
                return True

        _LOGGER.warning(
            i18n.tr(
                key="log.central.startup.tcp_timeout",
                host=host,
                port=port,
                timeout=max_wait_seconds,
            )
        )
        return False
