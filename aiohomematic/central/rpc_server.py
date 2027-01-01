# SPDX-License-Identifier: MIT
# Copyright (c) 2021-2026
"""
Async XML-RPC server module.

Provides an asyncio-native XML-RPC server using aiohttp for
receiving callbacks from the Homematic backend.

This is the standard XML-RPC server implementation (see ADR 0012).
"""

import asyncio
from collections import Counter
import contextlib
from functools import partial
import logging
import re
import time
from typing import TYPE_CHECKING, Any, Final, Self, cast
from weakref import WeakValueDictionary
from xml.parsers.expat import ExpatError
import xmlrpc.client

from aiohttp import web

from aiohomematic import client as hmcl, compat, i18n
from aiohomematic.const import (
    ADDRESS_SEPARATOR,
    IP_ANY_V4,
    MAX_RPC_BACKGROUND_TASKS,
    MAX_RPC_DEVICE_TASKS,
    MAX_RPC_MULTICALL_CALLS,
    MAX_RPC_NEW_DEVICES_TASKS,
    MAX_RPC_PARALLEL_DEVICE_TASKS,
    PORT_ANY,
    STOP_STEP_TIMEOUT,
    Parameter,
    SystemEventType,
    UpdateDeviceHint,
)
from aiohomematic.interfaces.central import RpcServerCentralProtocol
from aiohomematic.metrics import MetricKeys, emit_counter, emit_gauge, emit_latency
from aiohomematic.property_decorators import DelegatedProperty
from aiohomematic.schemas import normalize_device_description
from aiohomematic.support.address import get_device_address

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Coroutine

    from aiohomematic.central.events import EventBus

_LOGGER: Final = logging.getLogger(__name__)

# Text of a peer in a log line or fault is cut to this length
_PEER_TEXT_LIMIT: Final = 64
# Conditions a peer can cause are logged once per interval (seconds)
_PEER_LOG_INTERVAL: Final = 60.0
# Larger bodies are parsed in the executor
_MAX_INLINE_PARSE_SIZE: Final = 256 * 1024
# Time a peer has to send the body of a request (seconds)
_BODY_TIMEOUT: Final = 30.0
# Idle time of a connection. The backend sends at least a PONG every 15 seconds.
_KEEPALIVE_TIMEOUT: Final = 75.0
# Requests in progress. An interface process of a CCU uses up to three connections (measured in go-hmrpc).
_MAX_REQUESTS: Final = 256
_MAX_REQUESTS_PER_PEER: Final = 64

# The callback interface. rfd and hs485d ask with system.listMethods whether replaceDevice is part of it.
_CALLBACK_METHODS: Final = (
    "deleteDevices",
    "error",
    "event",
    "listDevices",
    "newDevices",
    "readdedDevice",
    "replaceDevice",
    "updateDevice",
)
_METHODS_WITHOUT_MULTICALL: Final = frozenset({"listDevices"})

# Address of a device or channel. rfd puts a "*" in front of the address of a team.
_ADDRESS_PATTERN: Final = re.compile(r"\*?[0-9A-Za-z_.-]{1,64}(?::[0-9]{1,5})?")

# Type alias for async method handlers
type AsyncMethodHandler = Callable[..., Awaitable[Any]]


class XmlRpcProtocolError(Exception):
    """Exception for XML-RPC protocol errors."""


class _RateLimitedLogger:
    """
    Log conditions that any peer can cause as often as it likes.

    The first message of a kind within the interval is logged with its level, further
    ones on DEBUG.
    """

    __slots__ = ("_last_logged",)

    def __init__(self) -> None:
        """Initialize the logger."""
        self._last_logged: Final[dict[str, float]] = {}

    def log(self, *, kind: str, message: str, level: int = logging.WARNING) -> None:
        """Log the message. The kind must come from the code, not from the peer."""
        now = time.monotonic()
        if (last := self._last_logged.get(kind)) is not None and now - last < _PEER_LOG_INTERVAL:
            _LOGGER.debug("%s", message)
            return
        self._last_logged[kind] = now
        _LOGGER.log(level, "%s", message)


def _peer_text(*, value: Any, limit: int = _PEER_TEXT_LIMIT) -> str:
    """Return text sent by a peer in a form that fits into one line of a log or fault."""
    text = str(value)
    shown = repr(text[:limit])
    return f"{shown}..." if len(text) > limit else shown


def _refuse_doctype(*args: Any) -> None:  # kwonly: disable
    """Refuse a document type declaration (expat handler)."""
    raise XmlRpcProtocolError(i18n.tr(key="exception.central.rpc_server.invalid_xml", error="DOCTYPE"))


