# SPDX-License-Identifier: MIT
# Copyright (c) 2021-2026
"""Tests for how commands reach the backend: refusals, order, repeated and opposite commands."""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock
from xmlrpc.client import Fault as XmlRpcFault

import pytest

from aiohomematic.client import CommandPriority, CommandThrottle, RequestCoalescer
from aiohomematic.client.circuit_breaker import is_critical_call
from aiohomematic.const import ParamsetKey
from aiohomematic.exceptions import BaseHomematicException, ClientException
from aiohomematic.model.hub import GenericSysvarDataPoint
from aiohomematic_test_support import const
from aiohomematic_test_support.helper import get_prepared_custom_data_point

from tests.test_interface_client_comparison import _create_interface_client, _FakeBackend, _FakeCentral

TEST_DEVICES: set[str] = {
    "VCU0000045",
    "VCU0000144",
    "VCU0000146",
    "VCU1399816",
    "VCU2128127",
    "VCU3574044",
    "VCU9724704",
}

# pylint: disable=protected-access

_FACTORY = pytest.mark.parametrize(
    ("address_device_translation", "do_mock_client", "ignore_devices_on_create", "un_ignore_list"),
    [(TEST_DEVICES, True, None, None)],
)


def _refused() -> ClientException:
    """Return the error of a command the backend refuses."""
    return ClientException("refused")


def _unreachable() -> ClientException:
    """Return the error of a command that is repeated."""
    exc = ClientException("unreachable")
    exc.__cause__ = XmlRpcFault(-1, "device unreachable")
    return exc


async def _event(central: Any, address: str, parameter: str, value: Any) -> None:
    """Report a value."""
    await central.event_coordinator.data_point_event(
        interface_id=const.INTERFACE_ID, channel_address=address, parameter=parameter, value=value
    )


def _replace_backend(mock_client: Any, **kwargs: Any) -> tuple[AsyncMock, AsyncMock]:
    """Replace the write methods of the backend, so that no command is echoed."""
    backend = mock_client._backend
    backend.set_value = AsyncMock(**kwargs)
    backend.put_paramset = AsyncMock(**kwargs)
    return backend.set_value, backend.put_paramset


def _sent(set_value: AsyncMock) -> list[tuple[str, Any]]:
    """Return the parameters and values that reached the backend."""
    return [(c.kwargs["parameter"], c.kwargs["value"]) for c in set_value.await_args_list]


class TestClientCommands:
    """Test the commands of the interface client."""

    @pytest.mark.asyncio
    async def test_newer_command_ends_repetition_of_older_one(self) -> None:
        """A newer command without repetition also ends the repetition of an older one."""
        backend = _FakeBackend()
        client = _create_interface_client(_FakeCentral(), backend)
        sent: list[tuple[str, Any]] = []

        async def set_value(*, channel_address: str, parameter: str, value: Any, rx_mode: Any = None) -> None:
            sent.append((parameter, value))
            if value is True:
                raise _unreachable()

        backend.set_value = set_value  # type: ignore[method-assign]
        older = asyncio.create_task(
            client.set_value(channel_address="dev1:1", paramset_key=ParamsetKey.VALUES, parameter="STATE", value=True)
        )
        while not sent:
            await asyncio.sleep(0)
        await client.set_value(
            channel_address="dev1:1", paramset_key=ParamsetKey.VALUES, parameter="STATE", value=False, retry=False
        )
        assert await asyncio.wait_for(older, timeout=5) == set()
        assert sent == [("STATE", True), ("STATE", False)]

    @pytest.mark.asyncio
    async def test_newer_paramset_ends_repetition_of_single_value(self) -> None:
        """A paramset that contains the parameter ends the repetition of the single value."""
        backend = _FakeBackend()
        client = _create_interface_client(_FakeCentral(), backend)
        sent: list[Any] = []

        async def set_value(*, channel_address: str, parameter: str, value: Any, rx_mode: Any = None) -> None:
            sent.append((parameter, value))
            raise _unreachable()

        backend.set_value = set_value  # type: ignore[method-assign]
        older = asyncio.create_task(
            client.set_value(channel_address="dev1:1", paramset_key=ParamsetKey.VALUES, parameter="LEVEL", value=1.0)
        )
        while not sent:
            await asyncio.sleep(0)
        await client.put_paramset(
            channel_address="dev1:1",
            paramset_key_or_link_address=ParamsetKey.VALUES,
            values={"RAMP_TIME": 1.0, "LEVEL": 0.0},
        )
        await asyncio.wait_for(older, timeout=5)
        assert sent == [("LEVEL", 1.0)]

    @pytest.mark.asyncio
    async def test_non_finite_value_is_refused(self) -> None:
        """A number that is not finite is outside any range."""
        central, backend = _FakeCentral(), _FakeBackend()
        central.paramset_descriptions._raw_paramset_descriptions = {
            "test-BidCos-RF": {
                "dev1:1": {
                    ParamsetKey.VALUES: {"LEVEL": {"TYPE": "FLOAT", "OPERATIONS": 7, "MIN": 0.0, "MAX": 1.0}},
                }
            }
        }
        client = _create_interface_client(central, backend)
        for value in (float("nan"), float("inf")):
            with pytest.raises(BaseHomematicException):
                await client.set_value(
                    channel_address="dev1:1",
                    paramset_key=ParamsetKey.VALUES,
                    parameter="LEVEL",
                    value=value,
                    check_against_pd=True,
                )
        assert backend.calls == []

    @pytest.mark.asyncio
    async def test_refused_command_raises_without_value(self, caplog: pytest.LogCaptureFixture) -> None:
        """A refused command is raised and names the parameter, but not the value."""
        caplog.set_level(logging.DEBUG)
        backend = _FakeBackend()
        client = _create_interface_client(_FakeCentral(), backend)
        backend.set_value = AsyncMock(side_effect=_refused())  # type: ignore[method-assign]
        backend.put_paramset = AsyncMock(side_effect=_refused())  # type: ignore[method-assign]

        with pytest.raises(ClientException) as set_error:
            await client.set_value(
                channel_address="dev1:1", paramset_key=ParamsetKey.VALUES, parameter="CODE", value="13579"
            )
        with pytest.raises(ClientException) as put_error:
            await client.put_paramset(
                channel_address="dev1:1", paramset_key_or_link_address=ParamsetKey.MASTER, values={"CODE": "13579"}
            )
        assert "13579" not in f"{set_error.value}{put_error.value}{caplog.text}"


