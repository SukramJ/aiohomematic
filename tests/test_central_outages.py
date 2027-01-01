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
from unittest.mock import patch

import pytest

from aiohomematic.central import CENTRAL_REGISTRY, CentralConfig, CentralUnit, rpc_server as rpc
from aiohomematic.central.coordinators import connection_recovery
from aiohomematic.central.events import CentralStateChangedEvent
from aiohomematic.client import InterfaceConfig
from aiohomematic.const import (
    STOP_SIGN_OFF_TIMEOUT,
    STOP_STEP_TIMEOUT,
    STOP_TIMEOUT,
    CentralState,
    ClientState,
    Interface,
)
from aiohomematic.exceptions import AioHomematicException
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
    deadline = time.monotonic() + 15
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
        """Home Assistant cancels a setup that takes too long, and sets it up again later."""
        central = await _create_central(ccu=ccu, storage_directory=tmp_path)
        os.kill(ccu._process.pid, signal.SIGSTOP)
        start = asyncio.create_task(central.start())
        await asyncio.sleep(delay)
        start.cancel()
        with pytest.raises(asyncio.CancelledError):
            await start
        _assert_released(central=central)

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