def _parse_request(*, xml_data: bytes) -> tuple[tuple[Any, ...], str | None]:
    """Parse an XML-RPC request like xmlrpc.client.loads(), without document type declarations."""
    parser, unmarshaller = xmlrpc.client.getparser(use_builtin_types=True)
    parser._parser.StartDoctypeDeclHandler = _refuse_doctype  # type: ignore[attr-defined]  # pylint: disable=protected-access
    try:
        parser.feed(xml_data)
        parser.close()
        return cast(tuple[Any, ...], unmarshaller.close()), unmarshaller.getmethodname()
    except XmlRpcProtocolError:
        raise
    except ExpatError as err:
        raise XmlRpcProtocolError(i18n.tr(key="exception.central.rpc_server.invalid_xml", error=err)) from err
    except Exception as err:
        raise XmlRpcProtocolError(
            i18n.tr(key="exception.central.rpc_server.parse_error", error=_peer_text(value=err))
        ) from err


class AsyncXmlRpcDispatcher:
    """
    Dispatcher for async XML-RPC method calls.

    Parses XML-RPC requests and dispatches to registered async handlers.
    Uses stdlib xmlrpc.client for parsing (no external dependencies).
    """

    def __init__(self) -> None:
        """Initialize the dispatcher."""
        self._methods: Final[dict[str, AsyncMethodHandler]] = {}
        self._peer_logger: Final = _RateLimitedLogger()

    async def dispatch(self, *, xml_data: bytes) -> bytes:
        """
        Parse XML-RPC request and dispatch to handler.

        Args:
            xml_data: Raw XML-RPC request body

        Returns:
            XML-RPC response as bytes

        """
        if len(xml_data) > _MAX_INLINE_PARSE_SIZE:
            params, method_name = await asyncio.to_thread(_parse_request, xml_data=xml_data)
        else:
            params, method_name = _parse_request(xml_data=xml_data)

        _LOGGER.debug("XML-RPC dispatch: method=%s, %i params", _peer_text(value=method_name), len(params))

        try:
            # XML-RPC requires a tuple for response
            # Homematic expects acknowledgment (True) for None results
            if (result := await self._get_method(name=method_name)(*params)) is None:
                result = True

            return xmlrpc.client.dumps(
                (result,),
                methodresponse=True,
                allow_none=True,
            ).encode("utf-8")
        except Exception as err:  # noqa: BLE001 - any handler failure is answered with an XML-RPC fault
            return xmlrpc.client.dumps(self._to_fault(method_name=method_name, err=err), allow_none=True).encode(
                "utf-8"
            )

    def register_introspection_functions(self) -> None:
        """Register the system methods the backend calls."""
        self._methods["system.listMethods"] = self._system_list_methods
        self._methods["system.multicall"] = self._system_multicall

    def register_methods(self, *, instance: object, names: tuple[str, ...]) -> None:
        """
        Register the named methods of an instance.

        camelCase methods are registered as-is (required by Homematic protocol).
        """
        for name in names:
            self._methods[name] = getattr(instance, name)

    def _get_method(self, *, name: Any) -> AsyncMethodHandler:
        """Return the handler of a method."""
        if isinstance(name, str) and (method := self._methods.get(name)):
            return method
        raise xmlrpc.client.Fault(faultCode=-32601, faultString=f"Method not found: {_peer_text(value=name)}")

    async def _system_list_methods(
        self,
        interface_id: str | None = None,
        /,
    ) -> list[str]:
        """Return list of available methods."""
        return sorted(self._methods.keys())

    async def _system_multicall(
        self,
        calls: list[dict[str, Any]],
        /,
    ) -> list[Any]:
        """
        Execute multiple method calls in a single request.

        This is the standard XML-RPC multicall method used by the Homematic
        backend to batch multiple event notifications together. Calls that answer
        with more than an acknowledgment are not part of a batch.

        Args:
            calls: List of dicts with 'methodName' and 'params' keys

        Returns:
            List of results (each wrapped in a list) or fault dicts.

        """
        if not isinstance(calls, list) or len(calls) > MAX_RPC_MULTICALL_CALLS:
            raise xmlrpc.client.Fault(
                faultCode=-32602, faultString=f"system.multicall: a list of at most {MAX_RPC_MULTICALL_CALLS} calls"
            )
        results: list[Any] = []
        for call in calls:
            method_name = call.get("methodName", "") if isinstance(call, dict) else ""
            try:
                handler = self._get_method(name=method_name)
                if method_name.startswith("system.") or method_name in _METHODS_WITHOUT_MULTICALL:
                    raise xmlrpc.client.Fault(
                        faultCode=-32601, faultString=f"Method not available in system.multicall: {method_name}"
                    )
                result = await handler(*call.get("params", []))
                # XML-RPC multicall wraps each result in a list
                results.append([result if result is not None else True])
            except Exception as err:  # noqa: BLE001 - multicall must convert any handler failure to XML-RPC fault
                fault = self._to_fault(method_name=method_name, err=err)
                results.append({"faultCode": fault.faultCode, "faultString": fault.faultString})

        return results

    def _to_fault(self, *, method_name: Any, err: Exception) -> xmlrpc.client.Fault:
        """Return the fault for the failure of a method and log it."""
        if isinstance(err, xmlrpc.client.Fault):
            return err
        self._peer_logger.log(
            kind="method_failed",
            message=i18n.tr(
                key="log.central.rpc_server.method_failed",
                method_name=_peer_text(value=method_name),
                error=f"{type(err).__name__}: {_peer_text(value=err)}",
            ),
            level=logging.ERROR,
        )
        _LOGGER.debug("XML-RPC method failed", exc_info=err)
        return xmlrpc.client.Fault(faultCode=-32603, faultString=_peer_text(value=err, limit=200))


