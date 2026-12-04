"""Integration tests for ValueChange.* long polling of system variables against godevccu (openccu mode)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Generator
import contextlib
import time

import pytest

from aiohomematic.central import CentralConfig, CentralUnit
from aiohomematic.client import InterfaceConfig
from aiohomematic.const import CentralState, Interface, OptionalSettings, ScheduleTimerConfig
from aiohomematic.exceptions import ValueChangeException
from aiohomematic_test_support import const

from tests.helpers.godevccu_process import GodevccuProcess, find_godevccu_binary

_CENTRAL_NAME = "test-value-change"
_PRESENCE = "Presence"


@pytest.fixture(scope="module")
def godevccu_value_change(tmp_path_factory: pytest.TempPathFactory) -> Generator[GodevccuProcess]:
    """Run an own godevccu (openccu mode, ephemeral ports) so sysvar writes do not leak into other tests."""
    process = GodevccuProcess(
        binary=find_godevccu_binary(),
        args=[
            "-mode",
            "openccu",
            "-host",
            const.CCU_HOST,
            "-xml-rpc-port",
            "0",
            "-json-rpc-port",
            "0",
            "-username",
            const.CCU_USERNAME,
            "-password",
            const.CCU_PASSWORD,
            "-auth=true",
            "-defaults",
        ],
        work_dir=tmp_path_factory.mktemp("godevccu_value_change"),
    )
    process.start()
    try:
        yield process
    finally:
        process.stop()


@pytest.fixture
async def central_value_change(godevccu_value_change: GodevccuProcess) -> AsyncGenerator[CentralUnit]:
    """Create a central with SYSVAR_VALUE_CHANGE, a huge scan interval and a short maxWait."""
    config = CentralConfig(
        name=_CENTRAL_NAME,
        host=const.CCU_HOST,
        username=const.CCU_USERNAME,
        password=const.CCU_PASSWORD,
        central_id="test-value-change-123",
        interface_configs={
            InterfaceConfig(
                central_name=_CENTRAL_NAME,
                interface=Interface.BIDCOS_RF,
                port=godevccu_value_change.ports["xmlrpc"],
            ),
        },
        json_port=godevccu_value_change.ports["jsonrpc"],
        program_markers=(),
        sysvar_markers=(),
        optional_settings=(OptionalSettings.SYSVAR_VALUE_CHANGE,),
        schedule_timer_config=ScheduleTimerConfig(
            sysvar_value_change_max_wait_ms=1000,
            sysvar_value_change_min_wait_ms=0,
            sys_scan_interval=3600,
        ),
    )
    central = await config.create_central()
    await central.start()
    try:
        yield central
    finally:
        await central.stop()
        await central.cache_coordinator.clear_all()


async def _wait_for(*, predicate: object, timeout: float) -> bool:
    """Wait until the predicate returns True."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():  # type: ignore[operator]
            return True
        await asyncio.sleep(0.05)
    return False


def _presence_dp(central: CentralUnit) -> object:
    return next(dp for dp in central.hub_coordinator.sysvar_data_points if dp.legacy_name == _PRESENCE)


async def _set_presence(central: CentralUnit, *, value: bool) -> None:
    assert await central._json_rpc_client.set_system_variable(legacy_name=_PRESENCE, value=value)


async def _listener_client_id(central: CentralUnit) -> str:
    listener = central._sysvar_value_change_listener
    assert await _wait_for(predicate=lambda: listener._client_id is not None, timeout=10)
    client_id = listener._client_id
    assert client_id is not None
    return client_id


class TestSysvarValueChangeGodevccu:
    """ValueChange long polling end to end against godevccu."""

    async def test_central_reaches_running_and_listener_starts(self, central_value_change: CentralUnit) -> None:
        """The non-direct start reaches RUNNING and starts the listener."""
        central = central_value_change
        assert central.state in (CentralState.RUNNING, CentralState.DEGRADED)
        assert central._sysvar_value_change_listener.is_active

    async def test_pushed_value_arrives_without_scan(self, central_value_change: CentralUnit) -> None:
        """A sysvar written on the backend reaches its data point within 2 s, without a scan."""
        central = central_value_change
        await central.hub_coordinator.fetch_sysvar_data(scheduled=False)
        await _listener_client_id(central)
        dp = _presence_dp(central)
        new_value = not dp.value
        await _set_presence(central, value=new_value)
        assert await _wait_for(predicate=lambda: dp.value is new_value, timeout=2)

    async def test_resubscribe_after_client_vanished(self, central_value_change: CentralUnit) -> None:
        """Unsubscribing the listener's client behind its back: the next change still arrives."""
        central = central_value_change
        await central.hub_coordinator.fetch_sysvar_data(scheduled=False)
        old_client_id = await _listener_client_id(central)
        assert await central._json_rpc_client.unsubscribe_value_changes(client_id=old_client_id)
        listener = central._sysvar_value_change_listener
        assert await _wait_for(
            predicate=lambda: listener._client_id not in (None, old_client_id),
            timeout=5,
        )
        dp = _presence_dp(central)
        new_value = not dp.value
        await _set_presence(central, value=new_value)
        assert await _wait_for(predicate=lambda: dp.value is new_value, timeout=2)

    async def test_stop_unsubscribes(self, central_value_change: CentralUnit) -> None:
        """After stop() the listener's client is gone: unsubscribing it again answers 404."""
        central = central_value_change
        await central.hub_coordinator.fetch_sysvar_data(scheduled=False)
        client_id = await _listener_client_id(central)
        json_client = central._json_rpc_client
        await central._sysvar_value_change_listener.stop()
        with pytest.raises(ValueChangeException) as exc_info:
            await json_client.unsubscribe_value_changes(client_id=client_id)
        assert exc_info.value.code == 404
        with contextlib.suppress(Exception):
            await central._sysvar_value_change_listener.start()