class TestModelCommands:
    """Test commands of data points with the real interface client and a backend that does not answer with events."""

    @_FACTORY
    async def test_blind_is_opened_after_unconfirmed_close(self, central_client_factory_with_homegear_client) -> None:
        """A blind reported as open is opened again, if it was told to close in the meantime."""
        central, mock_client, _ = central_client_factory_with_homegear_client
        blind = cast(Any, get_prepared_custom_data_point(central, "VCU0000144", 1))
        await _event(central, "VCU0000144:1", "LEVEL", 1.0)
        await _event(central, "VCU0000144:1", "LEVEL_SLATS", 1.0)
        set_value, _ = _replace_backend(mock_client)
        await blind.close()
        assert set_value.await_count == 1
        await blind.open()
        assert set_value.await_count == 2

    @_FACTORY
    async def test_cover_rolls_back_at_once(self, central_client_factory_with_homegear_client) -> None:
        """A refused close raises and leaves the cover as reported."""
        central, mock_client, _ = central_client_factory_with_homegear_client
        cover = cast(Any, get_prepared_custom_data_point(central, "VCU0000045", 1))
        await _event(central, "VCU0000045:1", "LEVEL", 1.0)
        _replace_backend(mock_client, side_effect=_refused())
        with pytest.raises(BaseHomematicException):
            await cover.close()
        assert cover.is_closed is False
        assert cover.current_position == 100

    @_FACTORY
    async def test_garage_mode_is_kept_after_refused_command(self, central_client_factory_with_homegear_client) -> None:
        """A refused door command does not change the shown mode."""
        central, mock_client, _ = central_client_factory_with_homegear_client
        garage = cast(Any, get_prepared_custom_data_point(central, "VCU3574044", 1))
        await _event(central, "VCU3574044:1", "DOOR_STATE", 0)
        mode = garage._dp_door_mode.value
        _replace_backend(mock_client, side_effect=_refused())
        with pytest.raises(BaseHomematicException):
            await garage.open()
        assert garage._dp_door_mode.value == mode

    @_FACTORY
    async def test_light_off_after_unconfirmed_on(self, central_client_factory_with_homegear_client) -> None:
        """A light reported as off is turned off, if it was told to turn on in the meantime."""
        central, mock_client, _ = central_client_factory_with_homegear_client
        light = cast(Any, get_prepared_custom_data_point(central, "VCU1399816", 4))
        await _event(central, "VCU1399816:4", "LEVEL", 0.0)
        set_value, put_paramset = _replace_backend(mock_client)
        await light.turn_on()
        count = set_value.await_count + put_paramset.await_count
        assert count == 1
        await _event(central, "VCU1399816:4", "LEVEL", 0.0)
        await light.turn_off()
        assert set_value.await_count + put_paramset.await_count == 2

    @_FACTORY
    async def test_lock_raises(self, central_client_factory_with_homegear_client) -> None:
        """A refused lock command raises."""
        central, mock_client, _ = central_client_factory_with_homegear_client
        lock = cast(Any, get_prepared_custom_data_point(central, "VCU9724704", 1))
        _replace_backend(mock_client, side_effect=_refused())
        with pytest.raises(BaseHomematicException):
            await lock.lock()

    @_FACTORY
    async def test_lock_state_without_valid_value(self, central_client_factory_with_homegear_client) -> None:
        """A value that is neither true nor false leaves the lock state unknown."""
        central, _, _ = central_client_factory_with_homegear_client
        lock = cast(Any, get_prepared_custom_data_point(central, "VCU0000146", 1))
        assert lock.is_locked is None
        await _event(central, "VCU0000146:1", "STATE", False)
        assert lock.is_locked is True
        for value in ("garbage", None, 2, float("nan")):
            await _event(central, "VCU0000146:1", "STATE", value)
            assert lock.is_locked is None
        await _event(central, "VCU0000146:1", "STATE", True)
        assert lock.is_locked is False

    @_FACTORY
    async def test_permission_is_revoked_before_grant_is_reported(
        self, central_client_factory_with_homegear_client
    ) -> None:
        """A permission just granted can be revoked, although the report still shows it as not granted."""
        central, mock_client, _ = central_client_factory_with_homegear_client
        permission = cast(Any, get_prepared_custom_data_point(central, "VCU9724704", 2))
        await _event(central, "VCU9724704:2", "STATE", 0)
        set_value, put_paramset = _replace_backend(mock_client)
        await permission.turn_on()
        assert set_value.await_count + put_paramset.await_count == 1
        await permission.turn_off()
        assert set_value.await_count + put_paramset.await_count == 2

    @_FACTORY
    async def test_repeated_command_is_sent_once(self, central_client_factory_with_homegear_client) -> None:
        """Identical commands do not cause further telegrams while the first is unconfirmed."""
        central, mock_client, _ = central_client_factory_with_homegear_client
        cover = cast(Any, get_prepared_custom_data_point(central, "VCU0000045", 1))
        await _event(central, "VCU0000045:1", "LEVEL", 1.0)
        set_value, _ = _replace_backend(mock_client)
        for _ in range(3):
            await cover.close()
        assert _sent(set_value) == [("LEVEL", 0.0)]

    @_FACTORY
    async def test_switch_off_after_unconfirmed_on(self, central_client_factory_with_homegear_client) -> None:
        """An off that directly follows an on is sent, also when a report shows off in between."""
        central, mock_client, _ = central_client_factory_with_homegear_client
        switch = cast(Any, get_prepared_custom_data_point(central, "VCU2128127", 4))
        await _event(central, "VCU2128127:4", "STATE", 0)
        set_value, _ = _replace_backend(mock_client)
        await switch.turn_on()
        await _event(central, "VCU2128127:4", "STATE", 0)
        await switch.turn_off()
        assert _sent(set_value) == [("STATE", True), ("STATE", False)]

    @_FACTORY
    async def test_switch_stays_off_when_on_time_is_refused(self, central_client_factory_with_homegear_client) -> None:
        """A switch is not turned on without a limit when its on_time is refused."""
        central, mock_client, _ = central_client_factory_with_homegear_client
        switch = central.query_facade.get_generic_data_point(channel_address="VCU2128127:4", parameter="STATE")
        await _event(central, "VCU2128127:4", "STATE", 0)
        set_value, _ = _replace_backend(mock_client, side_effect=_refused())
        with pytest.raises(BaseHomematicException):
            await switch.turn_on(on_time=5)
        assert [parameter for parameter, _ in _sent(set_value)] == ["ON_TIME"]

    @_FACTORY
    async def test_switch_stays_off_when_turned_off_during_on_time(
        self, central_client_factory_with_homegear_client
    ) -> None:
        """An off issued while the on_time is being sent is the last command."""
        central, mock_client, _ = central_client_factory_with_homegear_client
        switch = central.query_facade.get_generic_data_point(channel_address="VCU2128127:4", parameter="STATE")
        await _event(central, "VCU2128127:4", "STATE", 0)
        release = asyncio.Event()

        async def set_value_slow(**kwargs: Any) -> None:
            if kwargs["parameter"] == "ON_TIME":
                await release.wait()

        set_value, _ = _replace_backend(mock_client, side_effect=set_value_slow)
        turn_on = asyncio.create_task(switch.turn_on(on_time=5))
        while not set_value.await_count:
            await asyncio.sleep(0)
        await switch.turn_off()
        release.set()
        await turn_on
        assert _sent(set_value)[-1] == ("STATE", False)