class _DeviceTaskQueue:
    """
    Run the device callbacks of one interface.

    They are answered at once and carried out afterwards. Each of them makes the library
    call the backend, so only a few run at the same time. Of equal ones, one runs and one
    waits; further ones are covered by the waiting one. Events do not pass through here: whatever is waiting does not hold them up.
    """

    __slots__ = ("_locks", "_new_devices", "_semaphore", "_tasks", "_waiting")

    def __init__(self) -> None:
        """Initialize the queue."""
        self._semaphore: Final = asyncio.Semaphore(MAX_RPC_PARALLEL_DEVICE_TASKS)
        self._locks: Final[WeakValueDictionary[tuple[Any, ...], asyncio.Lock]] = WeakValueDictionary()
        self._tasks: Final[set[asyncio.Task[None]]] = set()
        self._new_devices: Final[set[asyncio.Task[None]]] = set()
        self._waiting: Final[set[tuple[Any, ...]]] = set()

    @property
    def tasks(self) -> frozenset[asyncio.Task[None]]:
        """Return the tasks that wait or run."""
        return frozenset(self._tasks)

    def is_waiting(self, *, key: tuple[Any, ...]) -> bool:
        """Return if an equal call has not started yet."""
        return key in self._waiting

    def start(
        self, *, key: tuple[Any, ...] | None, target: Callable[[], Coroutine[Any, Any, None]], name: str
    ) -> asyncio.Task[None] | None:
        """Start a call. Without a key it carries new devices. Return None if the limit is reached."""
        if len(self._tasks) >= MAX_RPC_DEVICE_TASKS or (
            key is None and len(self._new_devices) >= MAX_RPC_NEW_DEVICES_TASKS
        ):
            return None
        # The tasks of a key keep its lock alive
        lock = asyncio.Lock()
        if key is not None:
            lock = self._locks.setdefault(key, lock)
            self._waiting.add(key)

        async def _run() -> None:
            """Run the call when it is its turn."""
            async with lock, self._semaphore:
                if key is not None:
                    self._waiting.discard(key)
                await target()

        task: asyncio.Task[None] = asyncio.create_task(_run(), name=name)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        if key is None:
            self._new_devices.add(task)
            task.add_done_callback(self._new_devices.discard)
        else:
            # A cancelled task may not have come to its turn
            task.add_done_callback(lambda _: self._waiting.discard(key) if task.cancelled() else None)
        return task


