# SPDX-License-Identifier: MIT
# Copyright (c) 2021-2026
"""Tests for the limits and the data handling of the XML-RPC client."""

import asyncio
from collections.abc import Callable, Iterator
import contextlib
import gzip
import logging
import socket
import threading
import time
from typing import Any
import xmlrpc.client

import pytest

from aiohomematic import central as hmcu
from aiohomematic.client import CircuitState, circuit_breaker, rpc_proxy
from aiohomematic.client.rpc_proxy import AioXmlRpcProxy
from aiohomematic.exceptions import (
    AuthFailure,
    BaseHomematicException,
    CircuitBreakerOpenException,
    ClientException,
    NoConnectionException,
)


def _proxy(
    port: int = 1, *, timeout: float | None = 5, state: hmcu.CentralConnectionState | None = None
) -> AioXmlRpcProxy:
    return AioXmlRpcProxy(
        max_workers=1,
        interface_id="if1",
        connection_state=state or hmcu.CentralConnectionState(),
        uri=f"http://127.0.0.1:{port}",
        headers=[],
        timeout=timeout,
    )


@contextlib.contextmanager
def _raw_server(handler: Callable[[socket.socket], None]) -> Iterator[int]:
    """Answer every connection with the handler, in threads of their own."""
    server = socket.create_server(("127.0.0.1", 0))

    def serve(conn: socket.socket) -> None:
        with contextlib.suppress(OSError), conn:
            handler(conn)

    def accept() -> None:
        with contextlib.suppress(OSError):
            while True:
                conn, _ = server.accept()
                threading.Thread(target=serve, args=(conn,), daemon=True).start()

    threading.Thread(target=accept, daemon=True).start()
    try:
        yield server.getsockname()[1]
    finally:
        server.close()


def _read_request(conn: socket.socket) -> str:
    """Read one request and return its method name."""
    data = b""
    while b"</methodCall>" not in data:
        if not (chunk := conn.recv(65536)):
            raise OSError("closed")
        data += chunk
    return data.split(b"<methodName>")[1].split(b"</methodName>")[0].decode()


def _http(body: bytes, *headers: str, status: str = "200 OK") -> bytes:
    head = [f"HTTP/1.1 {status}", "Content-Type: text/xml", f"Content-Length: {len(body)}", *headers, "", ""]
    return "\r\n".join(head).encode() + body


class TestAnswers:
    """Tests for size and time of an answer."""

    @pytest.mark.asyncio
    async def test_connection_is_reused(self) -> None:
        """Several calls share one connection, compressed or not."""
        connections: list[int] = []
        body = xmlrpc.client.dumps(("ok",), methodresponse=True).encode()

        def handler(conn: socket.socket) -> None:
            connections.append(1)
            while True:
                _read_request(conn)
                conn.sendall(_http(body))
                _read_request(conn)
                conn.sendall(_http(gzip.compress(body), "Content-Encoding: gzip"))

        with _raw_server(handler) as port:
            proxy = _proxy(port)
            assert [await proxy.getVersion() for _ in range(4)] == ["ok"] * 4
            await proxy.stop()
        assert len(connections) == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize("part", ["header", "body"])
    async def test_dripping_answer_ends(self, monkeypatch: pytest.MonkeyPatch, part: str) -> None:
        """An answer that arrives byte by byte ends at the total time of the call."""
        monkeypatch.setattr(rpc_proxy, "XML_RPC_TOTAL_TIMEOUT_FACTOR", 2)

        def handler(conn: socket.socket) -> None:
            _read_request(conn)
            if part == "body":
                conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 1000\r\n\r\n")
            for _ in range(60):
                conn.sendall(b"H" if part == "header" else b" ")
                time.sleep(0.1)

        with _raw_server(handler) as port:
            proxy = _proxy(port, timeout=0.5)
            started = time.monotonic()
            with pytest.raises(NoConnectionException):
                await proxy.getVersion()
            assert 0.8 < time.monotonic() - started < 2.5
            await proxy.stop()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("compressed", [False, True])
    async def test_too_large_answer(self, monkeypatch: pytest.MonkeyPatch, compressed: bool) -> None:
        """An answer above the limit is an error, counted after decompression."""
        monkeypatch.setattr(rpc_proxy, "MAX_XML_RPC_RESPONSE_SIZE", 100_000)
        body = xmlrpc.client.dumps(("x" * 200_000,), methodresponse=True).encode()

        def handler(conn: socket.socket) -> None:
            _read_request(conn)
            conn.sendall(_http(gzip.compress(body), "Content-Encoding: gzip") if compressed else _http(body))

        with _raw_server(handler) as port:
            proxy = _proxy(port)
            with pytest.raises(ClientException):
                await proxy.getVersion()
            await proxy.stop()


