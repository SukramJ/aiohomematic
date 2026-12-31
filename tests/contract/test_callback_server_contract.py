# SPDX-License-Identifier: MIT
# Copyright (c) 2021-2026
"""
Contract tests for the callback server.

STABILITY GUARANTEE
-------------------
- The callback server only acts on calls that carry the callback id this library gave the
  backend, never the plain interface id.
- Everything behind the server works with the interface id.
- GET /health tells whether the server runs and nothing about the centrals.
- The callable methods are a fixed list.
- Device callbacks cannot hold up events.
"""

import asyncio
from collections.abc import AsyncGenerator
import logging
from typing import Any
from unittest.mock import AsyncMock, MagicMock
import xmlrpc.client

import aiohttp
import pytest

from aiohomematic.central import rpc_server as rpc
from aiohomematic.central.rpc_server import AsyncXmlRpcServer

CENTRAL_NAME = "contract-central"
INTERFACE_ID = f"{CENTRAL_NAME}-HmIP-RF"
CALLBACK_ID = f"{INTERFACE_ID}-0123456789abcdef"

EXPECTED_METHODS = [
    "deleteDevices",
    "error",
    "event",
    "listDevices",
    "newDevices",
    "readdedDevice",
    "replaceDevice",
    "system.listMethods",
    "system.multicall",
    "updateDevice",
]


@pytest.fixture
def central() -> MagicMock:
    """Return a central with one interface."""
    mock = MagicMock()
    mock.name = CENTRAL_NAME
    mock.client_coordinator.has_client.side_effect = lambda interface_id: interface_id == INTERFACE_ID
    mock.cache_coordinator.callback_id_store.get_interface_id.side_effect = lambda callback_id: (
        INTERFACE_ID if callback_id == CALLBACK_ID else None
    )
    mock.event_coordinator.data_point_event = AsyncMock()
    mock.device_coordinator.list_devices.return_value = []
    for name in (
        "add_new_devices",
        "delete_devices",
        "readd_device",
        "refresh_device_link_peers",
        "replace_device",
        "update_device",
    ):
        setattr(mock.device_coordinator, name, AsyncMock())
    return mock


@pytest.fixture
async def server(central: MagicMock) -> AsyncGenerator[AsyncXmlRpcServer]:
    """Return a running server with the central."""
    AsyncXmlRpcServer._instances.clear()
    instance = AsyncXmlRpcServer(ip_addr="127.0.0.1", port=0)
    await instance.start()
    instance.add_central(central=central)
    yield instance
    await instance.stop()
    AsyncXmlRpcServer._instances.clear()


def _url(*, server: AsyncXmlRpcServer, path: str = "/") -> str:
    return f"http://127.0.0.1:{server.listen_port}{path}"


async def _post(*, server: AsyncXmlRpcServer, data: Any, headers: dict[str, str] | None = None) -> tuple[int, bytes]:
    """Send a request without the default Content-Type, like HmIP-RF does."""
    async with (
        aiohttp.ClientSession(skip_auto_headers=("Content-Type",)) as session,
        session.post(_url(server=server), data=data, headers=headers) as response,
    ):
        return response.status, await response.read()


async def _call(*, server: AsyncXmlRpcServer, method: str, params: tuple[Any, ...]) -> Any:
    status, body = await _post(server=server, data=xmlrpc.client.dumps(params, methodname=method).encode())
    assert status == 200
    return xmlrpc.client.loads(body)[0][0]


def _wait_for(*, event: asyncio.Event) -> Any:
    """Return a handler that ends when the event is set."""

    async def _handler(**kwargs: Any) -> None:
        await event.wait()

    return _handler


async def _settle() -> None:
    await asyncio.sleep(0.05)


