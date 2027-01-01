# SPDX-License-Identifier: MIT
# Copyright (c) 2021-2026
"""A backend that is silent, partly reachable or not reachable while the central starts or stops."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Generator
from contextlib import asynccontextmanager, closing
import os
from pathlib import Path
import signal
import socket
import time
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from aiohomematic.central import CENTRAL_REGISTRY, CentralConfig, CentralUnit, rpc_server as rpc
from aiohomematic.central.coordinators import connection_recovery
from aiohomematic.central.events import CentralStateChangedEvent
from aiohomematic.client import AioJsonRpcAioHttpClient, InterfaceConfig
from aiohomematic.const import (
    STOP_SIGN_OFF_TIMEOUT,
    STOP_STEP_TIMEOUT,
    STOP_TIMEOUT,
    CentralState,
    ClientState,
    Interface,
)
from aiohomematic.exceptions import AioHomematicException, NoConnectionException
from aiohomematic.support import get_ip_addr
from aiohomematic_test_support import const

from tests.helpers.godevccu_process import GodevccuProcess, find_godevccu_binary

_CENTRAL_NAME = "test-outages"
_DEVICES = "HmIP-BWTH,HmIP-BSM"


@pytest.fixture
def ccu(tmp_path: Path) -> Generator[GodevccuProcess]:
    """Run an own godevccu, because the tests suspend it."""
    process = GodevccuProcess(
        binary=find_godevccu_binary(),
        args=[
            *("-mode", "openccu", "-host", const.CCU_HOST, "-xml-rpc-port", "0", "-json-rpc-port", "0"),
            *("-username", const.CCU_USERNAME, "-password", const.CCU_PASSWORD, "-auth=true", "-defaults"),
            *("-devices", _DEVICES),
        ],
        work_dir=tmp_path,
    )
    process.start()
    try:
        yield process
    finally:
        os.kill(process._process.pid, signal.SIGCONT)
        process.stop()


class _Gate:
    """TCP forwarder: an interface that can be reached, or not."""

    def __init__(self, *, target_port: int) -> None:
        self.port = _free_port()
        self._target_port = target_port
        self._server: asyncio.Server | None = None

    @property
    def is_open(self) -> bool:
        """Return if the interface can be reached."""
        return self._server is not None

    async def close(self) -> None:
        """Make the interface unreachable."""
        if self._server:
            self._server.close()
            self._server.close_clients()
            self._server = None

    async def open(self) -> None:
        """Make the interface reachable."""
        self._server = await asyncio.start_server(self._forward, const.CCU_HOST, self.port)

    async def _forward(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        async def copy(*, source: asyncio.StreamReader, target: asyncio.StreamWriter) -> None:
            try:
                while data := await source.read(65536):
                    target.write(data)
                    await target.drain()
            except OSError:
                pass
            finally:
                target.close()

        ccu_reader, ccu_writer = await asyncio.open_connection(const.CCU_HOST, self._target_port)
        await asyncio.gather(copy(source=reader, target=ccu_writer), copy(source=ccu_reader, target=writer))


def _free_port() -> int:
    """Return a port that nobody uses."""
    with closing(socket.socket()) as sock:
        sock.bind((const.CCU_HOST, 0))
        return int(sock.getsockname()[1])


async def _create_central(
    *,
    ccu: GodevccuProcess,
    storage_directory: Path,
    ports: dict[Interface, int] | None = None,
    **kwargs: Any,
) -> CentralUnit:
    """Create a central."""
    return await CentralConfig(
        name=_CENTRAL_NAME,
        host=const.CCU_HOST,
        username=const.CCU_USERNAME,
        password=const.CCU_PASSWORD,
        central_id="test-outages-123",
        interface_configs={
            InterfaceConfig(central_name=_CENTRAL_NAME, interface=interface, port=port)
            for interface, port in (ports or {Interface.BIDCOS_RF: ccu.ports["xmlrpc"]}).items()
        },
        json_port=ccu.ports["jsonrpc"],
        program_markers=(),
        sysvar_markers=(),
        storage_directory=str(storage_directory),
        **kwargs,
    ).create_central()


async def _wait_for(*, central: CentralUnit, state: CentralState, devices: int = 0) -> None:
    """Wait for a state and a number of devices."""
    deadline = time.monotonic() + 30
    while central.state != state or len(central.device_registry.devices) < devices:
        assert time.monotonic() < deadline, f"{central.state}, {len(central.device_registry.devices)} device(s)"
        await asyncio.sleep(0.05)


@asynccontextmanager
async def _fast_heartbeat() -> AsyncGenerator[None]:
    """Retry at once what the start did not reach."""
    with patch.object(connection_recovery, "HEARTBEAT_RETRY_INTERVAL", 0.2):
        yield


def _assert_released(*, central: CentralUnit) -> None:
    """Nothing of the central is left in this process."""
    assert central.state == CentralState.STOPPED
    assert CENTRAL_REGISTRY.get(name=central.name) is None
    assert central.client_coordinator.clients == ()
    assert not rpc.AsyncXmlRpcServer._instances
    assert not central._scheduler.is_active
    # The last events and file accesses may still be on their way, but nothing that waits
    tasks = [task for task in central.looper._tasks if isinstance(task, asyncio.Task)]  # type: ignore[attr-defined]
    assert not [task for task in tasks if not task.get_name().startswith("event_bus_publish")]


class TestStop:
    """A stop ends in a limited time and releases everything."""

    @pytest.mark.asyncio
    async def test_failing_step_does_not_keep_the_rest(self, ccu: GodevccuProcess, tmp_path: Path) -> None:
        """An unexpected error in one step releases the rest nevertheless."""
        central = await _create_central(ccu=ccu, storage_directory=tmp_path)
        await central.start()
        with (
            patch.object(type(central.cache_coordinator), "save_all", side_effect=RuntimeError("disk")),
            patch.object(type(central.client_coordinator), "_de_init_clients", side_effect=RuntimeError("de-init")),
        ):
            await central.stop()
        _assert_released(central=central)

    @pytest.mark.asyncio
    async def test_hanging_step_does_not_keep_the_rest(self, ccu: GodevccuProcess, tmp_path: Path) -> None:
        """Not even a step without an own limit delays the stop for long, and the clients are released."""
        central = await _create_central(ccu=ccu, storage_directory=tmp_path)
        await central.start()

        async def hang(*_: Any, **__: Any) -> None:
            await asyncio.sleep(3600)

        started = time.monotonic()
        with patch.object(type(central.cache_coordinator), "save_all", hang):
            await central.stop()
        assert time.monotonic() - started < STOP_TIMEOUT + 3 * STOP_STEP_TIMEOUT
        _assert_released(central=central)

    @pytest.mark.asyncio
    async def test_silent_backend(self, ccu: GodevccuProcess, tmp_path: Path) -> None:
        """A backend that accepts connections, but answers nothing, does not keep Home Assistant from stopping."""
        central = await _create_central(ccu=ccu, storage_directory=tmp_path)
        await central.start()
        await _wait_for(central=central, state=CentralState.RUNNING, devices=2)
        os.kill(ccu._process.pid, signal.SIGSTOP)
        # A call is under way, as the scheduler has one most of the time
        call = asyncio.create_task(central.client_coordinator.clients[0].fetch_all_device_data())
        await asyncio.sleep(0.05)
        started = time.monotonic()
        await central.stop()
        assert time.monotonic() - started < STOP_SIGN_OFF_TIMEOUT + 3 * STOP_STEP_TIMEOUT
        _assert_released(central=central)
        await asyncio.wait({call}, timeout=10)
        assert call.done()
        call.exception()


@pytest.mark.asyncio
async def test_second_lost_interface_is_reported(ccu: GodevccuProcess, tmp_path: Path) -> None:
    """The state stays DEGRADED, but the availability of the hub can depend on the second one."""
    central = await _create_central(
        ccu=ccu,
        storage_directory=tmp_path,
        ports={
            Interface.BIDCOS_RF: ccu.ports["xmlrpc"],
            Interface.HMIP_RF: ccu.ports["xmlrpc"],
            Interface.BIDCOS_WIRED: _free_port(),
        },
    )
    events: list[CentralStateChangedEvent] = []
    try:
        await central.start()
        await _wait_for(central=central, state=CentralState.DEGRADED, devices=2)
        central.connection_recovery_coordinator.stop()  # it changes the state as well
        await asyncio.sleep(0.1)
        central.event_bus.subscribe(
            event_type=CentralStateChangedEvent, event_key=None, handler=lambda *, event: events.append(event)
        )
        client = central.client_coordinator.get_client(interface=Interface.BIDCOS_RF)
        client._state_machine.transition_to(target=ClientState.DISCONNECTED)
        deadline = time.monotonic() + 5
        while not events and time.monotonic() < deadline:
            await asyncio.sleep(0.02)
        assert [event.new_state for event in events] == [CentralState.DEGRADED]
        assert set(central._central_state_machine.degraded_interfaces) == {
            f"{_CENTRAL_NAME}-BidCos-RF",
            f"{_CENTRAL_NAME}-BidCos-Wired",
        }
    finally:
        await central.stop()


class TestStart:
    """A start that does not get everything it needs."""

    @pytest.mark.asyncio
    async def test_backend_not_reachable(self, ccu: GodevccuProcess, tmp_path: Path) -> None:
        """The start is completed as soon as the backend can be reached, hub data included."""
        gate = _Gate(target_port=ccu.ports["xmlrpc"])
        central = await _create_central(ccu=ccu, storage_directory=tmp_path, ports={Interface.BIDCOS_RF: gate.port})
        async with _fast_heartbeat():
            try:
                await central.start()
                assert central.state == CentralState.FAILED
                await gate.open()
                await _wait_for(central=central, state=CentralState.RUNNING, devices=2)
                assert central.client_coordinator.clients_started
                assert central.hub_coordinator.sysvar_data_points
            finally:
                await central.stop()
                await gate.close()
        _assert_released(central=central)

    @pytest.mark.asyncio
    async def test_callback_port_taken(self, ccu: GodevccuProcess, tmp_path: Path) -> None:
        """A port that is still in use delays the start, but does not prevent it."""
        with closing(socket.socket()) as sock:
            sock.bind((const.CCU_HOST, 0))
            sock.listen()
            central = await _create_central(
                ccu=ccu, storage_directory=tmp_path, listen_port_xml_rpc=sock.getsockname()[1]
            )
            await central.start()
            assert central.state == CentralState.FAILED
        await central.stop()

        async with _fast_heartbeat():
            with closing(socket.socket()) as sock:
                sock.bind((const.CCU_HOST, 0))
                sock.listen()
                central = await _create_central(
                    ccu=ccu, storage_directory=tmp_path, listen_port_xml_rpc=sock.getsockname()[1]
                )
                await central.start()
                assert central.state == CentralState.FAILED
            try:
                await _wait_for(central=central, state=CentralState.RUNNING, devices=2)
            finally:
                await central.stop()
        _assert_released(central=central)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("delay", [0.0, 0.05, 0.3])
    async def test_cancelled_start(self, ccu: GodevccuProcess, tmp_path: Path, delay: float) -> None:
        """A start that the caller cancels leaves nothing behind."""
        central = await _create_central(ccu=ccu, storage_directory=tmp_path)
        os.kill(ccu._process.pid, signal.SIGSTOP)
        start = asyncio.create_task(central.start())
        await asyncio.sleep(delay)
        start.cancel()
        with pytest.raises(asyncio.CancelledError):
            await start
        _assert_released(central=central)

    @pytest.mark.asyncio
    async def test_late_interface_without_answer(self, ccu: GodevccuProcess, tmp_path: Path) -> None:
        """An interface that joins late is not complete before its devices are built."""
        first = await _create_central(ccu=ccu, storage_directory=tmp_path)
        await first.start()
        await _wait_for(central=first, state=CentralState.RUNNING, devices=2)
        await first.stop()

        gate = _Gate(target_port=ccu.ports["xmlrpc"])
        central = await _create_central(
            ccu=ccu,
            storage_directory=tmp_path,
            ports={Interface.BIDCOS_RF: gate.port, Interface.VIRTUAL_DEVICES: ccu.ports["xmlrpc"]},
        )
        cache_type = type(central.cache_coordinator)
        load_all = cache_type.load_all
        failures = 0

        async def fail_once(self: Any) -> bool:
            nonlocal failures
            if self._central_info.name == central.name and gate.is_open and failures < 1:
                failures += 1
                raise NoConnectionException("no answer")
            return await load_all(self)

        async with _fast_heartbeat():
            try:
                with (
                    patch.object(cache_type, "load_all", fail_once),
                    patch.object(
                        AioJsonRpcAioHttpClient,
                        "_list_interfaces",
                        AsyncMock(return_value=(Interface.BIDCOS_RF, Interface.VIRTUAL_DEVICES)),
                    ),
                ):
                    await central.start()
                    await gate.open()
                    await _wait_for(central=central, state=CentralState.RUNNING)
                assert failures == 1
                assert len(central.device_registry.devices) == 2
            finally:
                await central.stop()
                await gate.close()

    @pytest.mark.asyncio
    async def test_one_interface_not_reachable(self, ccu: GodevccuProcess, tmp_path: Path) -> None:
        """The other interfaces work, and the missing one joins later."""
        gate = _Gate(target_port=ccu.ports["xmlrpc"])
        central = await _create_central(
            ccu=ccu,
            storage_directory=tmp_path,
            ports={Interface.BIDCOS_RF: ccu.ports["xmlrpc"], Interface.HMIP_RF: gate.port},
        )
        states: list[CentralState] = []
        async with _fast_heartbeat():
            try:
                await central.start()
                await _wait_for(central=central, state=CentralState.DEGRADED, devices=2)
                assert list(central._central_state_machine.degraded_interfaces) == [f"{_CENTRAL_NAME}-HmIP-RF"]
                # Retries of an interface that stays away do not touch the state of the others
                for _ in range(20):
                    states.append(central.state)
                    await asyncio.sleep(0.05)
                assert set(states) == {CentralState.DEGRADED}
                await gate.open()
                await _wait_for(central=central, state=CentralState.RUNNING, devices=2)
                assert len(central.client_coordinator.clients) == 2
                assert len(central.hub_coordinator.connectivity_dps) == 2
            finally:
                await central.stop()
                await gate.close()
        _assert_released(central=central)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("is_offered", [True, False])
    async def test_primary_interface_not_reachable(
        self, ccu: GodevccuProcess, tmp_path: Path, is_offered: bool
    ) -> None:
        """Only the primary interface tells which interfaces exist: none of them is given up before."""
        expected = {Interface.BIDCOS_RF, Interface.VIRTUAL_DEVICES} if is_offered else {Interface.BIDCOS_RF}
        gate = _Gate(target_port=ccu.ports["xmlrpc"])
        central = await _create_central(
            ccu=ccu,
            storage_directory=tmp_path,
            ports={Interface.BIDCOS_RF: gate.port, Interface.VIRTUAL_DEVICES: ccu.ports["xmlrpc"]},
        )
        offered = AsyncMock(return_value=tuple(expected))
        async with _fast_heartbeat():
            with patch.object(AioJsonRpcAioHttpClient, "_list_interfaces", offered):
                await self._join_late(central=central, gate=gate, expected=expected)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("step", ["_create_clients", "finish_start"])
    async def test_stop_during_start(self, ccu: GodevccuProcess, tmp_path: Path, step: str) -> None:
        """A stop ends a start that is under way. The task that called start() goes on."""
        central = await _create_central(ccu=ccu, storage_directory=tmp_path)
        reached = asyncio.Event()

        async def hang(*_: Any, **__: Any) -> bool:
            reached.set()
            await asyncio.sleep(3600)
            return True

        with patch.object(type(central.client_coordinator), step, hang):
            start = asyncio.create_task(central.start())
            await asyncio.wait_for(reached.wait(), timeout=10)
            await central.stop()
            await asyncio.wait_for(start, timeout=1)
        _assert_released(central=central)

    async def _join_late(self, *, central: CentralUnit, gate: _Gate, expected: set[Interface]) -> None:
        """Start without the primary interface, which joins then."""
        try:
            await central.start()
            assert len(central.config.enabled_interface_configs) == 2
            assert central.client_coordinator.interfaces == {Interface.VIRTUAL_DEVICES}
            await gate.open()
            await _wait_for(central=central, state=CentralState.RUNNING, devices=2)
            assert central.client_coordinator.interfaces == expected
        finally:
            await central.stop()
            await gate.close()


class TestCallbackServer:
    """Two centrals share the callback server, one stops while the other one starts."""

    @pytest.mark.asyncio
    async def test_start_during_stop(self) -> None:
        """The central that starts gets a server that listens."""

        class _Central:
            name = "second"

        port = _free_port()
        server = await rpc.create_async_xml_rpc_server(ip_addr=const.CCU_HOST, port=port)
        stop = asyncio.create_task(server.stop())
        await asyncio.sleep(0)
        server = await rpc.create_async_xml_rpc_server(ip_addr=const.CCU_HOST, port=port)
        server.add_central(central=_Central())  # type: ignore[arg-type]
        await stop
        try:
            assert server.started
            assert server.listen_port == port
            _, writer = await asyncio.open_connection(const.CCU_HOST, port)
            writer.close()
        finally:
            await server.stop()

    @pytest.mark.asyncio
    async def test_stop_during_start(self) -> None:
        """The central that stops leaves the server to the one that has registered in the meantime."""

        class _Central:
            name = "second"

        server = rpc.AsyncXmlRpcServer(ip_addr=const.CCU_HOST, port=_free_port())

        async def start() -> None:
            await server.start()
            server.add_central(central=_Central())  # type: ignore[arg-type]

        start_task = asyncio.create_task(start())
        await asyncio.sleep(0)
        assert server.no_central_assigned
        await server.stop(only_if_unused=True)
        await start_task
        try:
            assert server.started
        finally:
            await server.stop()

    @pytest.mark.asyncio
    async def test_successor_keeps_its_registration(self) -> None:
        """A central that is stopped late does not remove the one that replaced it."""

        class _Central:
            name = "same"

        former, successor = _Central(), _Central()
        server = await rpc.create_async_xml_rpc_server(ip_addr=const.CCU_HOST, port=_free_port())
        try:
            server.add_central(central=former)  # type: ignore[arg-type]
            server.add_central(central=successor)  # type: ignore[arg-type]
            server.remove_central(central=former)  # type: ignore[arg-type]
            assert server._centrals["same"].central is successor
        finally:
            await server.stop()


class TestOwnAddress:
    """The backend calls back to the own address."""

    @pytest.mark.asyncio
    async def test_change_is_followed(self, ccu: GodevccuProcess, tmp_path: Path) -> None:
        """After a change of the address the callback server listens on the new one."""
        central = await _create_central(ccu=ccu, storage_directory=tmp_path)
        await central.start()
        try:
            former_server = central._xml_rpc_server
            with patch("aiohomematic.central.central_unit.get_ip_addr", return_value="localhost"):
                assert await central._prepare_callback()
            assert central.callback_ip_addr == "localhost"
            assert central._xml_rpc_server is not former_server
            assert not former_server.started
            # Unknown for the moment: the last known one stays
            with patch("aiohomematic.central.central_unit.get_ip_addr", side_effect=AioHomematicException("dns")):
                assert await central._prepare_callback()
            assert central.callback_ip_addr == "localhost"
        finally:
            await central.stop()

    @pytest.mark.asyncio
    async def test_no_route(self) -> None:
        """No network is reported as an error of the library."""
        with (
            patch.object(socket.socket, "connect", side_effect=OSError("Network is unreachable")),
            pytest.raises(AioHomematicException),
        ):
            await get_ip_addr(host=const.CCU_HOST, port=80)