class TestQueue:
    """Tests for the queue of the worker thread."""

    @pytest.mark.asyncio
    async def test_cancelled_call_is_not_sent(self) -> None:
        """A call that waits for the worker is dropped when its caller is gone."""
        seen: list[str] = []
        release = threading.Event()
        body = xmlrpc.client.dumps((True,), methodresponse=True).encode()

        def handler(conn: socket.socket) -> None:
            while True:
                seen.append(_read_request(conn))
                release.wait(5)
                conn.sendall(_http(body))

        with _raw_server(handler) as port:
            proxy = _proxy(port)
            first = asyncio.create_task(proxy.first())
            while not seen:
                await asyncio.sleep(0.01)
            second = asyncio.create_task(proxy.second())
            await asyncio.sleep(0.05)
            second.cancel()
            await asyncio.wait([second])
            release.set()
            assert await first is True
            assert await proxy.third() is True
            await proxy.stop()
        assert seen == ["first", "third"]

    @pytest.mark.asyncio
    async def test_stop_does_not_wait_for_a_hanging_call(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """stop() returns although the peer keeps the call open."""
        monkeypatch.setattr(rpc_proxy, "XML_RPC_STOP_TIMEOUT", 1)

        def handler(conn: socket.socket) -> None:
            _read_request(conn)
            time.sleep(6)

        with _raw_server(handler) as port:
            proxy = _proxy(port, timeout=6)
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(proxy.getVersion(), timeout=0.2)
            started = time.monotonic()
            await proxy.stop()
            assert time.monotonic() - started < 3

    @pytest.mark.asyncio
    async def test_stop_ends_a_hanging_call(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """stop() closes the connection: the worker thread ends, and the call is not sent again."""
        monkeypatch.setattr(rpc_proxy, "XML_RPC_STOP_TIMEOUT", 0.2)
        closed_after: list[float] = []

        def handler(conn: socket.socket) -> None:
            _read_request(conn)
            started = time.monotonic()
            conn.settimeout(5)
            with contextlib.suppress(OSError):
                conn.recv(1)
            closed_after.append(time.monotonic() - started)

        with _raw_server(handler) as port:
            proxy = _proxy(port, timeout=6)
            call = asyncio.create_task(proxy.getVersion())
            await asyncio.sleep(0.1)
            await proxy.stop()
            with pytest.raises(BaseHomematicException):
                await asyncio.wait_for(call, timeout=2)
            await asyncio.sleep(0.2)
        assert len(closed_after) == 1
        assert closed_after[0] < 2


class TestErrors:
    """Tests for HTTP errors and the circuit breaker."""

    @pytest.mark.asyncio
    async def test_critical_call_passes_an_open_breaker(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A critical call is sent while the breaker is open, and its success starts the recovery."""
        sent: list[str] = []

        def request(self: Any, methodname: str, params: Any) -> bool:
            sent.append(methodname)
            return True

        monkeypatch.setattr(xmlrpc.client.ServerProxy, "_ServerProxy__request", request)
        proxy = _proxy()
        for _ in range(5):
            proxy.circuit_breaker.record_failure()
        assert proxy.circuit_breaker.state == CircuitState.OPEN
        with pytest.raises(CircuitBreakerOpenException):
            await proxy.setValue("A:1", "STATE", False)
        assert sent == []
        with circuit_breaker.critical_call():
            assert await proxy.setValue("A:1", "STATE", False) is True
        assert sent == ["setValue"]
        assert proxy.circuit_breaker.state == CircuitState.HALF_OPEN
        await proxy.stop()

    @pytest.mark.asyncio
    async def test_failed_critical_call_keeps_the_breaker_open(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A critical call that fails leaves the breaker open."""

        def request(self: Any, methodname: str, params: Any) -> bool:
            raise TimeoutError("timed out")

        monkeypatch.setattr(xmlrpc.client.ServerProxy, "_ServerProxy__request", request)
        proxy = _proxy()
        for _ in range(5):
            proxy.circuit_breaker.record_failure()
        with circuit_breaker.critical_call(), pytest.raises(NoConnectionException):
            await proxy.setValue("A:1", "STATE", False)
        assert proxy.circuit_breaker.state == CircuitState.OPEN
        await proxy.stop()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("status", "text", "expected"),
        [
            (401, "Unauthorized", AuthFailure),
            (401, "Other", AuthFailure),
            (503, "Service Unavailable", NoConnectionException),
        ],
    )
    async def test_http_error_with_known_issue(
        self, monkeypatch: pytest.MonkeyPatch, status: int, text: str, expected: type[Exception]
    ) -> None:
        """An HTTP error raises whether or not a connection issue is known."""

        def request(self: Any, methodname: str, params: Any) -> None:
            raise xmlrpc.client.ProtocolError("http://example", status, text, {})

        monkeypatch.setattr(xmlrpc.client.ServerProxy, "_ServerProxy__request", request)
        state = hmcu.CentralConnectionState()
        proxy = _proxy(state=state)
        state.add_issue(issuer=proxy, iid="if1")
        for call in (proxy.ping, proxy.init):
            with pytest.raises(expected):
                await call("x")
        await proxy.stop()


@pytest.mark.asyncio
async def test_text_values_are_not_logged(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    """Written texts and all values of a configuration stay out of the log, names and numbers remain."""
    monkeypatch.setattr(xmlrpc.client.ServerProxy, "_ServerProxy__request", lambda self, method, params: True)
    caplog.set_level(logging.DEBUG, logger="aiohomematic.client.rpc_proxy")
    proxy = _proxy()
    await proxy.setValue("ADR:1", "TEXT", "s3cret")
    await proxy.setValue("ADR:1", "LEVEL", 0.125)
    await proxy.putParamset("ADR:0", "MASTER", {"USER_CODE": "s3cret", "CODE_ID": 987654})
    await proxy.putParamset("ADR:1", "VALUES", {"COLOR": 77, "NAME": "s3cret"})
    await proxy.stop()
    assert "s3cret" not in caplog.text
    assert "987654" not in caplog.text
    for shown in ("ADR:1", "TEXT", "0.125", "USER_CODE", "CODE_ID", "'COLOR': 77"):
        assert shown in caplog.text