class TestSystemVariable:
    """Test writing system variables."""

    @staticmethod
    def _create(*, client: Any) -> Any:
        """Return a system variable with the client."""
        dp = MagicMock(spec=GenericSysvarDataPoint)
        dp._legacy_name = "armed"
        dp._data_type = None
        dp._primary_client_provider = SimpleNamespace(primary_client=client)
        dp._write_unconfirmed_value = MagicMock()
        return dp

    @pytest.mark.asyncio
    @pytest.mark.parametrize("client", [None, SimpleNamespace(set_system_variable=AsyncMock(return_value=False))])
    async def test_refused(self, client: Any) -> None:
        """A value that was not written raises and is not shown."""
        dp = self._create(client=client)
        with pytest.raises(ClientException):
            await GenericSysvarDataPoint.send_variable(dp, value=True)
        dp._write_unconfirmed_value.assert_not_called()

    @pytest.mark.asyncio
    async def test_written(self) -> None:
        """A written value is shown."""
        dp = self._create(client=SimpleNamespace(set_system_variable=AsyncMock(return_value=True)))
        await GenericSysvarDataPoint.send_variable(dp, value=True)
        dp._write_unconfirmed_value.assert_called_once()


class TestThrottleOrder:
    """Test the order of throttled commands."""

    @pytest.mark.asyncio
    async def test_burst_keeps_order_per_address(self) -> None:
        """A command downgraded in a burst is still sent before a newer one for the same address."""
        throttle = CommandThrottle(interface_id="test", interval=0.05, burst_threshold=2, burst_window=0.02)
        order: list[str] = []

        async def send(name: str, address: str) -> None:
            await throttle.acquire(priority=CommandPriority.HIGH, device_address=address)
            order.append(name)

        try:
            tasks = [
                asyncio.create_task(send(name, address))
                for name, address in (("a", "x:1"), ("b", "x:2"), ("old", "y:1"))
            ]
            await asyncio.sleep(0.03)
            tasks.append(asyncio.create_task(send("new", "y:1")))
            await asyncio.wait_for(asyncio.gather(*tasks), timeout=5)
        finally:
            throttle.stop()
        assert throttle.burst_count == 1
        assert order.index("old") < order.index("new")


