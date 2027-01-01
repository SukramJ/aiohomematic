# SPDX-License-Identifier: MIT
# Copyright (c) 2021-2026
"""What months of running bring: devices that are built anew, a clock that is set back, values during a start."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from datetime import datetime, timedelta
from typing import Any
from unittest.mock import patch

import pytest

from aiohomematic.central import CentralUnit
from aiohomematic.central.events import DeviceTriggerEvent, SystemStatusChangedEvent
from aiohomematic.client import AioJsonRpcAioHttpClient, CircuitBreaker, CircuitBreakerConfig, CircuitState
from aiohomematic.const import Interface, Parameter, ParameterType
from aiohomematic.model.device import Device
from aiohomematic.model.support import convert_value
from aiohomematic.support import changed_within_seconds
from aiohomematic_test_support import const
from aiohomematic_test_support.factory import FactoryWithClient
from aiohomematic_test_support.mock import get_session_player

_ADDRESS = "VCU2128127"


@pytest.fixture
async def factory() -> AsyncGenerator[FactoryWithClient]:
    """Return a factory for a central with one device."""
    player = await get_session_player(file_name=const.FULL_SESSION_GODEVCCU)
    factory = FactoryWithClient(player=player, address_device_translation={_ADDRESS}, do_mock_client=True)
    try:
        yield factory
    finally:
        factory.cleanup()


def _descriptions(*, central: CentralUnit) -> tuple[Any, ...]:
    """Return the cached descriptions of the device."""
    return tuple(
        description
        for address, description in central.cache_coordinator.device_descriptions.get_device_descriptions(
            interface_id=const.INTERFACE_ID
        ).items()
        if address.split(":")[0] == _ADDRESS
    )


class TestRebuiltDevice:
    """A firmware update, a new pairing or a replacement builds a device anew."""

    @pytest.mark.asyncio
    async def test_delayed_device_is_dropped(self, factory: FactoryWithClient) -> None:
        """A device that waits for the user is no longer offered after it was deleted on the backend."""
        central = await factory.get_default_central()
        try:
            coordinator = central.device_coordinator
            descriptions = _descriptions(central=central)
            await coordinator.delete_device(interface_id=const.INTERFACE_ID, device_address=_ADDRESS)
            coordinator._store_delayed_device_descriptions(
                interface_id=const.INTERFACE_ID, device_descriptions=descriptions
            )
            with patch.object(type(coordinator), "_get_backend_devices", return_value={}):
                await coordinator.delete_devices(
                    interface_id=const.INTERFACE_ID, addresses=tuple(item["ADDRESS"] for item in descriptions)
                )
            assert not coordinator._delayed_device_descriptions.get(const.INTERFACE_ID)
        finally:
            await central.stop()

    @pytest.mark.asyncio
    async def test_failed_initial_value_does_not_hide_devices(self, factory: FactoryWithClient) -> None:
        """An unexpected error while the values are read does not keep the devices from being announced."""
        central = await factory.get_default_central()
        try:
            descriptions = _descriptions(central=central)
            await central.device_coordinator.delete_device(interface_id=const.INTERFACE_ID, device_address=_ADDRESS)
            announced: list[SystemStatusChangedEvent] = []
            with (
                patch.object(Device, "finalize_init", side_effect=RuntimeError("unexpected")),
                patch.object(
                    type(central.event_coordinator),
                    "publish_system_event",
                    lambda _, **kwargs: announced.append(kwargs["system_event"]),
                ),
            ):
                await central.device_coordinator.add_new_devices(
                    interface_id=const.INTERFACE_ID, device_descriptions=descriptions
                )
            assert central.device_registry.has_device(address=_ADDRESS)
            assert "devicesCreated" in [str(event) for event in announced]
        finally:
            await central.stop()

    @pytest.mark.asyncio
    async def test_one_trigger_per_key_press(self, factory: FactoryWithClient) -> None:
        """An automation that toggles must not run once per former life of the device."""
        central = await factory.get_default_central()
        triggers: list[DeviceTriggerEvent] = []
        central.event_bus.subscribe(
            event_type=DeviceTriggerEvent, event_key=None, handler=lambda *, event: triggers.append(event)
        )
        counts: list[tuple[int, int]] = []
        try:
            for _ in range(3):
                triggers.clear()
                await central.event_coordinator.data_point_event(
                    interface_id=const.INTERFACE_ID,
                    channel_address=f"{_ADDRESS}:1",
                    parameter=Parameter.PRESS_SHORT,
                    value=True,
                )
                await asyncio.sleep(0.05)
                counts.append((len(triggers), central.event_bus.get_total_subscription_count()))
                await central.device_coordinator.update_device(interface_id=const.INTERFACE_ID, device_address=_ADDRESS)
                await asyncio.sleep(0.05)
            assert counts[0][0] == 1
            assert counts[1:] == counts[:-1]
        finally:
            await central.stop()


class TestClockSetBack:
    """At the end of the daylight saving time the local time is set back by an hour."""

    @pytest.mark.parametrize(("seconds", "expected_result"), [(-5, True), (-3600, False), (3600, False)])
    def test_changed_within_seconds(self, seconds: int, expected_result: bool) -> None:
        """A change in the future is not recent."""
        assert (
            changed_within_seconds(last_change=datetime.now() + timedelta(seconds=seconds), max_age=10)
            is expected_result
        )

    def test_circuit_breaker(self, no_op_task_scheduler: Any) -> None:
        """An interface that failed before the change is tried again."""
        breaker = CircuitBreaker(
            config=CircuitBreakerConfig(failure_threshold=1, recovery_timeout=30.0),
            interface_id="test",
            task_scheduler=no_op_task_scheduler,
        )
        breaker.record_failure()
        assert not breaker.is_available
        breaker._last_failure_time = datetime.now() + timedelta(hours=1)
        assert breaker.is_available
        assert breaker.state == CircuitState.HALF_OPEN

    @pytest.mark.parametrize("offset", [timedelta(hours=1), timedelta(days=-1, seconds=-1)])
    def test_json_rpc_session(self, offset: timedelta) -> None:
        """A session from before the change, or from yesterday, is renewed."""
        client = AioJsonRpcAioHttpClient.__new__(AioJsonRpcAioHttpClient)
        client._last_session_id_refresh = datetime.now() + offset
        assert not client._has_session_recently_refreshed


class TestValuesDuringStart:
    """The snapshot of all values is older than the devices built from it."""

    @pytest.mark.asyncio
    async def test_event_before_the_device_exists(self, factory: FactoryWithClient) -> None:
        """A window that is opened while the devices are built is not shown as closed until it moves again."""
        central = await factory.get_default_central()
        cache = central.cache_coordinator
        value = {"interface": Interface.BIDCOS_RF, "channel_address": "VCU0000001:1", "parameter": "STATE"}

        async def receive(*, state: bool) -> None:
            await central.event_coordinator.data_point_event(
                interface_id=const.INTERFACE_ID, channel_address="VCU0000001:1", parameter="STATE", value=state
            )

        try:
            await cache.load_all()
            cache.data_cache.add_data(
                interface=Interface.BIDCOS_RF, all_device_data={"BidCos-RF.VCU0000001:1.STATE": False}
            )
            await receive(state=True)
            assert cache.data_cache.get_data(**value) is True

            # From now on the devices exist, and nobody listens in addition
            cache.set_data_cache_initialization_complete()
            await receive(state=False)
            assert cache.data_cache.get_data(**value) is True
        finally:
            await central.stop()


def test_converted_values_keep_their_type() -> None:
    """Equal values of different types are not mixed up by the cache."""
    for value in (1.0, 1, True):
        assert convert_value(value=value, target_type=ParameterType.STRING, value_list=None) == str(value)