class TestCallbackIdContract:
    """Only the callback id identifies the backend."""

    async def test_callback_id_is_translated(self, server: AsyncXmlRpcServer, central: MagicMock) -> None:
        """CONTRACT: An event under the callback id arrives with the interface id."""
        await _call(server=server, method="event", params=(CALLBACK_ID, "VCU1:1", "STATE", True))
        await _settle()
        central.event_coordinator.data_point_event.assert_awaited_once_with(
            interface_id=INTERFACE_ID, channel_address="VCU1:1", parameter="STATE", value=True
        )

    async def test_health_tells_nothing_about_centrals(self, server: AsyncXmlRpcServer) -> None:
        """CONTRACT: /health contains neither names, addresses nor counters."""
        async with aiohttp.ClientSession() as session, session.get(_url(server=server, path="/health")) as response:
            assert response.status == 200
            assert await response.json() == {"status": "healthy", "started": True}

    async def test_plain_interface_id_is_refused(self, server: AsyncXmlRpcServer, central: MagicMock) -> None:
        """CONTRACT: The interface id is not enough to deliver callbacks."""
        await _call(server=server, method="event", params=(INTERFACE_ID, "VCU1:1", "STATE", True))
        await _call(server=server, method="deleteDevices", params=(INTERFACE_ID, ["VCU1"]))
        assert await _call(server=server, method="listDevices", params=(INTERFACE_ID,)) == []
        await _settle()
        central.event_coordinator.data_point_event.assert_not_called()
        central.device_coordinator.delete_devices.assert_not_called()
        central.device_coordinator.list_devices.assert_not_called()

    async def test_pong_carries_the_interface_id(self, server: AsyncXmlRpcServer, central: MagicMock) -> None:
        """CONTRACT: The id inside the value of a PONG is translated as well, a foreign one is not."""
        await _call(server=server, method="event", params=(CALLBACK_ID, "CENTRAL", "PONG", f"{CALLBACK_ID}#token"))
        await _call(server=server, method="event", params=(CALLBACK_ID, "CENTRAL", "PONG", "other-id#token"))
        await _settle()
        values = [call.kwargs["value"] for call in central.event_coordinator.data_point_event.await_args_list]
        assert values == [f"{INTERFACE_ID}#token", "other-id#token"]


class TestMethodsContract:
    """The set of callable methods is fixed."""

    async def test_batch_limits(self, server: AsyncXmlRpcServer, monkeypatch: pytest.MonkeyPatch) -> None:
        """CONTRACT: Oversized batches are refused as a whole."""
        monkeypatch.setattr(rpc, "MAX_RPC_MULTICALL_CALLS", 3, raising=False)
        call = {"methodName": "event", "params": [CALLBACK_ID, "VCU1:1", "STATE", True]}
        assert await _call(server=server, method="system.multicall", params=([call] * 3,)) == [[True]] * 3
        with pytest.raises(xmlrpc.client.Fault):
            await _call(server=server, method="system.multicall", params=([call] * 4,))

    async def test_batch_without_nested_batch_and_list_devices(
        self, server: AsyncXmlRpcServer, central: MagicMock
    ) -> None:
        """CONTRACT: Calls with their own answer are no part of a batch, the others are carried out."""
        nested = {"methodName": "system.multicall", "params": [[]]}
        list_devices = {"methodName": "listDevices", "params": [CALLBACK_ID]}
        event = {"methodName": "event", "params": [CALLBACK_ID, "VCU1:1", "STATE", True]}
        result = await _call(server=server, method="system.multicall", params=([nested, list_devices, event],))
        assert [entry["faultCode"] for entry in result[:2]] == [-32601, -32601]
        assert result[2] == [True]
        central.device_coordinator.list_devices.assert_not_called()

    async def test_list_methods(self, server: AsyncXmlRpcServer) -> None:
        """CONTRACT: Exactly the methods of the callback interface are offered."""
        assert await _call(server=server, method="system.listMethods", params=(CALLBACK_ID,)) == EXPECTED_METHODS

    async def test_other_methods_are_unknown(self, server: AsyncXmlRpcServer) -> None:
        """CONTRACT: Methods of the implementation are not callable."""
        with pytest.raises(xmlrpc.client.Fault) as exc_info:
            await _call(server=server, method="cancel_background_tasks", params=())
        assert exc_info.value.faultCode == -32601