class TestCoalescerCancellation:
    """Test cancelled callers of a shared request."""

    @pytest.mark.asyncio
    async def test_cancelled_executor(self) -> None:
        """A waiting caller executes the request when the first one is cancelled."""
        coalescer = RequestCoalescer()
        blocker = asyncio.Event()
        calls = 0

        async def executor() -> int:
            nonlocal calls
            calls += 1
            if calls == 1:
                await blocker.wait()
            await asyncio.sleep(0.01)
            return calls

        first = asyncio.create_task(coalescer.execute(key="k", executor=executor))
        await asyncio.sleep(0)
        waiters = [asyncio.create_task(coalescer.execute(key="k", executor=executor)) for _ in range(2)]
        await asyncio.sleep(0.01)
        first.cancel()
        assert await asyncio.wait_for(asyncio.gather(*waiters), timeout=1) == [2, 2]
        assert first.cancelled()
        assert coalescer.pending_count == 0

    @pytest.mark.asyncio
    async def test_cancelled_waiter(self) -> None:
        """A cancelled waiting caller does not affect the request."""
        coalescer = RequestCoalescer()
        release = asyncio.Event()

        async def executor() -> int:
            await release.wait()
            return 1

        first, second, third = (asyncio.create_task(coalescer.execute(key="k", executor=executor)) for _ in range(3))
        await asyncio.sleep(0.01)
        second.cancel()
        await asyncio.sleep(0)
        release.set()
        assert await asyncio.wait_for(asyncio.gather(first, third), timeout=1) == [1, 1]
        assert second.cancelled()


@pytest.mark.asyncio
@pytest.mark.parametrize("priority", [CommandPriority.CRITICAL, CommandPriority.HIGH])
async def test_only_critical_commands_are_marked_for_the_circuit_breaker(priority: CommandPriority) -> None:
    """Test that a critical command, and no other, may pass an open circuit breaker."""
    seen: list[bool] = []

    class _Backend(_FakeBackend):
        """Backend that notes whether a call is critical."""

        async def put_paramset(self, **kwargs: Any) -> None:
            seen.append(is_critical_call())

        async def set_value(self, **kwargs: Any) -> None:
            seen.append(is_critical_call())

    client = _create_interface_client(central=_FakeCentral(), backend=_Backend())
    await client.set_value(
        channel_address="VCU0000001:1",
        paramset_key=ParamsetKey.VALUES,
        parameter="STATE",
        value=True,
        wait_for_callback=None,
        priority=priority,
    )
    await client.put_paramset(
        channel_address="VCU0000001:1",
        paramset_key_or_link_address=ParamsetKey.VALUES,
        values={"STATE": True, "ON_TIME": 1.0},
        wait_for_callback=None,
        priority=priority,
    )
    assert seen == [priority == CommandPriority.CRITICAL] * 2
    assert is_critical_call() is False
