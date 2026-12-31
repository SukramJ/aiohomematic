# SPDX-License-Identifier: MIT
# Copyright (c) 2021-2026
"""
Request coalescing for efficient RPC call deduplication.

Overview
--------
RequestCoalescer merges identical concurrent requests into a single backend call.
When multiple callers request the same data simultaneously (e.g., during device
discovery), only one actual RPC call is made and all callers receive the result.

This is particularly beneficial for:
- Device discovery (multiple getParamsetDescription calls for same device type)
- Bulk operations that may request overlapping data
- Any scenario where parallel identical requests would waste bandwidth

How It Works
------------
1. First request for a key starts execution and registers a Future
2. Subsequent requests for the same key await the existing Future
3. When execution completes, all waiters receive the result (or exception)
4. The pending entry is cleaned up for future requests

    Request A (key="X") ──┬──> Execute ──> Result
                          │
    Request B (key="X") ──┤               │
                          │               │
    Request C (key="X") ──┴───────────────┴──> All receive Result

Example Usage
-------------
    from aiohomematic.client import RequestCoalescer

    coalescer = RequestCoalescer()

    async def get_paramset(address: str, key: str) -> dict:
        return await coalescer.execute(
            key=f"getParamset:{address}:{key}",
            executor=lambda: client.getParamset(address, key),
        )

Thread Safety
-------------
RequestCoalescer uses an asyncio.Lock to protect the check-and-register
operation, making it safe even in free-threading scenarios (Python 3.14+).

"""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
import logging
from typing import TYPE_CHECKING, Any, Final, TypeVar, cast

from aiohomematic.central.events.internal import RequestCoalescedEvent
from aiohomematic.metrics import MetricKeys, emit_counter
from aiohomematic.property_decorators import DelegatedProperty

if TYPE_CHECKING:
    from aiohomematic.central.events import EventBus

_LOGGER: Final = logging.getLogger(__name__)

T = TypeVar("T")


@dataclass(slots=True)
class _PendingRequest:
    """Internal tracking for a pending request."""

    future: asyncio.Future[Any]
    created_at: datetime = field(default_factory=datetime.now)
    waiter_count: int = 1
    is_abandoned: bool = False  # The executing caller was cancelled before there was a result