# pylint: disable=invalid-name
class AsyncRPCFunctions:
    """
    Async implementation of RPC callback functions.

    Method names use camelCase as required by Homematic XML-RPC protocol. The first
    parameter is the callback id the library gave the backend in ``init()``. It is
    translated here; everything behind this class works with the interface id.
    """

    # Disable kw-only linter for protocol compatibility
    __kwonly_check__ = False

    def __init__(self, *, rpc_server: AsyncXmlRpcServer) -> None:
        """Initialize AsyncRPCFunctions."""
        self._rpc_server: Final = rpc_server
        # Store task references to prevent garbage collection (RUF006)
        self._background_tasks: Final[set[asyncio.Task[None]]] = set()
        self._device_task_queues: Final[dict[str, _DeviceTaskQueue]] = {}
        self._peer_logger: Final = _RateLimitedLogger()

    @property
    def active_tasks_count(self) -> int:
        """Return the number of active background tasks."""
        return len(self._background_tasks) + sum(len(queue.tasks) for queue in self._device_task_queues.values())

    async def cancel_background_tasks(self) -> None:
        """Cancel all background tasks and wait for them to complete."""
        queued = (queue.tasks for queue in self._device_task_queues.values())
        if not (tasks := self._background_tasks.union(*queued)):
            return

        _LOGGER.debug("Cancelling %d background tasks", len(tasks))

        for task in tasks:
            task.cancel()

        # Wait for all tasks to complete (with timeout)
        await asyncio.wait(tasks, timeout=5.0)

    async def deleteDevices(
        self,
        callback_id: str,
        addresses: list[str],
        /,
    ) -> None:
        """Delete devices sent from the backend."""
        if (resolved := self._resolve(callback_id=callback_id)) is None:
            return
        entry, interface_id = resolved
        if valid := self._get_valid_addresses(method="deleteDevices", interface_id=interface_id, addresses=addresses):
            self._start_device_task(
                interface_id=interface_id,
                key=("deleteDevices", valid),
                target=partial(
                    entry.central.device_coordinator.delete_devices, interface_id=interface_id, addresses=valid
                ),
            )

    async def error(
        self,
        callback_id: str,
        error_code: str,
        msg: str,
        /,
    ) -> None:
        """Handle error notification from backend."""
        if (resolved := self._resolve(callback_id=callback_id)) is None:
            return
        _, interface_id = resolved
        self._peer_logger.log(
            kind=f"error-{interface_id}",
            message=i18n.tr(
                key="log.central.rpc_server.error",
                interface_id=interface_id,
                error_code=_peer_text(value=error_code),
                msg=_peer_text(value=msg, limit=200),
            ),
            level=logging.ERROR,
        )
        self._publish_system_event(interface_id=interface_id, system_event=SystemEventType.ERROR)

    async def event(
        self,
        callback_id: str,
        channel_address: str,
        parameter: str,
        value: Any,
        /,
    ) -> None:
        """Handle data point event from backend."""
        if (resolved := self._resolve(callback_id=callback_id)) is None:
            return
        entry, interface_id = resolved
        if parameter == Parameter.PONG and isinstance(value, str):
            # The value is the id given to ping()
            caller_id, separator, token = value.partition("#")
            if separator and caller_id == callback_id:
                value = f"{interface_id}#{token}"
        # Fire-and-forget: schedule task and return immediately
        self._create_background_task(
            partial(
                entry.central.event_coordinator.data_point_event,
                interface_id=interface_id,
                channel_address=channel_address,
                parameter=parameter,
                value=value,
            ),
            name=f"event-{interface_id}-{_peer_text(value=channel_address)}-{_peer_text(value=parameter)}",
        )

    async def listDevices(
        self,
        callback_id: str,
        /,
    ) -> list[dict[str, Any]]:
        """Return existing devices to the backend."""
        # No normalization needed here - data is already normalized in cache
        if (resolved := self._resolve(callback_id=callback_id)) is None:
            return []
        entry, interface_id = resolved
        return [
            dict(device_description)
            for device_description in entry.central.device_coordinator.list_devices(interface_id=interface_id)
        ]

    async def newDevices(
        self,
        callback_id: str,
        device_descriptions: list[dict[str, Any]],
        /,
    ) -> None:
        """Handle new devices from backend (normalized)."""
        if (resolved := self._resolve(callback_id=callback_id)) is None:
            return
        entry, interface_id = resolved
        valid = set(
            self._get_valid_addresses(
                method="newDevices",
                interface_id=interface_id,
                addresses=[desc.get("ADDRESS") for desc in device_descriptions],
            )
        )
        # Normalize at callback entry point
        normalized = tuple(
            normalize_device_description(device_description=desc)
            for desc in device_descriptions
            if desc.get("ADDRESS") in valid
        )
        self._start_device_task(
            interface_id=interface_id,
            key=None,
            target=partial(
                entry.central.device_coordinator.add_new_devices,
                interface_id=interface_id,
                device_descriptions=normalized,
            ),
        )

    async def readdedDevice(
        self,
        callback_id: str,
        addresses: list[str],
        /,
    ) -> None:
        """
        Handle re-added device after re-pairing in learn mode.

        Gets called when a known device is put into learn-mode while installation
        mode is active. The device parameters may have changed, so we refresh
        the device data.
        """
        if (resolved := self._resolve(callback_id=callback_id)) is None:
            return
        entry, interface_id = resolved
        valid = self._get_valid_addresses(method="readdedDevice", interface_id=interface_id, addresses=addresses)
        _LOGGER.debug("READDEDDEVICES: interface_id = %s, addresses = %s", interface_id, valid)

        # Filter to device addresses only (exclude channel addresses)
        if device_addresses := tuple(addr for addr in valid if ADDRESS_SEPARATOR not in addr):
            self._start_device_task(
                interface_id=interface_id,
                key=("readdedDevice", device_addresses),
                target=partial(
                    entry.central.device_coordinator.readd_device,
                    interface_id=interface_id,
                    device_addresses=device_addresses,
                ),
            )

    async def replaceDevice(
        self,
        callback_id: str,
        old_device_address: str,
        new_device_address: str,
        /,
    ) -> None:
        """
        Handle device replacement from CCU.

        Gets called when a user replaces a broken device with a new one using the
        CCU's "Replace device" function. The old device is removed and the new
        device is created with fresh descriptions.
        """
        if (resolved := self._resolve(callback_id=callback_id)) is None:
            return
        entry, interface_id = resolved
        addresses = (old_device_address, new_device_address)
        if (
            self._get_valid_addresses(method="replaceDevice", interface_id=interface_id, addresses=addresses)
            != addresses
        ):
            return
        _LOGGER.debug(
            "REPLACEDEVICE: interface_id = %s, oldDeviceAddress = %s, newDeviceAddress = %s",
            interface_id,
            old_device_address,
            new_device_address,
        )
        self._start_device_task(
            interface_id=interface_id,
            key=("replaceDevice", *addresses),
            target=partial(
                entry.central.device_coordinator.replace_device,
                interface_id=interface_id,
                old_device_address=old_device_address,
                new_device_address=new_device_address,
            ),
        )

    async def updateDevice(
        self,
        callback_id: str,
        address: str,
        hint: int,
        /,
    ) -> None:
        """
        Handle device update notification after firmware update or link partner change.

        When hint=0 (firmware update), this method triggers cache invalidation
        and reloading of device/paramset descriptions. When hint=1 (link partner
        change), it refreshes the link peer information for all channels.
        """
        if (resolved := self._resolve(callback_id=callback_id)) is None:
            return
        entry, interface_id = resolved
        if not self._get_valid_addresses(method="updateDevice", interface_id=interface_id, addresses=(address,)):
            return
        _LOGGER.debug("UPDATEDEVICE: interface_id = %s, address = %s, hint = %r", interface_id, address, hint)

        device_address = get_device_address(address=address)
        if hint == UpdateDeviceHint.FIRMWARE:
            # Firmware update: invalidate cache and reload device
            self._start_device_task(
                interface_id=interface_id,
                key=("updateDevice-firmware", device_address),
                target=partial(
                    entry.central.device_coordinator.update_device,
                    interface_id=interface_id,
                    device_address=device_address,
                ),
            )
        elif hint == UpdateDeviceHint.LINKS:
            # Link partner change: refresh link peer information
            self._start_device_task(
                interface_id=interface_id,
                key=("updateDevice-links", device_address),
                target=partial(
                    entry.central.device_coordinator.refresh_device_link_peers, device_address=device_address
                ),
            )

    def _create_background_task(self, target: Callable[[], Any], /, *, name: str) -> None:
        """Create a background task and track it to prevent garbage collection."""
        if len(self._background_tasks) >= MAX_RPC_BACKGROUND_TASKS:
            self._log_limit_reached(kind="background_tasks", limit=MAX_RPC_BACKGROUND_TASKS, name=name)
            return
        task: asyncio.Task[None] = asyncio.create_task(target(), name=name)
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)
        task.add_done_callback(self._on_background_task_done)

    def _get_valid_addresses(
        self, *, method: str, interface_id: str, addresses: list[Any] | tuple[Any, ...]
    ) -> tuple[str, ...]:
        """Return the entries that have the form of a device or channel address."""
        valid = tuple(addr for addr in addresses if isinstance(addr, str) and _ADDRESS_PATTERN.fullmatch(addr))
        if (count := len(addresses) - len(valid)) > 0:
            self._peer_logger.log(
                kind=f"invalid_addresses-{interface_id}",
                message=i18n.tr(
                    key="log.central.rpc_server.invalid_addresses",
                    method_name=method,
                    interface_id=interface_id,
                    count=count,
                ),
            )
        return valid

    def _log_limit_reached(self, *, kind: str, limit: int, name: str) -> None:
        """Log that a task was dropped."""
        self._peer_logger.log(
            kind=kind,
            message=i18n.tr(
                key="log.central.rpc_server.background_task_limit_reached",
                limit=limit,
                task_name=name,
            ),
        )

    def _on_background_task_done(self, task: asyncio.Task[None]) -> None:
        """Handle background task completion and log any errors."""
        if task.cancelled():
            return
        if exc := task.exception():
            self._peer_logger.log(
                kind="background_task_failed",
                message=i18n.tr(
                    key="log.central.rpc_server.background_task_failed",
                    task_name=task.get_name(),
                    error=_peer_text(value=exc, limit=200),
                ),
            )

    def _publish_system_event(self, *, interface_id: str, system_event: SystemEventType) -> None:
        """Publish a system event to the event coordinator."""
        if client := hmcl.get_client(interface_id=interface_id):
            client.central.event_coordinator.publish_system_event(system_event=system_event)

    def _resolve(self, *, callback_id: str) -> tuple[_AsyncCentralEntry, str] | None:
        """Return the central entry and the interface id for a callback id."""
        return self._rpc_server.resolve_callback_id(callback_id=callback_id)

    def _start_device_task(
        self,
        *,
        interface_id: str,
        key: tuple[Any, ...] | None,
        target: Callable[[], Coroutine[Any, Any, None]],
    ) -> None:
        """Hand a device callback over to the queue of its interface."""
        queue = self._device_task_queues.setdefault(interface_id, _DeviceTaskQueue())
        method = key[0] if key is not None else "newDevices"
        if key is not None and queue.is_waiting(key=key):
            _LOGGER.debug("%s for %s is already waiting", method, interface_id)
            return
        name = f"{method}-{interface_id}"
        if (task := queue.start(key=key, target=target, name=name)) is None:
            self._log_limit_reached(
                kind=f"device_tasks-{interface_id}",
                limit=MAX_RPC_NEW_DEVICES_TASKS if key is None else MAX_RPC_DEVICE_TASKS,
                name=name,
            )
            return
        task.add_done_callback(self._on_background_task_done)