class TestDeviceCallbacksContract:
    """Device callbacks are bounded and do not get in the way of events."""

    async def test_equal_waiting_calls_are_merged(self, server: AsyncXmlRpcServer, central: MagicMock) -> None:
        """CONTRACT: A repeated notification runs once more after the running one, not as often as it was sent."""
        release = asyncio.Event()
        central.device_coordinator.update_device = AsyncMock(side_effect=_wait_for(event=release))
        for _ in range(28):
            await _call(server=server, method="updateDevice", params=(CALLBACK_ID, "VCU1", 0))
        running = central.device_coordinator.update_device.call_count
        release.set()
        await _settle()
        assert running == 1
        assert central.device_coordinator.update_device.call_count == 2

    async def test_events_pass_while_device_callbacks_wait(
        self, server: AsyncXmlRpcServer, central: MagicMock, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """CONTRACT: With all device callbacks used up, an event is still delivered."""
        monkeypatch.setattr(rpc, "MAX_RPC_DEVICE_TASKS", 20, raising=False)
        monkeypatch.setattr(rpc, "MAX_RPC_BACKGROUND_TASKS", 20)
        release = asyncio.Event()
        central.device_coordinator.update_device = AsyncMock(side_effect=_wait_for(event=release))
        for number in range(30):
            await _call(server=server, method="updateDevice", params=(CALLBACK_ID, f"VCU{number}", 0))
        await _call(server=server, method="event", params=(CALLBACK_ID, "VCU1:1", "STATE", True))
        await _settle()
        central.event_coordinator.data_point_event.assert_awaited_once()
        release.set()

    async def test_invalid_addresses_are_dropped(self, server: AsyncXmlRpcServer, central: MagicMock) -> None:
        """CONTRACT: Only entries with the form of an address are passed on."""
        await _call(
            server=server,
            method="newDevices",
            params=(
                CALLBACK_ID,
                [
                    {"ADDRESS": "000A1B2C3D4E5F", "TYPE": "HmIP-PS"},
                    {"ADDRESS": "*VCU0000001", "TYPE": "HM-Sec-SD-Team"},
                    {"ADDRESS": "x" * 500, "TYPE": "HmIP-PS"},
                    {"ADDRESS": "line\nbreak", "TYPE": "HmIP-PS"},
                    {"TYPE": "HmIP-PS"},
                ],
            ),
        )
        await _call(server=server, method="deleteDevices", params=(CALLBACK_ID, ["VCU1", "VCU1:1", "a b"]))
        await _settle()
        descriptions = central.device_coordinator.add_new_devices.await_args.kwargs["device_descriptions"]
        assert [desc["ADDRESS"] for desc in descriptions] == ["000A1B2C3D4E5F", "*VCU0000001"]
        assert central.device_coordinator.delete_devices.await_args.kwargs["addresses"] == ("VCU1", "VCU1:1")


class TestRequestContract:
    """Requests that cannot come from a backend are refused."""

    async def test_body_is_awaited_for_a_limited_time(
        self, server: AsyncXmlRpcServer, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """CONTRACT: A request whose body does not arrive is ended."""
        monkeypatch.setattr(rpc, "_BODY_TIMEOUT", 0.1, raising=False)
        reader, writer = await asyncio.open_connection("127.0.0.1", server.listen_port)
        writer.write(b"POST / HTTP/1.1\r\nHost: x\r\nContent-Length: 100\r\n\r\n<")
        try:
            async with asyncio.timeout(2):
                status_line = await reader.readline()
        finally:
            writer.close()
        assert b" 408 " in status_line

    @pytest.mark.parametrize("header", ["Origin", "Sec-Fetch-Site"])
    async def test_browser_requests_are_refused(
        self, server: AsyncXmlRpcServer, central: MagicMock, header: str
    ) -> None:
        """CONTRACT: Requests sent by a web page get 403 and nothing is carried out."""
        data = xmlrpc.client.dumps((CALLBACK_ID, "VCU1:1", "STATE", True), methodname="event").encode()
        status, _ = await _post(server=server, data=data, headers={header: "null"})
        await _settle()
        assert status == 403
        central.event_coordinator.data_point_event.assert_not_called()

    async def test_compressed_body_is_refused(self, server: AsyncXmlRpcServer) -> None:
        """CONTRACT: No backend compresses its requests."""
        status, _ = await _post(server=server, data=b"x", headers={"Content-Encoding": "gzip"})
        assert status == 415

    async def test_document_type_is_refused(self, server: AsyncXmlRpcServer) -> None:
        """CONTRACT: A document type declaration gets 400."""
        body = xmlrpc.client.dumps((), methodname="system.listMethods").encode()
        document = body.replace(b"<methodCall>", b'<!DOCTYPE m [<!ENTITY a "b">]><methodCall>', 1)
        assert document != body
        status, _ = await _post(server=server, data=document)
        assert status == 400

    async def test_large_body(self, server: AsyncXmlRpcServer, caplog: pytest.LogCaptureFixture) -> None:
        """CONTRACT: A body above the limit gets 413 without a traceback; a large one below is parsed."""
        status, _ = await _post(server=server, data=b"x" * (11 * 1024 * 1024))
        assert status == 413
        assert not [record for record in caplog.records if record.exc_info]

        event = {"methodName": "event", "params": [CALLBACK_ID, "VCU1:1", "STATE", True]}
        calls = [event] * 2000
        assert len(xmlrpc.client.dumps((calls,))) > 256 * 1024
        assert await _call(server=server, method="system.multicall", params=(calls,)) == [[True]] * 2000

    async def test_number_of_requests_per_peer(
        self, server: AsyncXmlRpcServer, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """CONTRACT: Requests in progress are limited, and the places are free again afterwards."""
        monkeypatch.setattr(rpc, "_MAX_REQUESTS_PER_PEER", 1, raising=False)
        body = xmlrpc.client.dumps((), methodname="system.listMethods").encode()
        _, writer = await asyncio.open_connection("127.0.0.1", server.listen_port)
        writer.write(b"POST / HTTP/1.1\r\nHost: x\r\nContent-Length: 100\r\n\r\n<")
        await writer.drain()
        await _settle()
        assert (await _post(server=server, data=body))[0] == 503
        writer.close()
        await _settle()
        assert (await _post(server=server, data=body))[0] == 200


class TestLoggingContract:
    """Text of a peer cannot shape or flood the log."""

    async def test_messages_of_the_backend(self, server: AsyncXmlRpcServer, caplog: pytest.LogCaptureFixture) -> None:
        """CONTRACT: Error messages are escaped and cut."""
        await _call(server=server, method="error", params=(CALLBACK_ID, "1", "first\nsecond" + "x" * 5000))
        messages = [record.getMessage() for record in caplog.records if record.levelno >= logging.WARNING]
        assert len(messages) == 1
        assert "\n" not in messages[0]
        assert len(messages[0]) < 500

    async def test_unknown_ids(self, server: AsyncXmlRpcServer, caplog: pytest.LogCaptureFixture) -> None:
        """CONTRACT: Unknown ids are escaped, cut and logged once per interval."""
        for number in range(3):
            await _call(
                server=server, method="event", params=(f"unknown\n{number}" + "x" * 5000, "VCU1:1", "STATE", True)
            )
        messages = [record.getMessage() for record in caplog.records if record.levelno >= logging.WARNING]
        assert len(messages) == 1
        assert "\n" not in messages[0]
        assert len(messages[0]) < 300