class RequestCoalescer:
    """
    Coalesce identical concurrent requests into a single execution.

    When multiple callers request the same operation simultaneously,
    only one actual call is made and all callers receive the result.
    This significantly reduces backend load during bulk operations.
    """

    def __init__(
        self,
        *,
        name: str = "coalescer",
        event_bus: EventBus | None = None,
        interface_id: str | None = None,
    ) -> None:
        """
        Initialize the request coalescer.

        Args:
        ----
            name: Name for logging identification
            event_bus: Optional event bus for emitting coalesce events
            interface_id: Optional interface ID for event context

        """
        self._name: Final = name
        self._event_bus = event_bus
        self._interface_id = interface_id or name
        self._lock = asyncio.Lock()
        self._pending: dict[str, _PendingRequest] = {}
        self._total_requests: int = 0
        self._executed_requests: int = 0

    executed_requests: Final = DelegatedProperty[int](path="_executed_requests")
    total_requests: Final = DelegatedProperty[int](path="_total_requests")

    @property
    def pending_count(self) -> int:
        """Return the number of pending requests."""
        return len(self._pending)

    def clear(self) -> None:
        """
        Clear all pending requests.

        Warning: This will cancel any pending futures. Use with caution,
        typically only during shutdown.
        """
        for _key, pending in list(self._pending.items()):
            if not pending.future.done():
                pending.future.cancel()
        self._pending.clear()
        _LOGGER.debug("COALESCER[%s]: Cleared all pending requests", self._name)

    async def execute(
        self,
        *,
        key: str,
        executor: Callable[[], Awaitable[T]],
    ) -> T:
        """
        Execute a request or wait for an identical pending request.

        If a request with the same key is already in progress, this call
        will wait for that request to complete and return its result.
        Otherwise, it executes the request and shares the result with
        any other callers that arrive while execution is in progress.

        The check-and-register operation is protected by an asyncio.Lock
        to ensure atomicity even in free-threading scenarios.

        Args:
        ----
            key: Unique key identifying the request (e.g., "method:arg1:arg2")
            executor: Async callable that performs the actual request

        Returns:
        -------
            The result of the request execution

        Raises:
        ------
            Any exception raised by the executor is propagated to all waiters

        If the caller that executes the request is cancelled, one of the waiting callers executes
        it instead. A cancelled waiting caller does not affect the others.

        """
        self._total_requests += 1
        while True:
            pending, is_executor = await self._get_or_register(key=key)
            if is_executor:
                return await self._execute_pending(key=key, pending=pending, executor=executor)
            try:
                # Await outside lock to allow other requests to coalesce
                return cast(T, await asyncio.shield(pending.future))
            except asyncio.CancelledError:
                if not pending.is_abandoned or ((task := asyncio.current_task()) is not None and task.cancelling()):
                    raise

    def _emit_coalesce_event(self, *, key: str, coalesced_count: int) -> None:
        """
        Emit a request coalesced event.

        Args:
        ----
            key: The request key that was coalesced
            coalesced_count: Total number of waiters for this key

        """
        if self._event_bus is None:
            return

        self._event_bus.publish_sync(
            event=RequestCoalescedEvent(
                timestamp=datetime.now(),
                request_key=key,
                coalesced_count=coalesced_count,
                interface_id=self._interface_id,
            )
        )

    def _emit_coalesced_counter(self) -> None:
        """Emit a counter for coalesced requests (significant event)."""
        if self._event_bus is None:
            return

        emit_counter(
            event_bus=self._event_bus,
            key=MetricKeys.coalescer_coalesced(interface_id=self._interface_id),
        )

    def _emit_failure_counter(self) -> None:
        """Emit a counter for failed requests (significant event)."""
        if self._event_bus is None:
            return

        emit_counter(
            event_bus=self._event_bus,
            key=MetricKeys.coalescer_failure(interface_id=self._interface_id),
        )

    async def _execute_pending(self, *, key: str, pending: _PendingRequest, executor: Callable[[], Awaitable[T]]) -> T:
        """Execute the request and share the outcome with the waiting callers."""
        _LOGGER.debug("COALESCER[%s]: Executing request for key=%s", self._name, key)
        try:
            result = await executor()
        except Exception as exc:
            self._emit_failure_counter()
            if not pending.future.done():
                pending.future.set_exception(exc)
                # Mark as retrieved: the exception is raised here, also when nobody else is waiting.
                pending.future.exception()
            raise
        else:
            if not pending.future.done():
                pending.future.set_result(result)
            return result
        finally:
            if self._pending.get(key) is pending:
                del self._pending[key]
            if not pending.future.done():
                pending.is_abandoned = True
                pending.future.cancel()

    async def _get_or_register(self, *, key: str) -> tuple[_PendingRequest, bool]:
        """
        Return the pending request of the key, and whether the caller has to execute it.

        The check-and-register operation is protected by the lock to ensure atomicity.
        """
        async with self._lock:
            if (pending := self._pending.get(key)) is None:
                pending = _PendingRequest(future=asyncio.get_running_loop().create_future())
                self._pending[key] = pending
                self._executed_requests += 1
                return pending, True
            pending.waiter_count += 1
            self._emit_coalesced_counter()
            _LOGGER.debug(
                "COALESCER[%s]: Coalescing request for key=%s (waiters=%d)", self._name, key, pending.waiter_count
            )
            self._emit_coalesce_event(key=key, coalesced_count=pending.waiter_count)
            return pending, False


def make_coalesce_key(*, method: str, args: tuple[Any, ...]) -> str:
    """
    Create a coalescing key from method name and arguments.

    This helper creates a consistent key format for use with RequestCoalescer.

    Args:
    ----
        method: The RPC method name
        args: The method arguments

    Returns:
    -------
        A string key suitable for coalescing

    Example:
    -------
        key = make_coalesce_key(method="getParamset", args=("VCU001:1", "VALUES"))
        # Returns: "getParamset:VCU001:1:VALUES"

    """
    # Convert args to strings, handling special types
    arg_strs = []
    for arg in args:
        if isinstance(arg, dict):
            # Sort dict items for consistent hashing
            arg_strs.append(str(sorted(arg.items())))
        else:
            arg_strs.append(str(arg))
    return f"{method}:{':'.join(arg_strs)}"