class _AsyncCentralEntry:
    """Container for central unit registration."""

    __slots__ = ("central",)

    def __init__(self, *, central: RpcServerCentralProtocol) -> None:
        """Initialize central entry."""
        self.central: Final = central


class AsyncXmlRpcServer:
    """
    Async XML-RPC server using aiohttp.

    Singleton per (ip_addr, port) combination.
    """

    # Disable kw-only linter for aiohttp callback compatibility
    __kwonly_check__ = False

    _initialized: bool = False
    _instances: Final[dict[tuple[str, int], AsyncXmlRpcServer]] = {}

    def __init__(
        self,
        *,
        ip_addr: str = IP_ANY_V4,
        port: int = PORT_ANY,
    ) -> None:
        """Initialize the async XML-RPC server."""
        if self._initialized:
            return

        self._ip_addr: Final = ip_addr
        self._requested_port: Final = port
        self._actual_port: int = port

        self._centrals: Final[dict[str, _AsyncCentralEntry]] = {}
        self._dispatcher: Final = AsyncXmlRpcDispatcher()
        # Set client_max_size to 10MB to handle large XML-RPC requests
        self._app: Final = web.Application(client_max_size=10 * 1024 * 1024)
        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None
        self._started: bool = False
        # Lock to prevent concurrent start() calls (race condition fix)
        self._start_lock: Final = asyncio.Lock()

        # Register RPC functions
        self._rpc_functions: Final = AsyncRPCFunctions(rpc_server=self)
        self._dispatcher.register_methods(instance=self._rpc_functions, names=_CALLBACK_METHODS)
        self._dispatcher.register_introspection_functions()

        self._peer_logger: Final = _RateLimitedLogger()
        # Requests in progress by address of the peer
        self._active_requests: Final[Counter[str | None]] = Counter()

        # Configure routes
        self._app.router.add_post("/", self._handle_request)
        self._app.router.add_post("/RPC2", self._handle_request)
        self._app.router.add_get("/health", self._handle_health_check)

        self._initialized = True

    def __new__(
        cls,
        *,
        ip_addr: str = IP_ANY_V4,
        port: int = PORT_ANY,
    ) -> Self:
        """Return existing instance or create new one."""
        if (key := (ip_addr, port)) not in cls._instances:
            _LOGGER.debug("Creating AsyncXmlRpcServer")
            instance = super().__new__(cls)
            cls._instances[key] = instance
        return cast(Self, cls._instances[key])

    listen_ip_addr: Final = DelegatedProperty[str](path="_ip_addr")
    listen_port: Final = DelegatedProperty[int](path="_actual_port")
    started: Final = DelegatedProperty[bool](path="_started")

    @property
    def _event_bus(self) -> EventBus | None:
        """Return event bus from first registered central (for metrics)."""
        for entry in self._centrals.values():
            return entry.central.event_coordinator.event_bus
        return None

    @property
    def no_central_assigned(self) -> bool:
        """Return True if no central is registered."""
        return len(self._centrals) == 0

    def add_central(
        self,
        *,
        central: RpcServerCentralProtocol,
    ) -> None:
        """Register a central unit. It replaces another one of its name, which was not stopped."""
        if (entry := self._centrals.get(central.name)) is None or entry.central is not central:
            self._centrals[central.name] = _AsyncCentralEntry(central=central)

    def remove_central(
        self,
        *,
        central: RpcServerCentralProtocol,
    ) -> None:
        """Unregister a central unit."""
        if (entry := self._centrals.get(central.name)) is not None and entry.central is central:
            del self._centrals[central.name]

    def resolve_callback_id(self, *, callback_id: str) -> tuple[_AsyncCentralEntry, str] | None:
        """Return the central entry and the interface id for the id a callback carries."""
        if isinstance(callback_id, str):
            for entry in self._centrals.values():
                if (
                    interface_id := entry.central.cache_coordinator.callback_id_store.get_interface_id(
                        callback_id=callback_id
                    )
                ) is not None and entry.central.client_coordinator.has_client(interface_id=interface_id):
                    return entry, interface_id
        self._peer_logger.log(
            kind="unknown_interface_id",
            message=i18n.tr(
                key="log.central.rpc_server.unknown_interface_id",
                interface_id=_peer_text(value=callback_id),
            ),
        )
        return None

    async def start(self) -> None:
        """Start the HTTP server."""
        # Use lock to prevent race condition when multiple centrals start concurrently.
        # Without the lock, both centrals would see _started=False and both try to bind
        # to the same port, causing "address in use" errors.
        async with self._start_lock:
            if self._started:
                return

            # A central that waited for the lock while the server was stopped starts it again
            self._instances.setdefault((self._ip_addr, self._requested_port), self)

            self._runner = web.AppRunner(
                self._app,
                access_log=None,  # Disable access logging
                keepalive_timeout=_KEEPALIVE_TIMEOUT,
                shutdown_timeout=STOP_STEP_TIMEOUT,
            )
            try:
                await self._runner.setup()
                self._site = web.TCPSite(
                    self._runner,
                    self._ip_addr,
                    self._requested_port,
                    reuse_address=True,
                )
                await self._site.start()
            except BaseException:
                # Clean up on failure to prevent resource leaks
                self._forget_instance()
                await self._cleanup_partial_start()
                raise

            # Get actual port (important when PORT_ANY is used)
            # pylint: disable=protected-access
            if (
                self._site._server
                and hasattr(self._site._server, "sockets")
                and (sockets := self._site._server.sockets)
            ):
                self._actual_port = sockets[0].getsockname()[1]

            self._started = True
            _LOGGER.debug(
                "AsyncXmlRpcServer started on %s:%d",
                self._ip_addr,
                self._actual_port,
            )

    async def stop(self, *, only_if_unused: bool = False) -> None:
        """Stop the HTTP server. Optionally keep it, if a central has registered in the meantime."""
        # The same lock as for the start: a central must not register with a server that is being stopped
        async with self._start_lock:
            if not self._started or (only_if_unused and not self.no_central_assigned):
                return

            _LOGGER.debug("Stopping AsyncXmlRpcServer")
            self._started = False
            self._forget_instance()

            if self._site:
                await self._site.stop()
                self._site = None

            if self._runner:
                await self._runner.cleanup()
                self._runner = None

            # Cancel and wait for background tasks
            await self._cancel_background_tasks()

            _LOGGER.debug("AsyncXmlRpcServer stopped")

    async def _cancel_background_tasks(self) -> None:
        """Cancel all background tasks and wait for them to complete."""
        await self._rpc_functions.cancel_background_tasks()

    async def _cleanup_partial_start(self) -> None:
        """Clean up resources after a failed start() to prevent resource leaks."""
        if self._site:
            with contextlib.suppress(Exception):
                await self._site.stop()
            self._site = None

        if self._runner:
            with contextlib.suppress(Exception):
                await self._runner.cleanup()
            self._runner = None

    def _count_error(self) -> None:
        """Emit the error counter metric (if central registered)."""
        if event_bus := self._event_bus:
            emit_counter(event_bus=event_bus, key=MetricKeys.rpc_server_error())

    def _forget_instance(self) -> None:
        """Forget this server, but not another one that has taken its place."""
        if self._instances.get(key := (self._ip_addr, self._requested_port)) is self:
            del self._instances[key]

    async def _handle_health_check(
        self,
        request: web.Request,
    ) -> web.Response:
        """
        Handle health check request.

        Anyone may ask, so the answer contains nothing about the centrals.
        """
        health_data = {
            "status": "healthy" if self._started else "stopped",
            "started": self._started,
        }
        return web.Response(
            body=compat.dumps(obj=health_data),
            content_type="application/json",
            charset="utf-8",
        )

    async def _handle_request(
        self,
        request: web.Request,
    ) -> web.Response:
        """Handle incoming XML-RPC request."""
        if (refusal := self._refuse_request(request=request)) is not None:
            return refusal

        start_time = time.perf_counter()

        # Emit request counter metric (if central registered)
        if event_bus := self._event_bus:
            emit_counter(event_bus=event_bus, key=MetricKeys.rpc_server_request())
            emit_gauge(
                event_bus=event_bus,
                key=MetricKeys.rpc_server_active_tasks(),
                value=self._rpc_functions.active_tasks_count,
            )

        self._active_requests[request.remote] += 1
        try:
            async with asyncio.timeout(_BODY_TIMEOUT):
                body = await request.read()
            response_xml = await self._dispatcher.dispatch(xml_data=body)
            return web.Response(
                body=response_xml,
                content_type="text/xml",
                charset="utf-8",
            )
        except web.HTTPException:
            # e.g. the body is larger than client_max_size
            self._count_error()
            raise
        except TimeoutError, ConnectionError, web.RequestPayloadError:
            self._count_error()
            return web.Response(status=408, text="Request body incomplete")
        except XmlRpcProtocolError as err:
            self._count_error()
            self._peer_logger.log(
                kind="protocol_error",
                message=i18n.tr(key="log.central.rpc_server.protocol_error", error=err),
            )
            return web.Response(
                status=400,
                text="XML-RPC protocol error",
            )
        except Exception:
            self._count_error()
            _LOGGER.exception(i18n.tr(key="log.central.rpc_server.unexpected_error"))
            return web.Response(
                status=500,
                text="Internal Server Error",
            )
        finally:
            self._active_requests[request.remote] -= 1
            if self._active_requests[request.remote] <= 0:
                del self._active_requests[request.remote]
            # Emit latency metric
            if event_bus := self._event_bus:
                duration_ms = (time.perf_counter() - start_time) * 1000
                emit_latency(
                    event_bus=event_bus,
                    key=MetricKeys.rpc_server_request_latency(),
                    duration_ms=duration_ms,
                )

    def _refuse_request(self, *, request: web.Request) -> web.Response | None:
        """
        Return the refusal of a request that does not come from a backend.

        A browser adds Origin to a POST, and Sec-Fetch-Site where it regards the target as
        secure. The Content-Type says nothing: HmIP-RF and VirtualDevices send none
        (recordings in go-hmrpc, hmrpctest/golden).
        """
        if "Origin" in request.headers or "Sec-Fetch-Site" in request.headers:
            return web.Response(status=403, text="Forbidden")
        if request.headers.get("Content-Encoding", "identity").lower() != "identity":
            return web.Response(status=415, text="Content-Encoding not supported")
        if (
            self._active_requests[request.remote] >= _MAX_REQUESTS_PER_PEER
            or self._active_requests.total() >= _MAX_REQUESTS
        ):
            return web.Response(status=503, text="Too many requests")
        return None


async def create_async_xml_rpc_server(
    *,
    ip_addr: str = IP_ANY_V4,
    port: int = PORT_ANY,
) -> AsyncXmlRpcServer:
    """Create and start an async XML-RPC server."""
    server = AsyncXmlRpcServer(ip_addr=ip_addr, port=port)
    # Also if it is started: start() waits for a stop that is running
    was_started = server.started
    await server.start()
    if not was_started:
        _LOGGER.debug(
            "CREATE_ASYNC_XML_RPC_SERVER: Starting AsyncXmlRpcServer listening on %s:%i",
            server.listen_ip_addr,
            server.listen_port,
        )
    return server
