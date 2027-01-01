# SPDX-License-Identifier: MIT
# Copyright (c) 2021-2026
"""The scheduler while a connection is down: what still works goes on, what is missed is not made up for."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from aiohomematic.central import (
    BackgroundScheduler,
    CentralConnectionState,
    SchedulerJob,
    scheduler as scheduler_module,
)
from aiohomematic.central.coordinators import ClientCoordinator
from aiohomematic.client import AioJsonRpcAioHttpClient
from aiohomematic.const import CentralState, Interface

# pylint: disable=protected-access


def _client(*, interface: Interface, available: bool = True) -> MagicMock:
    """Return a client whose connection is fine, or which is not available."""
    client = MagicMock()
    client.interface = interface
    client.interface_id = f"ccu-{interface}"
    client.available = available
    client.is_connected = AsyncMock(return_value=available)
    client.is_callback_alive = MagicMock(return_value=True)
    return client


class _Setup:
    """A scheduler with a real connection state and two jobs: the connection check and a hub job."""

    def __init__(self, *, clients: tuple[MagicMock, ...], state: CentralState = CentralState.RUNNING) -> None:
        self.central_info = SimpleNamespace(name="ccu", state=state, available=True)
        self.connection_state = CentralConnectionState()
        self.client_coordinator = MagicMock()
        self.client_coordinator.clients = clients
        self.client_coordinator.poll_clients = clients
        self.client_coordinator.all_clients_active = False
        self.event_bus = MagicMock()
        self.event_bus.publish = AsyncMock()
        self.data_refresher = MagicMock()
        self.data_refresher.load_and_refresh_data_point_data = AsyncMock()
        self.scheduler = BackgroundScheduler(
            central_info=self.central_info,  # type: ignore[arg-type]
            config_provider=MagicMock(),
            client_coordinator=self.client_coordinator,
            connection_state_provider=SimpleNamespace(connection_state=self.connection_state),  # type: ignore[arg-type]
            device_data_refresher=self.data_refresher,
            firmware_data_refresher=MagicMock(),
            event_coordinator=MagicMock(),
            hub_data_fetcher=MagicMock(),
            event_bus_provider=SimpleNamespace(event_bus=self.event_bus),  # type: ignore[arg-type]
        )
        self.calls: list[str] = []
        self.scheduler._scheduler_jobs = [
            SchedulerJob(task=self._job(name=name), run_interval=0) for name in ("_check_connection", "hub_1", "hub_2")
        ]

    async def run(self, *, seconds: float = 0.1) -> None:
        """Run the scheduler for a moment."""
        with (
            patch.object(scheduler_module, "SCHEDULER_NOT_STARTED_SLEEP", 0.01),
            patch.object(scheduler_module, "SCHEDULER_LOOP_SLEEP", 0.01),
        ):
            await self.scheduler.start()
            await asyncio.sleep(seconds)
            await self.scheduler.stop()

    def _job(self, *, name: str) -> Any:
        async def job() -> None:
            self.calls.append(name)

        job.__name__ = name
        return job


async def test_json_issue_is_probed() -> None:
    """Only a successful request ends a JSON-RPC issue, so the scheduler must go on making one."""
    setup = _Setup(clients=(_client(interface=Interface.HMIP_RF),))
    setup.connection_state.add_issue(issuer=MagicMock(spec=AioJsonRpcAioHttpClient), iid="http://ccu")
    assert setup.connection_state.has_json_issue
    with patch.object(scheduler_module, "SCHEDULER_PROBE_INTERVAL", 3600):
        await setup.run()
    assert "_check_connection" in setup.calls
    assert setup.calls.count("hub_1") + setup.calls.count("hub_2") == 1


async def test_probe_reaches_every_job() -> None:
    """A job that is always due and makes no request must not take every probe."""
    setup = _Setup(clients=(_client(interface=Interface.HMIP_RF),))
    setup.connection_state.add_issue(issuer=MagicMock(spec=AioJsonRpcAioHttpClient), iid="http://ccu")
    with patch.object(scheduler_module, "SCHEDULER_PROBE_INTERVAL", 0.02):
        await setup.run(seconds=0.5)
    assert {"hub_1", "hub_2"} <= set(setup.calls)


@pytest.mark.parametrize(("available", "expected"), [(True, True), (False, False)])
async def test_runs_during_the_recovery_of_another_interface(available: bool, expected: bool) -> None:
    """A recovering central stands still only if no interface is left."""
    setup = _Setup(
        clients=(
            _client(interface=Interface.HMIP_RF, available=available),
            _client(interface=Interface.CUXD, available=False),
        ),
        state=CentralState.RECOVERING,
    )
    await setup.run()
    assert bool(setup.calls) is expected


async def test_missed_runs_are_not_made_up_for() -> None:
    """After a pause of a day a job runs once, not every few seconds for hours."""
    now = 1000.0
    with patch.object(scheduler_module, "monotonic", lambda: now):
        job = SchedulerJob(task=AsyncMock(), run_interval=30)
        now += 86400
        assert job.ready
        job.schedule_next_execution()
        assert not job.ready
        now += 29
        job.schedule_next_execution()
        assert job.next_run == 1000.0 + 86400 + 30


async def test_connection_check_without_one_client() -> None:
    """A client that was never created does not hide the loss of another one."""
    healthy, lost = _client(interface=Interface.HMIP_RF), _client(interface=Interface.BIDCOS_RF)
    lost.is_connected = AsyncMock(return_value=False)
    setup = _Setup(clients=(healthy, lost))
    await setup.scheduler._check_connection()
    assert [call.kwargs["event"].interface_id for call in setup.event_bus.publish.await_args_list] == [
        lost.interface_id
    ]


async def test_polling_without_one_client() -> None:
    """A polled interface is polled while another one is down."""
    healthy, lost = _client(interface=Interface.CUXD), _client(interface=Interface.CCU_JACK, available=False)
    setup = _Setup(clients=(healthy, lost))
    await setup.scheduler._refresh_client_data()
    assert [
        call.kwargs["interface"] for call in setup.data_refresher.load_and_refresh_data_point_data.await_args_list
    ] == [Interface.CUXD]


@pytest.mark.parametrize(
    ("clients", "expected"),
    [
        ((_client(interface=Interface.HMIP_RF), _client(interface=Interface.CUXD, available=False)), True),
        ((_client(interface=Interface.HMIP_RF, available=False), _client(interface=Interface.CUXD)), False),
        ((_client(interface=Interface.CUXD),), True),
        ((_client(interface=Interface.CUXD, available=False),), False),
        ((), False),
    ],
)
def test_availability_of_the_backend(clients: tuple[MagicMock, ...], expected: bool) -> None:
    """The hub entities follow the primary client, not a secondary interface."""
    coordinator = ClientCoordinator(
        client_factory=MagicMock(),
        central_info=MagicMock(),
        config_provider=MagicMock(),
        coordinator_provider=MagicMock(),
        event_bus_provider=MagicMock(),
        health_tracker=MagicMock(),
        system_info_provider=MagicMock(),
    )
    coordinator._clients.update({client.interface_id: client for client in clients})
    assert coordinator.available is expected
