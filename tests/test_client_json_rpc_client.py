# SPDX-License-Identifier: MIT
# Copyright (c) 2021-2026
"""Integration and unit tests for the JSON-RPC client using the local mock server."""

import asyncio
from collections.abc import AsyncIterator, Mapping
import contextlib
from datetime import datetime
import logging
from typing import Any, Final, Self

from aiohttp import ClientConnectorCertificateError, ClientSession, ContentTypeError, ServerDisconnectedError, web
from aiohttp.client_exceptions import ClientConnectorError, ClientError, ClientOSError
import pytest

from aiohomematic import central as hmcu, compat, i18n
from aiohomematic.client import AioJsonRpcAioHttpClient, json_rpc as json_rpc_module
from aiohomematic.client.json_rpc import (
    _VALUE_CHANGE_METHODS,
    _convert_value_changes,
    _extract_message_code,
    _get_params,
    _JsonKey,
    _JsonRpcMethod,
    _ProgramDetails,
    _resolve_message_display_name,
    _sanitize_json_control_chars,
)
from aiohomematic.const import (
    MAX_CONCURRENT_HTTP_SESSIONS,
    DescriptionMarker,
    HubValueType,
    Interface,
    ParamsetKey,
    RegaScript,
    ServiceMessageType,
    SysvarValueChange,
    SysvarValueChanges,
)
from aiohomematic.exceptions import (
    AuthFailure,
    ClientException,
    InternalBackendException,
    NoConnectionException,
    UnsupportedException,
    ValueChangeException,
)
from aiohomematic.support import cleanup_text_from_html_tags

from tests.helpers.mock_json_rpc import MockJsonRpc

_MISMATCH_LOG_KEY = "log.client.json_rpc.get_all_system_variables.type_mismatch"


class _FakeResponse:
    """Minimal fake of aiohttp ClientResponse for testing _get_json_reponse and error branches."""

    def __init__(self, status: int, json_value: Any | Exception, read_bytes: bytes | None = None) -> None:
        self.status = status
        self._json_value = json_value
        self._read_bytes = read_bytes or b"{}"
        self.content_type = "application/json"

    @property
    def content(self) -> Self:
        return self

    async def iter_chunked(self, n: int) -> AsyncIterator[bytes]:
        if isinstance(self._json_value, Exception):
            yield self._read_bytes
        else:
            yield compat.dumps(obj=self._json_value)


SUCCESS = '{"HmIP-RF.0001D3C99C3C93%3A0.CONFIG_PENDING":false,\r\n"VirtualDevices.INT0000001%3A1.SET_POINT_TEMPERATURE":4.500000,\r\n"VirtualDevices.INT0000001%3A1.SWITCH_POINT_OCCURED":false,\r\n"VirtualDevices.INT0000001%3A1.VALVE_STATE":4,\r\n"VirtualDevices.INT0000001%3A1.WINDOW_STATE":0,\r\n"HmIP-RF.001F9A49942EC2%3A0.CARRIER_SENSE_LEVEL":10.000000,\r\n"HmIP-RF.0003D7098F5176%3A0.UNREACH":false,\r\n"BidCos-RF.OEQ1860891%3A0.UNREACH":true,\r\n"BidCos-RF.OEQ1860891%3A0.STICKY_UNREACH":true,\r\n"BidCos-RF.OEQ1860891%3A1.INHIBIT":false,\r\n"HmIP-RF.000A570998B3FB%3A0.CONFIG_PENDING":false,\r\n"HmIP-RF.000A570998B3FB%3A0.UPDATE_PENDING":false,\r\n"HmIP-RF.000A5A4991BDDC%3A0.CONFIG_PENDING":false,\r\n"HmIP-RF.000A5A4991BDDC%3A0.UPDATE_PENDING":false,\r\n"BidCos-RF.NEQ1636407%3A1.STATE":0,\r\n"BidCos-RF.NEQ1636407%3A2.STATE":false,\r\n"BidCos-RF.NEQ1636407%3A2.INHIBIT":false,\r\n"CUxD.CUX2800001%3A12.TS":"0"}'
FAILURE = '{"HmIP-RF.0001D3C99C3C93%3A0.CONFIG_PENDING":false,\r\n"VirtualDevices.INT0000001%3A1.SET_POINT_TEMPERATURE":4.500000,\r\n"VirtualDevices.INT0000001%3A1.SWITCH_POINT_OCCURED":false,\r\n"VirtualDevices.INT0000001%3A1.VALVE_STATE":4,\r\n"VirtualDevices.INT0000001%3A1.WINDOW_STATE":0,\r\n"HmIP-RF.001F9A49942EC2%3A0.CARRIER_SENSE_LEVEL":10.000000,\r\n"HmIP-RF.0003D7098F5176%3A0.UNREACH":false,\r\n,\r\n,\r\n"BidCos-RF.OEQ1860891%3A0.UNREACH":true,\r\n"BidCos-RF.OEQ1860891%3A0.STICKY_UNREACH":true,\r\n"BidCos-RF.OEQ1860891%3A1.INHIBIT":false,\r\n"HmIP-RF.000A570998B3FB%3A0.CONFIG_PENDING":false,\r\n"HmIP-RF.000A570998B3FB%3A0.UPDATE_PENDING":false,\r\n"HmIP-RF.000A5A4991BDDC%3A0.CONFIG_PENDING":false,\r\n"HmIP-RF.000A5A4991BDDC%3A0.UPDATE_PENDING":false,\r\n"BidCos-RF.NEQ1636407%3A1.STATE":0,\r\n"BidCos-RF.NEQ1636407%3A2.STATE":false,\r\n"BidCos-RF.NEQ1636407%3A2.INHIBIT":false,\r\n"CUxD.CUX2800001%3A12.TS":"0"}'


class TestJsonConversion:
    """Test JSON conversion and parsing."""

    def test_convert_to_json_fails(self) -> None:
        """Test if convert to json is successful."""
        with pytest.raises(compat.JSONDecodeError):
            compat.loads(data=FAILURE)

    def test_convert_to_json_success(self) -> None:
        """Test if convert to json is successful."""
        assert compat.loads(data=SUCCESS)

    def test_defect_json(self) -> None:
        """Check if json with special characters can be parsed."""
        accepted_chars = ("a", "<", ">", "'", "&", "$", "[", "]", "{", "}")
        faulthy_chars = ('"', "\\", "	")
        for sc in accepted_chars:
            json_str = "{" + '"name": "Text mit Wert ' + sc + '"' + "}"
            assert compat.loads(data=json_str)

        for sc in faulthy_chars:
            json_str = "{" + '"name": "Text mit Wert ' + sc + '"' + "}"
            with pytest.raises(compat.JSONDecodeError):
                compat.loads(data=json_str)


class TestSanitizeJsonControlChars:
    """Test control character sanitization in JSON strings."""

    def test_sanitize_carriage_return_in_string(self) -> None:
        """Test that embedded carriage return is escaped."""
        data = '{"name": "Device\rwith CR"}'
        result = _sanitize_json_control_chars(data=data)
        assert result == '{"name": "Device\\u000dwith CR"}'
        assert compat.loads(data=result) == {"name": "Device\rwith CR"}

    def test_sanitize_multiple_control_chars(self) -> None:
        """Test that multiple control characters are all escaped."""
        data = '{"name": "A\nB\tC\rD"}'
        result = _sanitize_json_control_chars(data=data)
        assert result == '{"name": "A\\u000aB\\u0009C\\u000dD"}'
        assert compat.loads(data=result) == {"name": "A\nB\tC\rD"}

    def test_sanitize_newline_in_string(self) -> None:
        """Test that embedded newline is escaped."""
        # Raw newline in string value (invalid JSON)
        data = '{"name": "Device\nwith newline"}'
        result = _sanitize_json_control_chars(data=data)
        assert result == '{"name": "Device\\u000awith newline"}'
        # Verify it's now valid JSON
        assert compat.loads(data=result) == {"name": "Device\nwith newline"}

    def test_sanitize_no_control_chars(self) -> None:
        """Test that normal JSON passes through unchanged."""
        data = '{"name": "Normal device name"}'
        assert _sanitize_json_control_chars(data=data) == data

    def test_sanitize_null_byte_in_string(self) -> None:
        """Test that null byte is escaped."""
        data = '{"name": "Device\x00with null"}'
        result = _sanitize_json_control_chars(data=data)
        assert result == '{"name": "Device\\u0000with null"}'
        assert compat.loads(data=result) == {"name": "Device\x00with null"}

    def test_sanitize_preserves_valid_escapes(self) -> None:
        """Test that already-escaped sequences are not double-escaped."""
        # Note: The function operates on raw strings, so \\n is two chars: backslash + n
        # These are valid JSON and should pass through the JSON parser correctly
        data = r'{"name": "Device\\nwith escaped newline"}'
        result = _sanitize_json_control_chars(data=data)
        # No control chars present, so no change
        assert result == data

    def test_sanitize_tab_in_string(self) -> None:
        """Test that embedded tab is escaped."""
        data = '{"name": "Device\twith tab"}'
        result = _sanitize_json_control_chars(data=data)
        assert result == '{"name": "Device\\u0009with tab"}'
        assert compat.loads(data=result) == {"name": "Device\twith tab"}


class TestHtmlCleanup:
    """Test HTML tag cleanup in JSON responses."""

    @pytest.mark.parametrize(
        (
            "test_tag",
            "expected_result",
        ),
        [
            (" <>", " "),
            ("Test1", "Test1"),
        ],
    )
    def test_cleanup_html_tags(self, test_tag: str, expected_result: str) -> None:
        """Test cleanup html tags."""
        assert cleanup_text_from_html_tags(text=test_tag) == expected_result


class TestJsonRpcClientBasics:
    """Test basic JSON-RPC client operations."""

    @pytest.mark.asyncio
    async def test__get_params_variations(self) -> None:
        """_get_params should include defaults and stringify keys/values properly."""
        # With defaults and extra
        p = _get_params(session_id="abc", extra_params={"x": 1}, use_default_params=True)  # type: ignore[arg-type]
        assert p == {"_session_id_": "abc", "x": "1"}
        # No defaults, only extra
        p = _get_params(session_id=False, extra_params={"y": "z"}, use_default_params=False)  # type: ignore[arg-type]
        assert p == {"y": "z"}

    @pytest.mark.asyncio
    async def test_json_rpc_get_system_information(self, mock_json_rpc_server, aiohttp_session: ClientSession) -> None:
        """Ensure get_system_information returns expected values from the mock JSON-RPC server."""
        (_, base_url) = mock_json_rpc_server
        conn_state = hmcu.CentralConnectionState()

        client = AioJsonRpcAioHttpClient(
            username="user",
            password="pass",
            device_url=base_url,
            connection_state=conn_state,
            client_session=aiohttp_session,
            tls=False,
        )

        sysinfo = await client.get_system_information()
        # From mock: auth_enabled True, https redirect False, some interfaces
        assert sysinfo.auth_enabled is True
        assert sysinfo.https_redirect_enabled is False
        assert isinstance(sysinfo.available_interfaces, tuple)
        assert set(sysinfo.available_interfaces) == {"BidCos-RF", "HmIP-RF"}

        await client.stop()

    @pytest.mark.asyncio
    async def test_properties_and_supported_methods_error(
        self, aiohttp_session: ClientSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """url/tls properties return expected values; _get_supported_methods returns empty on exception."""
        conn_state = hmcu.CentralConnectionState()
        client = AioJsonRpcAioHttpClient(
            username="u",
            password="p",
            device_url="http://example",
            connection_state=conn_state,
            client_session=aiohttp_session,
            tls=True,
        )

        # Properties
        assert client.url.endswith("/api/homematic.cgi")
        assert client.tls is True

        # Force _do_post to raise to hit exception return path of _get_supported_methods
        async def raise_ce(**kwargs: Any):
            raise ClientException("x")

        monkeypatch.setattr(client, "_do_post", raise_ce)
        assert await client._get_supported_methods() == ()


class TestJsonRpcClientAuthentication:
    """Test JSON-RPC client authentication and session management."""

    @pytest.mark.asyncio
    async def test__do_login_without_credentials_raises_on_post(self, aiohttp_session: ClientSession) -> None:
        """_do_login returns None without credentials causing _post to raise ClientException."""
        conn_state = hmcu.CentralConnectionState()
        client = AioJsonRpcAioHttpClient(
            username="",
            password="",
            device_url="http://example",
            connection_state=conn_state,
            client_session=aiohttp_session,
            tls=False,
        )

        with pytest.raises(ClientException):
            await client._post(method=_JsonRpcMethod.CCU_GET_AUTH_ENABLED)

    @pytest.mark.asyncio
    async def test_concurrent_login_creates_single_session(
        self, aiohttp_session: ClientSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """
        A burst of concurrent cold-start logins must create only one CCU session.

        Without a lock around ``_login_or_renew`` a burst of concurrent calls at init (all
        seeing ``session_id is None``) each perform a ``Session.login``, creating several CCU
        sessions at once and tripping the CCU's "too many sessions" limit.
        """
        conn_state = hmcu.CentralConnectionState()
        client = AioJsonRpcAioHttpClient(
            username="user",
            password="pass",
            device_url="http://example",
            connection_state=conn_state,
            client_session=aiohttp_session,
            tls=False,
        )

        login_calls = {"count": 0}

        async def counting_login() -> str:
            login_calls["count"] += 1
            await asyncio.sleep(0.01)  # yield so concurrent callers interleave before the session is set
            return "sid-123"

        monkeypatch.setattr(client, "_do_login", counting_login)  # type: ignore[attr-defined]

        results = await asyncio.gather(*[client._login_or_renew() for _ in range(10)])

        assert all(results)
        assert client._session_id == "sid-123"  # type: ignore[attr-defined]
        assert login_calls["count"] == 1

        await client.stop()

    @pytest.mark.asyncio
    async def test_login_and_recent_renew_short_circuit(
        self, mock_json_rpc_server, aiohttp_session: ClientSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """_do_renew_login should skip RPC call if refresh is recent; and login should succeed."""
        (_, base_url) = mock_json_rpc_server
        conn_state = hmcu.CentralConnectionState()
        client = AioJsonRpcAioHttpClient(
            username="user",
            password="pass",
            device_url=base_url,
            connection_state=conn_state,
            client_session=aiohttp_session,
            tls=False,
        )

        # Perform initial login
        await client._login_or_renew()
        assert client.is_activated is True
        sid = client._session_id
        assert sid

        # Make session look freshly refreshed
        client._last_session_id_refresh = datetime.now()

        # Guard against network call during renew
        called = {"count": 0}

        async def fail_do_post(**kwargs: Any):
            called["count"] += 1
            raise AssertionError("_do_post should not be called when recently refreshed")

        monkeypatch.setattr(client, "_do_post", fail_do_post)  # type: ignore[attr-defined]

        new_sid = await client._do_renew_login(session_id=sid)  # type: ignore[arg-type]
        assert new_sid == sid
        assert called["count"] == 0

        await client.stop()

    @pytest.mark.asyncio
    async def test_logout_and__do_logout_paths(
        self, aiohttp_session: ClientSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Logout should swallow backend errors; _do_logout should clear session and handle missing session."""
        conn_state = hmcu.CentralConnectionState()
        client = AioJsonRpcAioHttpClient(
            username="u",
            password="p",
            device_url="http://example",
            connection_state=conn_state,
            client_session=aiohttp_session,
            tls=False,
        )

        # _do_logout with no session just returns
        await client._do_logout(session_id=None)

        # Set a dummy session and make _do_post raise to trigger finally: clear_session
        client._session_id = "s"  # type: ignore[attr-defined]

        async def raise_exc(**kwargs: Any):
            raise ClientException("fail")

        monkeypatch.setattr(client, "_do_post", raise_exc)
        await client.logout()  # Should not raise
        assert client._session_id is None  # type: ignore[attr-defined]

    @pytest.mark.asyncio
    async def test_post_keep_session_false_logs_out(self, mock_json_rpc_server, aiohttp_session: ClientSession) -> None:
        """_post with keep_session=False should login, perform call, and logout clearing the session."""
        (_, base_url) = mock_json_rpc_server
        conn_state = hmcu.CentralConnectionState()
        client = AioJsonRpcAioHttpClient(
            username="user",
            password="pass",
            device_url=base_url,
            connection_state=conn_state,
            client_session=aiohttp_session,
            tls=False,
        )

        # Call a lightweight method and force keep_session=False
        await client._post(method=_JsonRpcMethod.CCU_GET_AUTH_ENABLED, keep_session=False)
        # After call, client should have cleared its session
        assert client.is_activated is False

        await client.stop()


class TestJsonRpcClientScripts:
    """Test JSON-RPC script posting and caching."""

    @pytest.mark.asyncio
    async def test__get_script_cache_and_missing(self, aiohttp_session: ClientSession) -> None:
        """_get_script should cache scripts, and _post_script should raise when script missing."""
        conn_state = hmcu.CentralConnectionState()
        client = AioJsonRpcAioHttpClient(
            username="u",
            password="p",
            device_url="http://example",
            connection_state=conn_state,
            client_session=aiohttp_session,
            tls=False,
        )

        # Load an existing script twice to hit cache path
        s1 = await client._get_script(script_name=RegaScript.GET_SERIAL)
        s2 = await client._get_script(script_name=RegaScript.GET_SERIAL)
        assert isinstance(s1, str) and s1 == s2 and "serial" in s1

    @pytest.mark.asyncio
    async def test_post_script_parses_json_and_get_serial(
        self, mock_json_rpc_server, aiohttp_session: ClientSession
    ) -> None:
        """_post_script should parse string JSON; _get_serial should return last 10 chars of the serial string."""
        (_, base_url) = mock_json_rpc_server
        conn_state = hmcu.CentralConnectionState()
        client = AioJsonRpcAioHttpClient(
            username="user",
            password="pass",
            device_url=base_url,
            connection_state=conn_state,
            client_session=aiohttp_session,
            tls=False,
        )

        # Directly call _post_script with GET_SERIAL name; result should be parsed to dict
        resp = await client._post_script(script_name=RegaScript.GET_SERIAL)
        assert isinstance(resp[_JsonKey.RESULT], dict)

        # _get_serial should extract and shorten to last 10 characters
        serial = await client._get_serial()
        assert serial == "CDEF123456"

        await client.stop()


class TestJsonRpcClientMethods:
    """Test JSON-RPC method support and validation."""

    @pytest.mark.asyncio
    async def test__do_post_unsupported_method_raises(
        self, aiohttp_session: ClientSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """_do_post should raise UnsupportedException if method not in supported list."""
        conn_state = hmcu.CentralConnectionState()
        client = AioJsonRpcAioHttpClient(
            username="u",
            password="p",
            device_url="http://example",
            connection_state=conn_state,
            client_session=aiohttp_session,
            tls=False,
        )

        # Bypass network; set URL and provide minimal supported methods that exclude our method
        client._url = "http://host/api"  # type: ignore[attr-defined]
        client._supported_methods = (str(_JsonRpcMethod.SESSION_LOGIN),)  # type: ignore[attr-defined]

        with pytest.raises(UnsupportedException):
            await client._do_post(session_id="s", method=_JsonRpcMethod.CCU_GET_AUTH_ENABLED)

    @pytest.mark.asyncio
    async def test_get_supported_methods_and_check_warns(
        self, mock_json_rpc_server, aiohttp_session: ClientSession, caplog: pytest.LogCaptureFixture
    ) -> None:
        """_check_supported_methods should warn and return False because mock supports only a subset of methods."""
        (_, base_url) = mock_json_rpc_server
        conn_state = hmcu.CentralConnectionState()
        client = AioJsonRpcAioHttpClient(
            username="user",
            password="pass",
            device_url=base_url,
            connection_state=conn_state,
            client_session=aiohttp_session,
            tls=False,
        )

        with caplog.at_level("WARNING"):
            ok = await client._check_supported_methods()
        assert ok is False
        assert any("methods not supported" in r.message for r in caplog.records)

        await client.stop()


class TestJsonRpcClientErrorHandling:
    """Test JSON-RPC client error handling and responses."""

    @pytest.mark.asyncio
    async def test__get_json_reponse_valueerror_fallback(
        self, monkeypatch: pytest.MonkeyPatch, aiohttp_session: ClientSession
    ) -> None:
        """_get_json_reponse should escape raw control characters if the answer cannot be parsed."""
        conn_state = hmcu.CentralConnectionState()
        client = AioJsonRpcAioHttpClient(
            username="u",
            password="p",
            device_url="http://example",
            connection_state=conn_state,
            client_session=aiohttp_session,
            tls=False,
        )
        resp = _FakeResponse(status=200, json_value=ValueError("bad json"), read_bytes=b'{"name": "a\tb"}')
        parsed = await client._get_json_reponse(response=resp)  # type: ignore[arg-type]
        assert parsed == {"name": "a\tb"}

    @pytest.mark.asyncio
    async def test_do_post_error_branches(
        self, monkeypatch: pytest.MonkeyPatch, aiohttp_session: ClientSession
    ) -> None:
        """_do_post should map various transport and JSON-RPC errors to proper exceptions."""
        conn_state = hmcu.CentralConnectionState()
        client = AioJsonRpcAioHttpClient(
            username="u",
            password="p",
            device_url="http://example",
            connection_state=conn_state,
            client_session=aiohttp_session,
            tls=False,
        )

        # Helper to run _do_post with our patched post returning resp
        async def run_with_response(resp: _FakeResponse):
            async def fake_post(*args, **kwargs):
                return resp

            monkeypatch.setattr(client._client_session, "post", fake_post)
            # Allow any method name; skip supported methods gate
            client._supported_methods = None
            client._url = "http://host/api"  # type: ignore[attr-defined]
            return await client._do_post(session_id="s", method=_JsonRpcMethod.CCU_GET_AUTH_ENABLED)

        # Case 1: 200 with error -> mapped to Client/Auth/Internal depending on message
        err_resp = _FakeResponse(
            status=200, json_value={"error": {"code": 401, "message": "access denied"}, "result": None}
        )
        with pytest.raises(AuthFailure):
            await run_with_response(err_resp)

        # Case 2: non-200 with error -> mapped to InternalBackendException
        err_resp2 = _FakeResponse(
            status=500, json_value={"error": {"code": 500, "message": "internal error"}, "result": None}
        )
        with pytest.raises(InternalBackendException):
            await run_with_response(err_resp2)

        # Case 3: transport errors -> mapped
        class _ConnKey:
            host = "h"
            port = 80
            ssl = False

        async def raise_post(*args, **kwargs):
            raise ClientConnectorError(_ConnKey(), OSError("boom"))

        monkeypatch.setattr(client._client_session, "post", raise_post)
        with pytest.raises(ClientException):
            await client._do_post(session_id="s", method=_JsonRpcMethod.CCU_GET_AUTH_ENABLED)
        # Reset circuit breaker to prevent accumulation across test cases
        client.circuit_breaker.reset()

        # ClientConnectorCertificateError branch with https redirect hint when tls False and ssl True
        class _ConnKeyCert:
            host = "h"
            port = 443
            ssl = True
            is_ssl = True

        async def raise_cert(*args, **kwargs):
            raise ClientConnectorCertificateError(_ConnKeyCert(), OSError("cert"))

        monkeypatch.setattr(client._client_session, "post", raise_cert)
        with pytest.raises(ClientException) as ce:
            await client._do_post(session_id="s", method=_JsonRpcMethod.CCU_GET_AUTH_ENABLED)
        # Check for i18n key or translated message
        assert "connector_certificate_error" in str(ce.value) or "Automatic forwarding to HTTPS" in str(ce.value)
        # Reset circuit breaker to prevent accumulation across test cases
        client.circuit_breaker.reset()

        # ClientError/OSError -> NoConnectionException
        async def raise_client_err(*args, **kwargs):
            raise ClientError("fail")

        monkeypatch.setattr(client._client_session, "post", raise_client_err)
        with pytest.raises(NoConnectionException):
            await client._do_post(session_id="s", method=_JsonRpcMethod.CCU_GET_AUTH_ENABLED)
        # Reset circuit breaker to prevent accumulation across test cases
        client.circuit_breaker.reset()

        # Generic TypeError -> ClientException
        async def raise_type_err(*args, **kwargs):
            raise TypeError("bad type")

        monkeypatch.setattr(client._client_session, "post", raise_type_err)
        with pytest.raises(ClientException):
            await client._do_post(session_id="s", method=_JsonRpcMethod.CCU_GET_AUTH_ENABLED)

    @pytest.mark.asyncio
    async def test_get_all_device_data_error_paths(
        self, aiohttp_session: ClientSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """get_all_device_data should wrap JSONDecodeError/ContentTypeError in ClientException."""
        conn_state = hmcu.CentralConnectionState()
        client = AioJsonRpcAioHttpClient(
            username="u",
            password="p",
            device_url="http://example",
            connection_state=conn_state,
            client_session=aiohttp_session,
            tls=False,
        )

        # Bypass login/supported
        client._session_id = "s"  # type: ignore[attr-defined]
        client._supported_methods = None  # type: ignore[attr-defined]

        async def raise_json(
            *, script_name: str, extra_params: Mapping[_JsonKey, Any] | None = None, keep_session: bool = True
        ):
            raise compat.JSONDecodeError("bad")

        async def raise_ct(
            *, script_name: str, extra_params: Mapping[_JsonKey, Any] | None = None, keep_session: bool = True
        ):
            raise ContentTypeError(None, None)

        # JSONDecodeError
        monkeypatch.setattr(client, "_post_script", raise_json)
        with pytest.raises(ClientException):
            await client.get_all_device_data(interface=Interface.BIDCOS_RF)

        # ContentTypeError
        monkeypatch.setattr(client, "_post_script", raise_ct)
        with pytest.raises(ClientException):
            await client.get_all_device_data(interface=Interface.BIDCOS_RF)

    @pytest.mark.asyncio
    async def test_get_auth_enabled_handles_auth_failure(
        self, mock_json_rpc_server, aiohttp_session: ClientSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """
        _get_auth_enabled should catch AuthFailure and return True.

        This scenario occurs when the user doesn't have ADMIN rights on the CCU.
        The error "access denied (ADMIN needed)" is classified as AuthFailure,
        but it actually proves that auth is enabled (otherwise no permission check).
        """
        (_, base_url) = mock_json_rpc_server
        conn_state = hmcu.CentralConnectionState()
        client = AioJsonRpcAioHttpClient(
            username="user",
            password="pass",
            device_url=base_url,
            connection_state=conn_state,
            client_session=aiohttp_session,
            tls=False,
        )

        async def raise_auth_failure(*args, **kwargs):
            raise AuthFailure("access denied (ADMIN needed 2)")

        monkeypatch.setattr(client, "_post", raise_auth_failure)
        assert await client._get_auth_enabled() is True

        await client.stop()

    @pytest.mark.asyncio
    async def test_get_auth_enabled_handles_internal_error(
        self, mock_json_rpc_server, aiohttp_session: ClientSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """_get_auth_enabled should catch InternalBackendException and return True as fallback."""
        (_, base_url) = mock_json_rpc_server
        conn_state = hmcu.CentralConnectionState()
        client = AioJsonRpcAioHttpClient(
            username="user",
            password="pass",
            device_url=base_url,
            connection_state=conn_state,
            client_session=aiohttp_session,
            tls=False,
        )

        async def raise_internal(*args, **kwargs):
            raise InternalBackendException("internal")

        monkeypatch.setattr(client, "_post", raise_internal)
        assert await client._get_auth_enabled() is True

        await client.stop()


class _ConnKey:
    """Minimal connection key for constructing aiohttp connector errors."""

    host = "h"
    port = 80
    ssl = False
    is_ssl = False


_TRANSPORT_ERRORS: Final = (
    pytest.param(lambda: ServerDisconnectedError(), id="server_disconnected"),
    pytest.param(lambda: ClientConnectorError(_ConnKey(), OSError("boom")), id="connector"),  # type: ignore[arg-type]
    pytest.param(
        lambda: ClientConnectorCertificateError(_ConnKey(), OSError("cert")),  # type: ignore[arg-type]
        id="connector_certificate",
    ),
)


_DISCONNECT_ERRORS: Final = [
    pytest.param(ServerDisconnectedError, id="server_disconnected"),
    pytest.param(lambda: ClientOSError(104, "Connection reset by peer"), id="connection_reset"),
]


class TestJsonRpcSessionAfterTransportError:
    """A transport error must not orphan the backend session."""

    @staticmethod
    def _client(*, aiohttp_session: ClientSession) -> AioJsonRpcAioHttpClient:
        client = AioJsonRpcAioHttpClient(
            username="u",
            password="p",
            device_url="http://example",
            connection_state=hmcu.CentralConnectionState(),
            client_session=aiohttp_session,
            tls=False,
        )
        client._session_id = "sid-1"  # type: ignore[attr-defined]
        client._last_session_id_refresh = datetime.now()  # type: ignore[attr-defined]
        client._supported_methods = (  # type: ignore[attr-defined]
            _JsonRpcMethod.CCU_GET_AUTH_ENABLED,
            _JsonRpcMethod.SESSION_LOGIN,
            _JsonRpcMethod.SESSION_LOGOUT,
            _JsonRpcMethod.SESSION_RENEW,
        )
        return client

    @staticmethod
    async def _fail_once(
        *, client: AioJsonRpcAioHttpClient, monkeypatch: pytest.MonkeyPatch, error: BaseException
    ) -> None:
        async def raise_post(**kwargs: Any) -> None:
            raise error

        monkeypatch.setattr(client._client_session, "post", raise_post)
        with pytest.raises((ClientException, NoConnectionException)):
            await client._do_post(session_id="sid-1", method=_JsonRpcMethod.CCU_GET_AUTH_ENABLED)
        client.circuit_breaker.reset()

    @staticmethod
    def _record_posts(
        *, client: AioJsonRpcAioHttpClient, monkeypatch: pytest.MonkeyPatch
    ) -> list[tuple[str, str | None]]:
        """Answer every request with success and record (method, session id)."""
        sent: list[tuple[str, str | None]] = []

        async def fake_post(**kwargs: Any) -> _FakeResponse:
            body = compat.loads(data=kwargs["data"])
            sent.append((body["method"], body["params"].get("_session_id_")))
            return _FakeResponse(status=200, json_value={"result": True, "error": None})

        monkeypatch.setattr(client._client_session, "post", fake_post)
        return sent

    @pytest.mark.asyncio
    @pytest.mark.parametrize("make_error", _TRANSPORT_ERRORS)
    async def test_logout_after_transport_error_reaches_the_session(
        self, aiohttp_session: ClientSession, monkeypatch: pytest.MonkeyPatch, make_error: Any
    ) -> None:
        """logout() after a transport error logs out the session that was open before it."""
        client = self._client(aiohttp_session=aiohttp_session)
        await self._fail_once(client=client, monkeypatch=monkeypatch, error=make_error())

        assert client.is_activated is True
        sent = self._record_posts(client=client, monkeypatch=monkeypatch)
        await client.logout()

        assert sent == [(_JsonRpcMethod.SESSION_LOGOUT, "sid-1")]
        assert client.is_activated is False

    @pytest.mark.asyncio
    @pytest.mark.parametrize("make_error", _TRANSPORT_ERRORS)
    async def test_next_request_after_transport_error_renews_first(
        self, aiohttp_session: ClientSession, monkeypatch: pytest.MonkeyPatch, make_error: Any
    ) -> None:
        """The request after a transport error renews the kept session instead of trusting it."""
        client = self._client(aiohttp_session=aiohttp_session)
        await self._fail_once(client=client, monkeypatch=monkeypatch, error=make_error())

        sent = self._record_posts(client=client, monkeypatch=monkeypatch)
        await client._post(method=_JsonRpcMethod.CCU_GET_AUTH_ENABLED)  # type: ignore[attr-defined]

        assert sent == [
            (_JsonRpcMethod.SESSION_RENEW, "sid-1"),
            (_JsonRpcMethod.CCU_GET_AUTH_ENABLED, "sid-1"),
        ]


class TestJsonRpcRetryOnDisconnect:
    """A read request is sent once more when the server drops the connection; a write never is."""

    @staticmethod
    def _client(*, aiohttp_session: ClientSession) -> AioJsonRpcAioHttpClient:
        client = AioJsonRpcAioHttpClient(
            username="u",
            password="p",
            device_url="http://example",
            connection_state=hmcu.CentralConnectionState(),
            client_session=aiohttp_session,
            tls=False,
        )
        client._session_id = "sid-1"  # type: ignore[attr-defined]
        client._last_session_id_refresh = datetime.now()  # type: ignore[attr-defined]
        client._supported_methods = (  # type: ignore[attr-defined]
            _JsonRpcMethod.DEVICE_LIST_ALL_DETAIL,
            _JsonRpcMethod.INTERFACE_SET_VALUE,
            _JsonRpcMethod.REGA_RUN_SCRIPT,
            _JsonRpcMethod.SESSION_LOGIN,
        )
        return client

    @staticmethod
    def _script_posts(
        *, client: AioJsonRpcAioHttpClient, monkeypatch: pytest.MonkeyPatch, outcomes: list[BaseException | Any]
    ) -> list[str]:
        """Answer each request with the next outcome (raise it if it is an exception) and record the method."""
        sent: list[str] = []
        pending = list(outcomes)

        async def fake_post(**kwargs: Any) -> _FakeResponse:
            sent.append(compat.loads(data=kwargs["data"])["method"])
            outcome = pending.pop(0)
            if isinstance(outcome, BaseException):
                raise outcome
            return _FakeResponse(status=200, json_value={"result": outcome, "error": None})

        monkeypatch.setattr(client._client_session, "post", fake_post)
        return sent

    @pytest.mark.asyncio
    async def test_connector_error_is_not_sent_again(
        self, aiohttp_session: ClientSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A failed connect is no dropped keep-alive connection, so it is not retried (ClientOSError subclass)."""
        client = self._client(aiohttp_session=aiohttp_session)
        sent = self._script_posts(
            client=client, monkeypatch=monkeypatch, outcomes=[ClientConnectorError(_ConnKey(), OSError("boom"))]
        )

        with pytest.raises(ClientException):
            await client._do_post(session_id="sid-1", method=_JsonRpcMethod.DEVICE_LIST_ALL_DETAIL)

        assert sent == [_JsonRpcMethod.DEVICE_LIST_ALL_DETAIL]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("make_error", _DISCONNECT_ERRORS)
    async def test_read_method_gives_up_after_one_retry(
        self, aiohttp_session: ClientSession, monkeypatch: pytest.MonkeyPatch, make_error: Any
    ) -> None:
        """A second drop in a row is reported as before."""
        client = self._client(aiohttp_session=aiohttp_session)
        sent = self._script_posts(client=client, monkeypatch=monkeypatch, outcomes=[make_error(), make_error()])

        with pytest.raises(NoConnectionException):
            await client._do_post(session_id="sid-1", method=_JsonRpcMethod.DEVICE_LIST_ALL_DETAIL)

        assert sent == [_JsonRpcMethod.DEVICE_LIST_ALL_DETAIL] * 2

    @pytest.mark.asyncio
    @pytest.mark.parametrize("make_error", _DISCONNECT_ERRORS)
    async def test_read_method_is_sent_once_more(
        self, aiohttp_session: ClientSession, monkeypatch: pytest.MonkeyPatch, make_error: Any
    ) -> None:
        """Device.listAllDetail survives one dropped connection."""
        client = self._client(aiohttp_session=aiohttp_session)
        sent = self._script_posts(client=client, monkeypatch=monkeypatch, outcomes=[make_error(), ["device"]])

        response = await client._do_post(session_id="sid-1", method=_JsonRpcMethod.DEVICE_LIST_ALL_DETAIL)

        assert response["result"] == ["device"]
        assert sent == [_JsonRpcMethod.DEVICE_LIST_ALL_DETAIL] * 2
        assert client.circuit_breaker.is_available is True

    @pytest.mark.asyncio
    async def test_read_script_is_sent_once_more(
        self, aiohttp_session: ClientSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A read-only ReGa script survives one dropped connection."""
        client = self._client(aiohttp_session=aiohttp_session)
        sent = self._script_posts(
            client=client, monkeypatch=monkeypatch, outcomes=[ServerDisconnectedError(), '{"serial": "x"}']
        )

        response = await client._post_script(script_name=RegaScript.GET_SERIAL)  # type: ignore[attr-defined]

        assert response["result"] == {"serial": "x"}
        assert sent == [_JsonRpcMethod.REGA_RUN_SCRIPT] * 2

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "method", [_JsonRpcMethod.INTERFACE_SET_VALUE, _JsonRpcMethod.SESSION_LOGIN], ids=["set_value", "login"]
    )
    async def test_write_method_is_not_sent_again(
        self, aiohttp_session: ClientSession, monkeypatch: pytest.MonkeyPatch, method: _JsonRpcMethod
    ) -> None:
        """A request that changes state may have reached the backend, so it is never sent twice."""
        client = self._client(aiohttp_session=aiohttp_session)
        sent = self._script_posts(client=client, monkeypatch=monkeypatch, outcomes=[ServerDisconnectedError()])

        with pytest.raises(NoConnectionException):
            await client._do_post(session_id="sid-1", method=method)

        assert sent == [method]

    @pytest.mark.asyncio
    async def test_write_script_is_not_sent_again(
        self, aiohttp_session: ClientSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A ReGa script that changes state is never sent twice."""
        client = self._client(aiohttp_session=aiohttp_session)
        sent = self._script_posts(client=client, monkeypatch=monkeypatch, outcomes=[ServerDisconnectedError()])

        with pytest.raises(NoConnectionException):
            await client._post_script(  # type: ignore[attr-defined]
                script_name=RegaScript.SET_SYSTEM_VARIABLE, extra_params={_JsonKey.NAME: "n", _JsonKey.VALUE: 1}
            )

        assert sent == [_JsonRpcMethod.REGA_RUN_SCRIPT]


class TestJsonRpcClientRecording:
    """Test session recording and credential masking."""

    @pytest.mark.asyncio
    async def test_record_session_masks_credentials(
        self, monkeypatch: pytest.MonkeyPatch, aiohttp_session: ClientSession
    ) -> None:
        """_record_session should mask username and password when recording a login call."""
        conn_state = hmcu.CentralConnectionState()
        recorded: dict[str, Any] = {}

        class Rec:
            active = True

            def add_json_rpc_session(
                self, *, method: str, params: dict[str, Any], response=None, session_exc=None
            ) -> None:
                recorded["method"] = method
                recorded["params"] = params
                recorded["response"] = response
                recorded["session_exc"] = session_exc

        client = AioJsonRpcAioHttpClient(
            username="u",
            password="p",
            device_url="http://example",
            connection_state=conn_state,
            client_session=aiohttp_session,
            tls=False,
            session_recorder=Rec(),
        )

        # Emulate recording of a login request
        client._record_session(
            method=_JsonRpcMethod.SESSION_LOGIN,
            params={_JsonKey.USERNAME: "u", _JsonKey.PASSWORD: "p"},
            response={"result": "sess"},
            exc=None,
        )
        assert recorded["method"] == _JsonRpcMethod.SESSION_LOGIN
        assert recorded["params"][_JsonKey.USERNAME] == "********"
        assert recorded["params"][_JsonKey.PASSWORD] == "********"


class TestJsonRpcClientOperations:
    """Test JSON-RPC client device and system variable operations."""

    @pytest.mark.asyncio
    async def test__get_program_details_handles_jsondecodeerror(
        self, aiohttp_session: ClientSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """_get_program_details should swallow JSONDecodeError and return empty details."""
        conn_state = hmcu.CentralConnectionState()
        client = AioJsonRpcAioHttpClient(
            username="u",
            password="p",
            device_url="http://example",
            connection_state=conn_state,
            client_session=aiohttp_session,
            tls=False,
        )

        # Cause the helper to raise JSONDecodeError inside the method
        async def raise_json_decode(*args: Any, **kwargs: Any):
            raise compat.JSONDecodeError("msg")

        monkeypatch.setattr(client, "_post_script", raise_json_decode)

        result = await client._get_program_details()
        assert result == _ProgramDetails(descriptions={}, copy_ids=frozenset())

        await client.stop()

    @pytest.mark.asyncio
    async def test__get_system_variable_descriptions_handles_jsondecodeerror(
        self, aiohttp_session: ClientSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """_get_system_variable_descriptions should swallow JSONDecodeError and return empty mapping."""
        conn_state = hmcu.CentralConnectionState()
        client = AioJsonRpcAioHttpClient(
            username="u",
            password="p",
            device_url="http://example",
            connection_state=conn_state,
            client_session=aiohttp_session,
            tls=False,
        )

        async def raise_json_decode(*args: Any, **kwargs: Any):
            raise compat.JSONDecodeError("msg")

        monkeypatch.setattr(client, "_post_script", raise_json_decode)

        result = await client._get_system_variable_descriptions()
        assert result == {}

        await client.stop()

    @pytest.mark.asyncio
    async def test_device_and_value_and_paramset_methods(
        self, aiohttp_session: ClientSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Cover list_devices/_list_interfaces/is_present/get/put paramset/get/set value/get_paramset_description conversions."""
        conn_state = hmcu.CentralConnectionState()
        client = AioJsonRpcAioHttpClient(
            username="u",
            password="p",
            device_url="http://example",
            connection_state=conn_state,
            client_session=aiohttp_session,
            tls=False,
        )

        # Bypass login gate
        client._session_id = "s"  # type: ignore[attr-defined]
        client._supported_methods = None  # type: ignore[attr-defined]

        # Prepare responses by method name
        def resp_for(method: _JsonRpcMethod) -> dict[str, Any]:
            if method == _JsonRpcMethod.INTERFACE_LIST_DEVICES:
                return {
                    "result": [
                        {
                            "type": "DEVICE",
                            "address": "abc:1",
                            "paramsets": ["VALUES"],
                            "children": [],
                            "interface": "BidCos-RF",
                        }
                    ],
                    "error": None,
                }
            if method == _JsonRpcMethod.INTERFACE_LIST_INTERFACES:
                return {"result": [{"name": "BidCos-RF"}, {"name": "HmIP-RF"}], "error": None}
            if method == _JsonRpcMethod.INTERFACE_IS_PRESENT:
                return {"result": True, "error": None}
            if method == _JsonRpcMethod.INTERFACE_GET_DEVICE_DESCRIPTION:
                return {
                    "result": {"type": "DEVICE", "address": "abc:1", "paramsets": ["MASTER"], "firmware": "1.0"},
                    "error": None,
                }
            if method == _JsonRpcMethod.INTERFACE_GET_PARAMSET:
                return {"result": {"LEVEL": 1}, "error": None}
            if method == _JsonRpcMethod.INTERFACE_PUT_PARAMSET:
                return {"result": True, "error": None}
            if method == _JsonRpcMethod.INTERFACE_GET_VALUE:
                return {"result": 42, "error": None}
            if method == _JsonRpcMethod.INTERFACE_SET_VALUE:
                return {"result": True, "error": None}
            if method == _JsonRpcMethod.INTERFACE_GET_PARAMSET_DESCRIPTION:
                return {
                    "result": [
                        {
                            "NAME": "LEVEL",
                            "TYPE": "FLOAT",
                            "DEFAULT": 0,
                            "FLAGS": 1,
                            "ID": 1,
                            "MAX": 1,
                            "MIN": 0,
                            "OPERATIONS": 3,
                            "UNIT": "%",
                        }
                    ],
                    "error": None,
                }
            if method == _JsonRpcMethod.DEVICE_LIST_ALL_DETAIL:
                return {"result": [{"id": 1}], "error": None}
            if method == _JsonRpcMethod.PROGRAM_GET_ALL:
                return {
                    "result": [
                        {
                            "id": "p1",
                            "name": "P",
                            "isActive": True,
                            "isInternal": False,
                            "lastExecuteTime": "2020-01-01T00:00:00",
                        }
                    ],
                    "error": None,
                }
            if method == _JsonRpcMethod.SYSVAR_GET_ALL:
                return {
                    "result": [
                        {"id": 100, "name": "sv", "isInternal": False, "type": "NUMBER", "unit": "", "value": "1"}
                    ],
                    "error": None,
                }
            if method == _JsonRpcMethod.SYSVAR_GET_VALUE_BY_NAME:
                return {"result": 7, "error": None}
            if method == _JsonRpcMethod.SYSVAR_DELETE_SYSVAR_BY_NAME:
                return {"result": True, "error": None}
            if method == _JsonRpcMethod.CCU_GET_AUTH_ENABLED:
                return {"result": True, "error": None}
            if method == _JsonRpcMethod.CCU_GET_HTTPS_REDIRECT_ENABLED:
                return {"result": False, "error": None}
            if method == _JsonRpcMethod.CHANNEL_HAS_PROGRAM_IDS:
                return {"result": True, "error": None}
            return {"result": None, "error": None}

        async def fake_post(
            *,
            method: _JsonRpcMethod,
            extra_params: Mapping[_JsonKey, Any] | None = None,
            use_default_params: bool = True,
            keep_session: bool = True,
        ):
            return resp_for(method)

        async def fake_post_script(
            *, script_name: str, extra_params: Mapping[_JsonKey, Any] | None = None, keep_session: bool = True
        ):
            # FETCH_ALL_DEVICE_DATA returns percent-encoded keys/values to test unquote
            if script_name == RegaScript.FETCH_ALL_DEVICE_DATA:
                return {"result": {"BidCos-RF.OEQ%3A1.STATE": "ON%2FOFF"}, "error": None}
            return {"result": {"LEVEL": 1}, "error": None}

        # Patch
        monkeypatch.setattr(client, "_post", fake_post)
        monkeypatch.setattr(client, "_post_script", fake_post_script)

        # Device listing and description
        devs = await client.list_devices(interface=Interface.BIDCOS_RF)
        assert devs and devs[0]["ADDRESS"] == "abc:1"
        desc = await client.get_device_description(interface=Interface.BIDCOS_RF, address="abc:1")
        assert desc and desc["FIRMWARE"] == "1.0"

        # Interfaces and presence
        ifaces = await client._list_interfaces()
        assert set(ifaces) == {"BidCos-RF", "HmIP-RF"}
        assert await client.is_present(interface=Interface.BIDCOS_RF) is True

        # Paramset get/put and values
        assert await client.get_paramset(
            interface=Interface.BIDCOS_RF, address="abc:1", paramset_key=ParamsetKey.VALUES
        ) == {"LEVEL": 1}
        await client.put_paramset(
            interface=Interface.BIDCOS_RF,
            address="abc:1",
            paramset_key=ParamsetKey.MASTER,
            values=[{"NAME": "X", "VALUE": 1}],
        )
        assert (
            await client.get_value(
                interface=Interface.BIDCOS_RF, address="abc:1", paramset_key=ParamsetKey.VALUES, parameter="LEVEL"
            )
            == 42
        )
        await client.set_value(
            interface=Interface.BIDCOS_RF, address="abc:1", parameter="LEVEL", value_type="FLOAT", value=0.5
        )

        # Paramset description conversion
        pdesc = await client.get_paramset_description(
            interface=Interface.BIDCOS_RF, address="abc:1", paramset_key=ParamsetKey.VALUES
        )
        assert pdesc and pdesc["LEVEL"]["UNIT"] == "%"

        # Device details passthrough
        details = await client.get_device_details()
        assert details and details[0]["id"] == 1

        # Programs and system variables
        # Patch description providers first, then call get_all_programs
        async def fake_prog_details() -> _ProgramDetails:
            return _ProgramDetails(descriptions={"p1": "desc"}, copy_ids=frozenset())

        monkeypatch.setattr(client, "_get_program_details", fake_prog_details)
        progs = await client.get_all_programs(markers=())
        assert progs and progs[0].legacy_name == "P"

        # Simplify system variable descriptions to empty and default markers handling by patching helpers
        async def fake_sysvar_desc():
            return {}

        monkeypatch.setattr(client, "_get_system_variable_descriptions", fake_sysvar_desc)

        # System variables list, get, delete
        sysvars = await client.get_all_system_variables(markers=())
        assert isinstance(sysvars, tuple)
        assert await client.get_system_variable(name="sv") == 7
        assert await client.delete_system_variable(name="sv") is True

        # Booleans and misc
        assert await client.has_program_ids(ise_id="ch") is True
        assert await client._get_auth_enabled() is True
        assert await client._get_https_redirect_enabled() is False

        # All device data unquoting
        all_data = await client.get_all_device_data(interface=Interface.BIDCOS_RF)
        assert all_data == {"BidCos-RF.OEQ:1.STATE": "ON/OFF"}

    @pytest.mark.asyncio
    async def test_execute_and_program_and_sysvar_methods(
        self, aiohttp_session: ClientSession, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Cover execute_program, set_program_state, and set_system_variable branches including HTML stripping for strings and bool/float paths."""
        conn_state = hmcu.CentralConnectionState()
        client = AioJsonRpcAioHttpClient(
            username="u",
            password="p",
            device_url="http://example",
            connection_state=conn_state,
            client_session=aiohttp_session,
            tls=False,
        )

        # Avoid real login and supported methods gate
        client._session_id = "s"  # type: ignore[attr-defined]
        client._supported_methods = None  # type: ignore[attr-defined]

        async def fake_post(
            *,
            method: _JsonRpcMethod,
            extra_params: Mapping[_JsonKey, Any] | None = None,
            use_default_params: bool = True,
            keep_session: bool = True,
        ):
            return {"result": True, "error": None}

        async def fake_post_script(
            *, script_name: str, extra_params: Mapping[_JsonKey, Any] | None = None, keep_session: bool = True
        ):
            return {"result": {"ok": True}, "error": None}

        monkeypatch.setattr(client, "_post", fake_post)
        monkeypatch.setattr(client, "_post_script", fake_post_script)

        # execute_program and set_program_state should return True
        assert await client.execute_program(pid="123") is True
        assert await client.set_program_state(pid="123", state=True) is True

        # set_system_variable: bool -> SYSVAR_SET_BOOL path
        assert await client.set_system_variable(legacy_name="X", value=True) is True

        # set_system_variable: float -> SYSVAR_SET_FLOAT path
        assert await client.set_system_variable(legacy_name="X", value=1.23) is True

        # set_system_variable: string with HTML -> triggers cleaning and warning and post_script path
        with caplog.at_level("WARNING"):
            assert await client.set_system_variable(legacy_name="X", value="<b>bad</b>") is True
        # Check for i18n key or translated message
        assert any(
            "contains html tags" in rec.message or "value_contains_html" in rec.message for rec in caplog.records
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("script_result", "expected_count"),
        [
            ({"BidCos-RF.OEQ0123456:1.LEVEL": 0.5, "BidCos-RF.OEQ0123456:1.DIRECTION": 0}, 2),
            ({}, 0),
        ],
        ids=["with_values", "empty"],
    )
    async def test_get_all_device_data_logs_result_size(
        self,
        aiohttp_session: ClientSession,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        script_result: dict[str, Any],
        expected_count: int,
    ) -> None:
        """The bulk fetch reports how many values it returned, an empty result included."""
        conn_state = hmcu.CentralConnectionState()
        client = AioJsonRpcAioHttpClient(
            username="u",
            password="p",
            device_url="http://example",
            connection_state=conn_state,
            client_session=aiohttp_session,
            tls=False,
        )

        async def fake_post_script(*, script_name: str, extra_params=None, keep_session=True):  # type: ignore[no-untyped-def]
            return {_JsonKey.ERROR: None, _JsonKey.RESULT: script_result}

        monkeypatch.setattr(client, "_post_script", fake_post_script)

        with caplog.at_level(logging.DEBUG, logger="aiohomematic.client.json_rpc"):
            result = await client.get_all_device_data(interface=Interface.BIDCOS_RF)

        assert len(result) == expected_count
        size_records = [rec for rec in caplog.records if "GET_ALL_DEVICE_DATA: Got" in rec.message]
        assert len(size_records) == 1
        assert f"Got {expected_count} values for interface BidCos-RF" in size_records[0].message

        await client.stop()

    @pytest.mark.asyncio
    async def test_get_all_system_variables_type_mismatch_falls_back_to_string(
        self, aiohttp_session: ClientSession, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A sysvar whose declared type does not match its value is kept as STRING and reported once."""
        conn_state = hmcu.CentralConnectionState()
        client = AioJsonRpcAioHttpClient(
            username="u",
            password="p",
            device_url="http://example",
            connection_state=conn_state,
            client_session=aiohttp_session,
            tls=False,
        )

        fake_result = [
            # The constellation reported in #3377: a value list holding a single entry,
            # used to carry a string the CCU refuses to store as a plain string variable.
            # The backend returns that entry as the value instead of its index.
            {
                _JsonKey.ID: "4711",
                _JsonKey.NAME: "V.Pushover.UserKey",
                _JsonKey.IS_INTERNAL: False,
                _JsonKey.TYPE: HubValueType.LIST,
                _JsonKey.VALUE: "uk2v8r19miw2tpufjotzv7j8tg57nu",
                _JsonKey.UNIT: "",
                _JsonKey.VALUE_LIST: "uk2v8r19miw2tpufjotzv7j8tg57nu",
            },
            {
                _JsonKey.ID: "4712",
                _JsonKey.NAME: "Numeric",
                _JsonKey.IS_INTERNAL: False,
                _JsonKey.TYPE: HubValueType.NUMBER,
                _JsonKey.VALUE: "not-a-number",
                _JsonKey.UNIT: "",
                _JsonKey.MIN_VALUE: "0",
                _JsonKey.MAX_VALUE: "100",
            },
            {
                _JsonKey.ID: "4713",
                _JsonKey.NAME: "Intact",
                _JsonKey.IS_INTERNAL: False,
                _JsonKey.TYPE: HubValueType.NUMBER,
                _JsonKey.VALUE: "42",
                _JsonKey.UNIT: "",
            },
        ]

        async def fake_do_post(*, session_id=False, method=None, extra_params=None, use_default_params=True):  # type: ignore[no-untyped-def]
            if str(method).endswith("Session.login"):
                return {_JsonKey.ERROR: None, _JsonKey.RESULT: {"sessionId": "s"}}
            return {_JsonKey.ERROR: None, _JsonKey.RESULT: fake_result}

        monkeypatch.setattr(client, "_do_post", fake_do_post)

        async def fake_post_script(*, script_name: str, extra_params=None, keep_session=True):  # type: ignore[no-untyped-def]
            return {
                _JsonKey.ERROR: None,
                _JsonKey.RESULT: [{_JsonKey.ID: "4711", _JsonKey.DESCRIPTION: DescriptionMarker.HAHM}],
            }

        monkeypatch.setattr(client, "_post_script", fake_post_script)

        with caplog.at_level(logging.WARNING, logger="aiohomematic.client.json_rpc"):
            vars_out = await client.get_all_system_variables(markers=())

        by_id = {var.vid: var for var in vars_out}
        assert set(by_id) == {"4711", "4712", "4713"}

        mismatched = by_id["4711"]
        assert mismatched.data_type == HubValueType.STRING
        assert mismatched.value == "uk2v8r19miw2tpufjotzv7j8tg57nu"
        # A declared type we cannot trust must not produce a writable data point,
        # even though the description carries the marker for an extended sysvar.
        assert mismatched.extended_sysvar is False

        numeric = by_id["4712"]
        assert numeric.data_type == HubValueType.STRING
        assert numeric.value == "not-a-number"
        assert numeric.min_value is None
        assert numeric.max_value is None

        # Untouched variables still parse into their declared type.
        assert by_id["4713"].data_type == HubValueType.INTEGER
        assert by_id["4713"].value == 42

        # One warning per affected variable, at WARNING level (the i18n catalog is not
        # loaded in tests, so the raw message key is what reaches the log record).
        mismatch_records = [rec for rec in caplog.records if _MISMATCH_LOG_KEY in rec.message]
        assert len(mismatch_records) == 2
        assert {rec.levelno for rec in mismatch_records} == {logging.WARNING}

        # A second scan must not repeat the warnings.
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="aiohomematic.client.json_rpc"):
            await client.get_all_system_variables(markers=())
        assert not [rec for rec in caplog.records if _MISMATCH_LOG_KEY in rec.message]

        await client.stop()


class TestServiceMessagesAndSystemUpdate:
    """Test service messages and system update methods."""

    @pytest.mark.asyncio
    async def test_accept_device_in_inbox_failure(
        self, aiohttp_session: ClientSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Test accept_device_in_inbox returns False on failure."""
        conn_state = hmcu.CentralConnectionState()
        client = AioJsonRpcAioHttpClient(
            username="u",
            password="p",
            device_url="http://example",
            connection_state=conn_state,
            client_session=aiohttp_session,
            tls=False,
        )

        fake_result = {"success": False, "error": "Device not found"}

        async def fake_post_script(*, script_name: str, extra_params=None, keep_session=True):  # type: ignore[no-untyped-def]
            return {_JsonKey.ERROR: None, _JsonKey.RESULT: fake_result}

        monkeypatch.setattr(client, "_post_script", fake_post_script)

        result = await client.accept_device_in_inbox(device_address="VCU9999999")

        assert result is False

        await client.stop()

    @pytest.mark.asyncio
    async def test_accept_device_in_inbox_json_decode_error(
        self, aiohttp_session: ClientSession, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Test accept_device_in_inbox handles JSONDecodeError gracefully."""
        conn_state = hmcu.CentralConnectionState()
        client = AioJsonRpcAioHttpClient(
            username="u",
            password="p",
            device_url="http://example",
            connection_state=conn_state,
            client_session=aiohttp_session,
            tls=False,
        )

        async def fake_post_script(*, script_name: str, extra_params=None, keep_session=True):  # type: ignore[no-untyped-def]
            raise compat.JSONDecodeError("bad json")

        monkeypatch.setattr(client, "_post_script", fake_post_script)

        result = await client.accept_device_in_inbox(device_address="VCU0000001")

        assert result is False

        await client.stop()

    @pytest.mark.asyncio
    async def test_accept_device_in_inbox_success(
        self, aiohttp_session: ClientSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Test accept_device_in_inbox returns True on success."""
        conn_state = hmcu.CentralConnectionState()
        client = AioJsonRpcAioHttpClient(
            username="u",
            password="p",
            device_url="http://example",
            connection_state=conn_state,
            client_session=aiohttp_session,
            tls=False,
        )

        fake_result = {"success": True, "error": ""}

        async def fake_post_script(*, script_name: str, extra_params=None, keep_session=True):  # type: ignore[no-untyped-def]
            assert extra_params is not None
            assert "device_address" in extra_params
            return {_JsonKey.ERROR: None, _JsonKey.RESULT: fake_result}

        monkeypatch.setattr(client, "_post_script", fake_post_script)

        result = await client.accept_device_in_inbox(device_address="VCU0000001")

        assert result is True

        await client.stop()

    @pytest.mark.asyncio
    async def test_get_ise_id_by_address_channel_success(
        self, aiohttp_session: ClientSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Test get_ise_id_by_address returns ReGa ID for channel address."""
        conn_state = hmcu.CentralConnectionState()
        client = AioJsonRpcAioHttpClient(
            username="u",
            password="p",
            device_url="http://example",
            connection_state=conn_state,
            client_session=aiohttp_session,
            tls=False,
        )

        async def fake_get_device_details() -> tuple[dict[str, Any], ...]:
            return (
                {
                    _JsonKey.ADDRESS: "VCU0000001",
                    _JsonKey.ID: 12345,
                    _JsonKey.CHANNELS: [
                        {_JsonKey.ADDRESS: "VCU0000001:0", _JsonKey.ID: 12346},
                        {_JsonKey.ADDRESS: "VCU0000001:1", _JsonKey.ID: 12347},
                    ],
                },
            )

        monkeypatch.setattr(client, "get_device_details", fake_get_device_details)

        result = await client.get_ise_id_by_address(address="VCU0000001:1")

        assert result == 12347

        await client.stop()

    @pytest.mark.asyncio
    async def test_get_ise_id_by_address_not_found(
        self, aiohttp_session: ClientSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Test get_ise_id_by_address returns None when address not found."""
        conn_state = hmcu.CentralConnectionState()
        client = AioJsonRpcAioHttpClient(
            username="u",
            password="p",
            device_url="http://example",
            connection_state=conn_state,
            client_session=aiohttp_session,
            tls=False,
        )

        async def fake_get_device_details() -> tuple[dict[str, Any], ...]:
            return (
                {
                    _JsonKey.ADDRESS: "VCU0000001",
                    _JsonKey.ID: 12345,
                    _JsonKey.CHANNELS: [
                        {_JsonKey.ADDRESS: "VCU0000001:0", _JsonKey.ID: 12346},
                    ],
                },
            )

        monkeypatch.setattr(client, "get_device_details", fake_get_device_details)

        result = await client.get_ise_id_by_address(address="UNKNOWN")

        assert result is None

        await client.stop()

    @pytest.mark.asyncio
    async def test_get_ise_id_by_address_success(
        self, aiohttp_session: ClientSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Test get_ise_id_by_address returns ReGa ID on success."""
        conn_state = hmcu.CentralConnectionState()
        client = AioJsonRpcAioHttpClient(
            username="u",
            password="p",
            device_url="http://example",
            connection_state=conn_state,
            client_session=aiohttp_session,
            tls=False,
        )

        async def fake_get_device_details() -> tuple[dict[str, Any], ...]:
            return (
                {
                    _JsonKey.ADDRESS: "VCU0000001",
                    _JsonKey.ID: 12345,
                    _JsonKey.CHANNELS: [
                        {_JsonKey.ADDRESS: "VCU0000001:0", _JsonKey.ID: 12346},
                    ],
                },
            )

        monkeypatch.setattr(client, "get_device_details", fake_get_device_details)

        result = await client.get_ise_id_by_address(address="VCU0000001")

        assert result == 12345

        await client.stop()

    @pytest.mark.asyncio
    async def test_get_service_messages_empty(
        self, aiohttp_session: ClientSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Test get_service_messages returns empty tuple when no messages."""
        conn_state = hmcu.CentralConnectionState()
        client = AioJsonRpcAioHttpClient(
            username="u",
            password="p",
            device_url="http://example",
            connection_state=conn_state,
            client_session=aiohttp_session,
            tls=False,
        )

        async def fake_post_script(*, script_name: str, extra_params=None, keep_session=True):  # type: ignore[no-untyped-def]
            return {_JsonKey.ERROR: None, _JsonKey.RESULT: []}

        monkeypatch.setattr(client, "_post_script", fake_post_script)

        messages = await client.get_service_messages()

        assert messages == ()

        await client.stop()

    @pytest.mark.asyncio
    async def test_get_service_messages_enum_value(
        self, aiohttp_session: ClientSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Resolve the value the CCU appends to an enum alarm name (homematicip_local#1356)."""
        i18n.set_locale(locale="en")
        conn_state = hmcu.CentralConnectionState()
        client = AioJsonRpcAioHttpClient(
            username="u",
            password="p",
            device_url="http://example",
            connection_state=conn_state,
            client_session=aiohttp_session,
            tls=False,
        )

        fake_result = [
            {
                "id": "7249",
                "name": "AL-NEQ0632439%3A1.ERROR-7",
                "timestamp": "2026-11-07 18:19:27",
                "type": 0,
                "address": "NEQ0632439",
                "device_name": "Buero_Fenster_Hof",
                "value": "7",
                "value_text": "SABOTAGE",
            },
            {
                "id": "7250",
                "name": "AL-NEQ0632439%3A1.ERROR-3",
                "timestamp": "2026-11-07 18:19:27",
                "type": 0,
                "value": "3",
                "value_text": "",
            },
            {
                "id": "7251",
                "name": "AL-NEQ0632439%3A0.LOW_BAT",
                "timestamp": "2026-11-07 18:19:27",
                "type": 0,
            },
        ]

        async def fake_post_script(*, script_name: str, extra_params=None, keep_session=True):  # type: ignore[no-untyped-def]
            return {_JsonKey.ERROR: None, _JsonKey.RESULT: fake_result}

        monkeypatch.setattr(client, "_post_script", fake_post_script)

        sabotage, unknown_value, low_bat = await client.get_service_messages()

        assert sabotage.name == "AL-NEQ0632439:1.ERROR-7"
        assert sabotage.message_code == "ERROR"
        assert sabotage.value == "7"
        assert sabotage.value_text == "SABOTAGE"
        assert sabotage.display_name == "Sabotage"
        assert unknown_value.message_code == "ERROR"
        assert unknown_value.value == "3"
        assert unknown_value.display_name == "Error (3)"
        assert low_bat.message_code == "LOW_BAT"
        assert low_bat.value == ""
        assert low_bat.display_name == "Low Battery"

        await client.stop()

    @pytest.mark.asyncio
    async def test_get_service_messages_filter_by_type(
        self, aiohttp_session: ClientSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Test get_service_messages with message_type filter returns only matching messages."""
        conn_state = hmcu.CentralConnectionState()
        client = AioJsonRpcAioHttpClient(
            username="u",
            password="p",
            device_url="http://example",
            connection_state=conn_state,
            client_session=aiohttp_session,
            tls=False,
        )

        fake_result = [
            {
                "id": "1234",
                "name": "CONFIG%20PENDING",
                "timestamp": "2024-01-15 10:30:00",
                "type": 2,  # CONFIG_PENDING
                "address": "VCU0000001:0",
                "device_name": "Test%20Device",
            },
            {
                "id": "9012",
                "name": "LOW%20BAT",
                "timestamp": "2024-01-15 12:00:00",
                "type": 0,  # GENERIC
                "address": "",
                "device_name": "",
            },
        ]

        async def fake_post_script(*, script_name: str, extra_params=None, keep_session=True):  # type: ignore[no-untyped-def]
            return {_JsonKey.ERROR: None, _JsonKey.RESULT: fake_result}

        monkeypatch.setattr(client, "_post_script", fake_post_script)

        # Without filter, should return all 2 messages
        all_messages = await client.get_service_messages()
        assert len(all_messages) == 2

        # With message_type=CONFIG_PENDING filter
        config_messages = await client.get_service_messages(message_type=ServiceMessageType.CONFIG_PENDING)
        assert len(config_messages) == 1
        assert config_messages[0].msg_id == "1234"

        # With message_type=GENERIC filter
        generic_messages = await client.get_service_messages(message_type=ServiceMessageType.GENERIC)
        assert len(generic_messages) == 1
        assert generic_messages[0].msg_id == "9012"

        await client.stop()

    @pytest.mark.asyncio
    async def test_get_service_messages_json_decode_error(
        self, aiohttp_session: ClientSession, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Test get_service_messages handles JSONDecodeError gracefully."""
        conn_state = hmcu.CentralConnectionState()
        client = AioJsonRpcAioHttpClient(
            username="u",
            password="p",
            device_url="http://example",
            connection_state=conn_state,
            client_session=aiohttp_session,
            tls=False,
        )

        async def fake_post_script(*, script_name: str, extra_params=None, keep_session=True):  # type: ignore[no-untyped-def]
            raise compat.JSONDecodeError("bad json")

        monkeypatch.setattr(client, "_post_script", fake_post_script)

        messages = await client.get_service_messages()

        assert messages == ()

        await client.stop()

    @pytest.mark.asyncio
    async def test_get_service_messages_success(
        self, aiohttp_session: ClientSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Test get_service_messages returns parsed service messages."""
        conn_state = hmcu.CentralConnectionState()
        client = AioJsonRpcAioHttpClient(
            username="u",
            password="p",
            device_url="http://example",
            connection_state=conn_state,
            client_session=aiohttp_session,
            tls=False,
        )

        fake_result = [
            {
                "id": "1234",
                "name": "CONFIG%20PENDING",
                "timestamp": "2024-01-15 10:30:00",
                "type": 2,
                "address": "VCU0000001:0",
                "device_name": "Test%20Device",
            },
            {
                "id": "5678",
                "name": "LOW%20BAT",
                "timestamp": "2024-01-15 11:00:00",
                "type": 0,
                "address": "",
                "device_name": "",
            },
        ]

        async def fake_post_script(*, script_name: str, extra_params=None, keep_session=True):  # type: ignore[no-untyped-def]
            return {_JsonKey.ERROR: None, _JsonKey.RESULT: fake_result}

        monkeypatch.setattr(client, "_post_script", fake_post_script)

        messages = await client.get_service_messages()

        assert len(messages) == 2
        assert messages[0].msg_id == "1234"
        assert messages[0].name == "CONFIG PENDING"
        assert messages[0].timestamp == "2024-01-15 10:30:00"
        assert messages[0].msg_type == 2
        assert messages[0].address == "VCU0000001:0"
        assert messages[0].device_name == "Test Device"
        assert messages[1].msg_id == "5678"
        assert messages[1].name == "LOW BAT"
        assert messages[1].address == ""

        await client.stop()

    @pytest.mark.asyncio
    async def test_get_system_update_info_json_decode_error(
        self, aiohttp_session: ClientSession, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Test get_system_update_info handles JSONDecodeError gracefully."""
        conn_state = hmcu.CentralConnectionState()
        client = AioJsonRpcAioHttpClient(
            username="u",
            password="p",
            device_url="http://example",
            connection_state=conn_state,
            client_session=aiohttp_session,
            tls=False,
        )

        async def fake_post_script(*, script_name: str, extra_params=None, keep_session=True):  # type: ignore[no-untyped-def]
            raise compat.JSONDecodeError("bad json")

        monkeypatch.setattr(client, "_post_script", fake_post_script)

        update_info = await client.get_system_update_info()

        assert update_info.current_firmware == ""
        assert update_info.available_firmware == ""
        assert update_info.update_available is False

        await client.stop()

    @pytest.mark.asyncio
    async def test_get_system_update_info_no_update(
        self, aiohttp_session: ClientSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Test get_system_update_info when no update is available."""
        conn_state = hmcu.CentralConnectionState()
        client = AioJsonRpcAioHttpClient(
            username="u",
            password="p",
            device_url="http://example",
            connection_state=conn_state,
            client_session=aiohttp_session,
            tls=False,
        )

        fake_result = {
            "current_firmware": "3.65.11.20231024",
            "available_firmware": "",
            "update_available": False,
        }

        async def fake_post_script(*, script_name: str, extra_params=None, keep_session=True):  # type: ignore[no-untyped-def]
            return {_JsonKey.ERROR: None, _JsonKey.RESULT: fake_result}

        monkeypatch.setattr(client, "_post_script", fake_post_script)

        update_info = await client.get_system_update_info()

        assert update_info.current_firmware == "3.65.11.20231024"
        assert update_info.available_firmware == ""
        assert update_info.update_available is False

        await client.stop()

    @pytest.mark.asyncio
    async def test_get_system_update_info_update_available(
        self, aiohttp_session: ClientSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Test get_system_update_info when update is available."""
        conn_state = hmcu.CentralConnectionState()
        client = AioJsonRpcAioHttpClient(
            username="u",
            password="p",
            device_url="http://example",
            connection_state=conn_state,
            client_session=aiohttp_session,
            tls=False,
        )

        fake_result = {
            "current_firmware": "3.61.7.20230320",
            "available_firmware": "3.65.11.20231024",
            "update_available": True,
        }

        async def fake_post_script(*, script_name: str, extra_params=None, keep_session=True):  # type: ignore[no-untyped-def]
            return {_JsonKey.ERROR: None, _JsonKey.RESULT: fake_result}

        monkeypatch.setattr(client, "_post_script", fake_post_script)

        update_info = await client.get_system_update_info()

        assert update_info.current_firmware == "3.61.7.20230320"
        assert update_info.available_firmware == "3.65.11.20231024"
        assert update_info.update_available is True

        await client.stop()

    @pytest.mark.asyncio
    async def test_rename_channel_failure(
        self, aiohttp_session: ClientSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Test rename_channel returns False on failure."""
        conn_state = hmcu.CentralConnectionState()
        client = AioJsonRpcAioHttpClient(
            username="u",
            password="p",
            device_url="http://example",
            connection_state=conn_state,
            client_session=aiohttp_session,
            tls=False,
        )

        async def fake_post(*, method: str, extra_params: dict[str, Any] | None = None) -> dict[str, Any]:
            assert method == "Channel.setName"
            return {_JsonKey.ERROR: None, _JsonKey.RESULT: False}

        monkeypatch.setattr(client, "_post", fake_post)

        result = await client.rename_channel(ise_id=99999, new_name="New Channel")

        assert result is False

        await client.stop()

    @pytest.mark.asyncio
    async def test_rename_channel_success(
        self, aiohttp_session: ClientSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Test rename_channel returns True on success."""
        conn_state = hmcu.CentralConnectionState()
        client = AioJsonRpcAioHttpClient(
            username="u",
            password="p",
            device_url="http://example",
            connection_state=conn_state,
            client_session=aiohttp_session,
            tls=False,
        )

        async def fake_post(*, method: str, extra_params: dict[str, Any] | None = None) -> dict[str, Any]:
            assert method == "Channel.setName"
            assert extra_params is not None
            assert extra_params.get("id") == 12346
            assert extra_params.get("name") == "New Channel"
            return {_JsonKey.ERROR: None, _JsonKey.RESULT: True}

        monkeypatch.setattr(client, "_post", fake_post)

        result = await client.rename_channel(ise_id=12346, new_name="New Channel")

        assert result is True

        await client.stop()

    @pytest.mark.asyncio
    async def test_rename_device_failure(self, aiohttp_session: ClientSession, monkeypatch: pytest.MonkeyPatch) -> None:
        """Test rename_device returns False on failure."""
        conn_state = hmcu.CentralConnectionState()
        client = AioJsonRpcAioHttpClient(
            username="u",
            password="p",
            device_url="http://example",
            connection_state=conn_state,
            client_session=aiohttp_session,
            tls=False,
        )

        async def fake_post(*, method: str, extra_params: dict[str, Any] | None = None) -> dict[str, Any]:
            assert method == "Device.setName"
            return {_JsonKey.ERROR: None, _JsonKey.RESULT: False}

        monkeypatch.setattr(client, "_post", fake_post)

        result = await client.rename_device(ise_id=99999, new_name="New Name")

        assert result is False

        await client.stop()

    @pytest.mark.asyncio
    async def test_rename_device_success(self, aiohttp_session: ClientSession, monkeypatch: pytest.MonkeyPatch) -> None:
        """Test rename_device returns True on success."""
        conn_state = hmcu.CentralConnectionState()
        client = AioJsonRpcAioHttpClient(
            username="u",
            password="p",
            device_url="http://example",
            connection_state=conn_state,
            client_session=aiohttp_session,
            tls=False,
        )

        async def fake_post(*, method: str, extra_params: dict[str, Any] | None = None) -> dict[str, Any]:
            assert method == "Device.setName"
            assert extra_params is not None
            assert extra_params.get("id") == 12345
            assert extra_params.get("name") == "New Name"
            return {_JsonKey.ERROR: None, _JsonKey.RESULT: True}

        monkeypatch.setattr(client, "_post", fake_post)

        result = await client.rename_device(ise_id=12345, new_name="New Name")

        assert result is True

        await client.stop()


class TestJsonRpcClientNewCoverage:
    """Additional tests to improve coverage for previously untested methods."""

    @pytest.mark.asyncio
    async def test_acknowledge_message_json_decode_error(
        self, aiohttp_session: ClientSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """acknowledge_message returns False on JSONDecodeError."""
        client = self._make_client(aiohttp_session)

        async def fake_post_script(*, script_name: str, extra_params: Any = None, keep_session: bool = True) -> None:
            raise compat.JSONDecodeError("bad json")

        monkeypatch.setattr(client, "_post_script", fake_post_script)
        result = await client.acknowledge_message(message_id="99")
        assert result is False
        await client.stop()

    @pytest.mark.asyncio
    async def test_acknowledge_message_success(
        self, aiohttp_session: ClientSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """acknowledge_message returns True when the script reports success."""
        client = self._make_client(aiohttp_session)

        async def fake_post_script(
            *, script_name: str, extra_params: Any = None, keep_session: bool = True
        ) -> dict[str, Any]:
            return {_JsonKey.ERROR: None, _JsonKey.RESULT: {_JsonKey.SUCCESS: True}}

        monkeypatch.setattr(client, "_post_script", fake_post_script)
        result = await client.acknowledge_message(message_id="42")
        assert result is True
        await client.stop()

    @pytest.mark.asyncio
    async def test_create_backup_start_json_decode_error(
        self, aiohttp_session: ClientSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """create_backup_start returns False on JSONDecodeError."""
        client = self._make_client(aiohttp_session)

        async def fake_post_script(*, script_name: str, extra_params: Any = None, keep_session: bool = True) -> None:
            raise compat.JSONDecodeError("bad json")

        monkeypatch.setattr(client, "_post_script", fake_post_script)
        result = await client.create_backup_start()
        assert result is False
        await client.stop()

    @pytest.mark.asyncio
    async def test_create_backup_start_success(
        self, aiohttp_session: ClientSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """create_backup_start returns True when the script reports success."""
        client = self._make_client(aiohttp_session)

        async def fake_post_script(
            *, script_name: str, extra_params: Any = None, keep_session: bool = True
        ) -> dict[str, Any]:
            return {_JsonKey.ERROR: None, _JsonKey.RESULT: {_JsonKey.SUCCESS: True}}

        monkeypatch.setattr(client, "_post_script", fake_post_script)
        result = await client.create_backup_start()
        assert result is True
        await client.stop()

    @pytest.mark.asyncio
    async def test_create_backup_status_completed(
        self, aiohttp_session: ClientSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """create_backup_status returns COMPLETED status when backup finished."""
        from aiohomematic.const import BackupStatus

        client = self._make_client(aiohttp_session)

        async def fake_post_script(
            *, script_name: str, extra_params: Any = None, keep_session: bool = True
        ) -> dict[str, Any]:
            return {
                _JsonKey.ERROR: None,
                _JsonKey.RESULT: {_JsonKey.STATUS: "completed"},
            }

        monkeypatch.setattr(client, "_post_script", fake_post_script)
        result = await client.create_backup_status()
        assert result.status == BackupStatus.COMPLETED
        await client.stop()

    @pytest.mark.asyncio
    async def test_create_backup_status_json_decode_error(
        self, aiohttp_session: ClientSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """create_backup_status returns IDLE BackupStatusData on JSONDecodeError."""
        from aiohomematic.const import BackupStatus

        client = self._make_client(aiohttp_session)

        async def fake_post_script(*, script_name: str, extra_params: Any = None, keep_session: bool = True) -> None:
            raise compat.JSONDecodeError("bad json")

        monkeypatch.setattr(client, "_post_script", fake_post_script)
        result = await client.create_backup_status()
        assert result.status == BackupStatus.IDLE
        await client.stop()

    @pytest.mark.asyncio
    async def test_create_backup_status_running(
        self, aiohttp_session: ClientSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """create_backup_status returns RUNNING status with metadata when backup is in progress."""
        from aiohomematic.const import BackupStatus

        client = self._make_client(aiohttp_session)

        async def fake_post_script(
            *, script_name: str, extra_params: Any = None, keep_session: bool = True
        ) -> dict[str, Any]:
            return {
                _JsonKey.ERROR: None,
                _JsonKey.RESULT: {
                    _JsonKey.STATUS: "running",
                    _JsonKey.FILE: "/usr/local/backup.tar.gz",
                    _JsonKey.FILENAME: "backup.tar.gz",
                    _JsonKey.SIZE: 1024,
                },
            }

        monkeypatch.setattr(client, "_post_script", fake_post_script)
        result = await client.create_backup_status()
        assert result.status == BackupStatus.RUNNING
        assert result.filename == "backup.tar.gz"
        assert result.size == 1024
        await client.stop()

    @pytest.mark.asyncio
    async def test_create_backup_status_unknown_falls_back_to_idle(
        self, aiohttp_session: ClientSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """create_backup_status falls back to IDLE for unknown status strings."""
        from aiohomematic.const import BackupStatus

        client = self._make_client(aiohttp_session)

        async def fake_post_script(
            *, script_name: str, extra_params: Any = None, keep_session: bool = True
        ) -> dict[str, Any]:
            return {
                _JsonKey.ERROR: None,
                _JsonKey.RESULT: {_JsonKey.STATUS: "totally_unknown_status"},
            }

        monkeypatch.setattr(client, "_post_script", fake_post_script)
        result = await client.create_backup_status()
        assert result.status == BackupStatus.IDLE
        await client.stop()

        async def fake_login_or_renew() -> None:
            pass

        monkeypatch.setattr(client, "_login_or_renew", fake_login_or_renew)

        class _FakeErrorResponse:
            status = 503

            async def __aenter__(self) -> Self:
                return self

            async def __aexit__(self, *args: object) -> None:
                pass

            async def read(self) -> bytes:
                return b""

        monkeypatch.setattr(client._client_session, "get", lambda *a, **kw: _FakeErrorResponse())

        result = await client.download_backup()
        assert result is None
        await client.stop()

    @pytest.mark.asyncio
    async def test_download_backup_http_error(
        self, aiohttp_session: ClientSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """download_backup returns None when the HTTP GET returns a non-200 status."""
        client = self._make_client(aiohttp_session)
        client._session_id = "my-sid"  # type: ignore[attr-defined]

        async def fake_login_or_renew() -> None:
            pass

        monkeypatch.setattr(client, "_login_or_renew", fake_login_or_renew)

        class _FakeBadResponse:
            status = 500

            async def __aenter__(self) -> Self:
                return self

            async def __aexit__(self, *args: object) -> None:
                pass

            async def read(self) -> bytes:
                return b""

        monkeypatch.setattr(client._client_session, "get", lambda *a, **kw: _FakeBadResponse())

        result = await client.download_backup()
        assert result is None
        await client.stop()

    @pytest.mark.asyncio
    async def test_download_backup_no_session_after_login(
        self, aiohttp_session: ClientSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """download_backup returns None when session_id remains None after login attempt."""
        client = self._make_client(aiohttp_session)
        # session_id stays None

        async def fake_login_or_renew() -> None:
            pass  # does NOT set _session_id

        monkeypatch.setattr(client, "_login_or_renew", fake_login_or_renew)
        await client.download_backup()

        await client.stop()

    @pytest.mark.asyncio
    async def test_download_backup_success(
        self, aiohttp_session: ClientSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """download_backup returns bytes content when the HTTP GET returns 200."""
        client = self._make_client(aiohttp_session)
        client._session_id = "my-sid"  # type: ignore[attr-defined]

        # Patch _login_or_renew so it does nothing (session already set)
        async def fake_login_or_renew() -> None:
            pass

        monkeypatch.setattr(client, "_login_or_renew", fake_login_or_renew)

        fake_content = b"PKzip-backup-data"

        class _FakeGetResponse:
            status = 200

            async def __aenter__(self) -> Self:
                return self

            async def __aexit__(self, *args: object) -> None:
                pass

            @property
            def content(self) -> Self:
                return self

            async def iter_chunked(self, n: int) -> AsyncIterator[bytes]:
                yield fake_content

        monkeypatch.setattr(client._client_session, "get", lambda *a, **kw: _FakeGetResponse())

        result = await client.download_backup()
        assert result == fake_content
        await client.stop()

    @pytest.mark.asyncio
    async def test_download_firmware_http_failure(
        self, aiohttp_session: ClientSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """download_firmware returns False when backend returns non-200 status."""
        client = self._make_client(aiohttp_session)
        client._session_id = "my-sid"  # type: ignore[attr-defined]

        async def fake_login_or_renew() -> None:
            pass

        monkeypatch.setattr(client, "_login_or_renew", fake_login_or_renew)

        class _FakeBadPostResponse:
            status = 500

            async def __aenter__(self) -> Self:
                return self

            async def __aexit__(self, *args: object) -> None:
                pass

        monkeypatch.setattr(client._client_session, "post", lambda *a, **kw: _FakeBadPostResponse())

        result = await client.download_firmware(firmware_url="http://example.com/firmware.bin")
        assert result is False
        await client.stop()

    @pytest.mark.asyncio
    async def test_download_firmware_invalid_url(self, aiohttp_session: ClientSession) -> None:
        """download_firmware returns False immediately for non-http(s) firmware URLs."""
        client = self._make_client(aiohttp_session)
        result = await client.download_firmware(firmware_url="ftp://evil.example/fw.bin")
        assert result is False
        await client.stop()

    @pytest.mark.asyncio
    async def test_download_firmware_no_session_after_login(
        self, aiohttp_session: ClientSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """download_firmware returns False when no session after login."""
        client = self._make_client(aiohttp_session)

        async def fake_login_or_renew() -> None:
            pass

        monkeypatch.setattr(client, "_login_or_renew", fake_login_or_renew)
        # session_id is None by default
        result = await client.download_firmware(firmware_url="http://example.com/fw.bin")
        assert result is False
        await client.stop()

    @pytest.mark.asyncio
    async def test_download_firmware_success(
        self, aiohttp_session: ClientSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """download_firmware returns True when the backend POST responds with 200."""
        client = self._make_client(aiohttp_session)
        client._session_id = "my-sid"  # type: ignore[attr-defined]

        async def fake_login_or_renew() -> None:
            pass

    @pytest.mark.asyncio
    async def test_get_alarm_messages_empty(
        self, aiohttp_session: ClientSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """get_alarm_messages returns empty tuple when result is empty list."""
        client = self._make_client(aiohttp_session)

        async def fake_post_script(
            *, script_name: str, extra_params: Any = None, keep_session: bool = True
        ) -> dict[str, Any]:
            return {_JsonKey.ERROR: None, _JsonKey.RESULT: []}

        monkeypatch.setattr(client, "_post_script", fake_post_script)
        result = await client.get_alarm_messages()
        assert result == ()
        await client.stop()

    @pytest.mark.asyncio
    async def test_get_alarm_messages_json_decode_error(
        self, aiohttp_session: ClientSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """get_alarm_messages returns empty tuple on JSONDecodeError."""
        client = self._make_client(aiohttp_session)

        async def fake_post_script(*, script_name: str, extra_params: Any = None, keep_session: bool = True) -> None:
            raise compat.JSONDecodeError("bad json")

        monkeypatch.setattr(client, "_post_script", fake_post_script)
        result = await client.get_alarm_messages()
        assert result == ()
        await client.stop()

    @pytest.mark.asyncio
    async def test_get_alarm_messages_success(
        self, aiohttp_session: ClientSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """get_alarm_messages parses and returns AlarmMessageData tuples."""
        client = self._make_client(aiohttp_session)

        async def fake_post_script(
            *, script_name: str, extra_params: Any = None, keep_session: bool = True
        ) -> dict[str, Any]:
            return {
                _JsonKey.ERROR: None,
                _JsonKey.RESULT: [
                    {
                        _JsonKey.ID: "1",
                        _JsonKey.NAME: "ALARM%20ONE",
                        _JsonKey.DESCRIPTION: "desc",
                        _JsonKey.TIMESTAMP: "2024-01-01 00:00:00",
                        _JsonKey.LAST_TIMESTAMP: "2024-01-01 01:00:00",
                        _JsonKey.COUNTER: 3,
                        _JsonKey.LAST_TRIGGER: "trigger",
                        _JsonKey.ROOMS: "Room%201",
                    }
                ],
            }

        monkeypatch.setattr(client, "_post_script", fake_post_script)
        result = await client.get_alarm_messages()
        assert len(result) == 1
        assert result[0].alarm_id == "1"
        assert result[0].name == "ALARM ONE"
        assert result[0].counter == 3
        await client.stop()

    @pytest.mark.asyncio
    async def test_get_all_programs_empty_result(
        self, aiohttp_session: ClientSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """get_all_programs returns empty tuple when backend returns no programs."""
        client = self._make_client(aiohttp_session)
        client._session_id = "s"  # type: ignore[attr-defined]
        client._supported_methods = None  # type: ignore[attr-defined]

        async def fake_post(
            *,
            method: _JsonRpcMethod,
            extra_params: Any = None,
            use_default_params: bool = True,
            keep_session: bool = True,
        ) -> dict[str, Any]:
            return {_JsonKey.ERROR: None, _JsonKey.RESULT: None}

        monkeypatch.setattr(client, "_post", fake_post)
        result = await client.get_all_programs(markers=())
        assert result == ()
        await client.stop()

    @pytest.mark.asyncio
    async def test_get_all_programs_keeps_programs_without_copy_flag(
        self, aiohttp_session: ClientSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """get_all_programs keeps every program when the description script carries no isCopy flag."""
        client = self._make_client(aiohttp_session)
        client._session_id = "s"  # type: ignore[attr-defined]
        client._supported_methods = None  # type: ignore[attr-defined]

        async def fake_post(
            *,
            method: _JsonRpcMethod,
            extra_params: Any = None,
            use_default_params: bool = True,
            keep_session: bool = True,
        ) -> dict[str, Any]:
            return {
                _JsonKey.ERROR: None,
                _JsonKey.RESULT: [
                    {
                        _JsonKey.ID: "p1",
                        _JsonKey.NAME: "Program",
                        _JsonKey.IS_ACTIVE: True,
                        _JsonKey.IS_INTERNAL: False,
                        _JsonKey.LAST_EXECUTE_TIME: "2026-10-16 19:20:00",
                    },
                ],
            }

        async def fake_post_script(
            *, script_name: str, extra_params: Any = None, keep_session: bool = True
        ) -> dict[str, Any]:
            return {_JsonKey.ERROR: None, _JsonKey.RESULT: [{_JsonKey.ID: "p1", _JsonKey.DESCRIPTION: "desc"}]}

        monkeypatch.setattr(client, "_post", fake_post)
        monkeypatch.setattr(client, "_post_script", fake_post_script)

        result = await client.get_all_programs(markers=())
        assert [(p.pid, p.description) for p in result] == [("p1", "desc")]
        await client.stop()

    @pytest.mark.asyncio
    async def test_get_all_programs_skips_edit_copies(
        self, aiohttp_session: ClientSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """get_all_programs skips the copy the CCU WebUI creates while a program is open in the editor."""
        client = self._make_client(aiohttp_session)
        client._session_id = "s"  # type: ignore[attr-defined]
        client._supported_methods = None  # type: ignore[attr-defined]

        async def fake_post(
            *,
            method: _JsonRpcMethod,
            extra_params: Any = None,
            use_default_params: bool = True,
            keep_session: bool = True,
        ) -> dict[str, Any]:
            # Program.getAll returns the edit copy like any other program: same name, inactive.
            return {
                _JsonKey.ERROR: None,
                _JsonKey.RESULT: [
                    {
                        _JsonKey.ID: "8627",
                        _JsonKey.NAME: "Auto_USV_H1_DG",
                        _JsonKey.IS_ACTIVE: True,
                        _JsonKey.IS_INTERNAL: False,
                        _JsonKey.LAST_EXECUTE_TIME: "2026-10-16 19:20:00",
                    },
                    {
                        _JsonKey.ID: "16857",
                        _JsonKey.NAME: "Auto_USV_H1_DG",
                        _JsonKey.IS_ACTIVE: False,
                        _JsonKey.IS_INTERNAL: False,
                        _JsonKey.LAST_EXECUTE_TIME: "2026-10-16 19:20:00",
                    },
                ],
            }

        async def fake_post_script(
            *, script_name: str, extra_params: Any = None, keep_session: bool = True
        ) -> dict[str, Any]:
            return {
                _JsonKey.ERROR: None,
                _JsonKey.RESULT: [
                    {_JsonKey.ID: "8627", _JsonKey.DESCRIPTION: "", _JsonKey.IS_COPY: False},
                    {_JsonKey.ID: "16857", _JsonKey.DESCRIPTION: "", _JsonKey.IS_COPY: True},
                ],
            }

        monkeypatch.setattr(client, "_post", fake_post)
        monkeypatch.setattr(client, "_post_script", fake_post_script)

        result = await client.get_all_programs(markers=())
        assert [p.pid for p in result] == ["8627"]
        await client.stop()

    @pytest.mark.asyncio
    async def test_get_all_programs_with_marker_filters_internal(
        self, aiohttp_session: ClientSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """get_all_programs with markers excludes internal programs not matching any marker."""
        client = self._make_client(aiohttp_session)
        client._session_id = "s"  # type: ignore[attr-defined]
        client._supported_methods = None  # type: ignore[attr-defined]

        async def fake_post(
            *,
            method: _JsonRpcMethod,
            extra_params: Any = None,
            use_default_params: bool = True,
            keep_session: bool = True,
        ) -> dict[str, Any]:
            return {
                _JsonKey.ERROR: None,
                _JsonKey.RESULT: [
                    {
                        _JsonKey.ID: "ext1",
                        _JsonKey.NAME: "External Program",
                        _JsonKey.IS_ACTIVE: True,
                        _JsonKey.IS_INTERNAL: False,
                        _JsonKey.LAST_EXECUTE_TIME: "2024-01-01T00:00:00",
                    },
                    {
                        _JsonKey.ID: "int1",
                        _JsonKey.NAME: "Internal Program",
                        _JsonKey.IS_ACTIVE: True,
                        _JsonKey.IS_INTERNAL: True,
                        _JsonKey.LAST_EXECUTE_TIME: "2024-01-01T00:00:00",
                    },
                ],
            }

        async def fake_prog_details() -> _ProgramDetails:
            return _ProgramDetails(descriptions={"ext1": "#HAHM# External"}, copy_ids=frozenset())

        monkeypatch.setattr(client, "_post", fake_post)
        monkeypatch.setattr(client, "_get_program_details", fake_prog_details)

        # When markers does NOT include INTERNAL, internal programs are excluded
        result = await client.get_all_programs(markers=(DescriptionMarker.HAHM,))
        ids = [p.pid for p in result]
        assert "int1" not in ids
        # ext1 matches the HAHM marker via description
        assert "ext1" in ids
        await client.stop()

    @pytest.mark.asyncio
    async def test_get_inbox_devices_empty(
        self, aiohttp_session: ClientSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """get_inbox_devices returns empty tuple when no devices are in the inbox."""
        client = self._make_client(aiohttp_session)

        async def fake_post_script(
            *, script_name: str, extra_params: Any = None, keep_session: bool = True
        ) -> dict[str, Any]:
            return {_JsonKey.ERROR: None, _JsonKey.RESULT: []}

        monkeypatch.setattr(client, "_post_script", fake_post_script)
        result = await client.get_inbox_devices()
        assert result == ()
        await client.stop()

    @pytest.mark.asyncio
    async def test_get_inbox_devices_json_decode_error(
        self, aiohttp_session: ClientSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """get_inbox_devices returns empty tuple on JSONDecodeError."""
        client = self._make_client(aiohttp_session)

        async def fake_post_script(*, script_name: str, extra_params: Any = None, keep_session: bool = True) -> None:
            raise compat.JSONDecodeError("bad json")

        monkeypatch.setattr(client, "_post_script", fake_post_script)
        result = await client.get_inbox_devices()
        assert result == ()
        await client.stop()

    @pytest.mark.asyncio
    async def test_get_inbox_devices_success(
        self, aiohttp_session: ClientSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """get_inbox_devices returns populated InboxDeviceData tuples."""
        client = self._make_client(aiohttp_session)

        async def fake_post_script(
            *, script_name: str, extra_params: Any = None, keep_session: bool = True
        ) -> dict[str, Any]:
            return {
                _JsonKey.ERROR: None,
                _JsonKey.RESULT: [
                    {
                        _JsonKey.ID: 7,
                        _JsonKey.ADDRESS: "VCU1234567",
                        _JsonKey.NAME: "My%20Device",
                        _JsonKey.TYPE: "HmIP-SWDO",
                        _JsonKey.INTERFACE: "HmIP-RF",
                    }
                ],
            }

        monkeypatch.setattr(client, "_post_script", fake_post_script)
        result = await client.get_inbox_devices()
        assert len(result) == 1
        assert result[0].device_id == 7
        assert result[0].address == "VCU1234567"
        assert result[0].name == "My Device"
        assert result[0].device_type == "HmIP-SWDO"
        await client.stop()

    @pytest.mark.asyncio
    async def test_get_install_mode_returns_remaining_time(
        self, aiohttp_session: ClientSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """get_install_mode returns the remaining seconds from the backend response."""
        client = self._make_client(aiohttp_session)
        client._session_id = "s"  # type: ignore[attr-defined]
        client._supported_methods = None  # type: ignore[attr-defined]

        async def fake_post(
            *,
            method: _JsonRpcMethod,
            extra_params: Any = None,
            use_default_params: bool = True,
            keep_session: bool = True,
        ) -> dict[str, Any]:
            return {_JsonKey.ERROR: None, _JsonKey.RESULT: 42}

        monkeypatch.setattr(client, "_post", fake_post)
        result = await client.get_install_mode(interface=Interface.HMIP_RF)
        assert result == 42
        await client.stop()

    @pytest.mark.asyncio
    async def test_get_install_mode_returns_zero_when_no_result(
        self, aiohttp_session: ClientSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """get_install_mode returns 0 when result is falsy."""
        client = self._make_client(aiohttp_session)
        client._session_id = "s"  # type: ignore[attr-defined]
        client._supported_methods = None  # type: ignore[attr-defined]

        async def fake_post(
            *,
            method: _JsonRpcMethod,
            extra_params: Any = None,
            use_default_params: bool = True,
            keep_session: bool = True,
        ) -> dict[str, Any]:
            return {_JsonKey.ERROR: None, _JsonKey.RESULT: None}

        monkeypatch.setattr(client, "_post", fake_post)
        result = await client.get_install_mode(interface=Interface.HMIP_RF)
        assert result == 0
        await client.stop()

    @pytest.mark.asyncio
    async def test_has_credentials_false_empty_username(self, aiohttp_session: ClientSession) -> None:
        """_has_credentials returns False when username is empty."""
        conn_state = hmcu.CentralConnectionState()
        client = AioJsonRpcAioHttpClient(
            username="",
            password="pass",
            device_url="http://example",
            connection_state=conn_state,
            client_session=aiohttp_session,
            tls=False,
        )
        assert client._has_credentials is False
        await client.stop()

    @pytest.mark.asyncio
    async def test_has_credentials_true(self, aiohttp_session: ClientSession) -> None:
        """_has_credentials returns True when both username and password are non-empty."""
        client = self._make_client(aiohttp_session)
        assert client._has_credentials is True
        await client.stop()

    @pytest.mark.asyncio
    async def test_has_program_ids_false(self, aiohttp_session: ClientSession, monkeypatch: pytest.MonkeyPatch) -> None:
        """has_program_ids returns False when backend responds with None result."""
        client = self._make_client(aiohttp_session)
        client._session_id = "s"  # type: ignore[attr-defined]
        client._supported_methods = None  # type: ignore[attr-defined]

        async def fake_post(
            *,
            method: _JsonRpcMethod,
            extra_params: Any = None,
            use_default_params: bool = True,
            keep_session: bool = True,
        ) -> dict[str, Any]:
            return {_JsonKey.ERROR: None, _JsonKey.RESULT: None}

        monkeypatch.setattr(client, "_post", fake_post)
        result = await client.has_program_ids(ise_id=9999)
        assert result is False
        await client.stop()

    @pytest.mark.asyncio
    async def test_has_program_ids_true(self, aiohttp_session: ClientSession, monkeypatch: pytest.MonkeyPatch) -> None:
        """has_program_ids returns True when backend responds with truthy result."""
        client = self._make_client(aiohttp_session)
        client._session_id = "s"  # type: ignore[attr-defined]
        client._supported_methods = None  # type: ignore[attr-defined]

        async def fake_post(
            *,
            method: _JsonRpcMethod,
            extra_params: Any = None,
            use_default_params: bool = True,
            keep_session: bool = True,
        ) -> dict[str, Any]:
            return {_JsonKey.ERROR: None, _JsonKey.RESULT: True}

        monkeypatch.setattr(client, "_post", fake_post)
        result = await client.has_program_ids(ise_id=1234)
        assert result is True
        await client.stop()

    @pytest.mark.asyncio
    async def test_is_activated_false_when_no_session(self, aiohttp_session: ClientSession) -> None:
        """is_activated returns False when session_id is None."""
        client = self._make_client(aiohttp_session)
        assert client.is_activated is False
        await client.stop()

    @pytest.mark.asyncio
    async def test_is_activated_true_when_session_set(self, aiohttp_session: ClientSession) -> None:
        """is_activated returns True when session_id is populated."""
        client = self._make_client(aiohttp_session)
        client._session_id = "my-session"  # type: ignore[attr-defined]
        assert client.is_activated is True
        await client.stop()

    @pytest.mark.asyncio
    async def test_is_present_false(self, aiohttp_session: ClientSession, monkeypatch: pytest.MonkeyPatch) -> None:
        """is_present returns False when backend reports interface not present."""
        client = self._make_client(aiohttp_session)
        client._session_id = "s"  # type: ignore[attr-defined]
        client._supported_methods = None  # type: ignore[attr-defined]

        async def fake_post(
            *,
            method: _JsonRpcMethod,
            extra_params: Any = None,
            use_default_params: bool = True,
            keep_session: bool = True,
        ) -> dict[str, Any]:
            return {_JsonKey.ERROR: None, _JsonKey.RESULT: None}

        monkeypatch.setattr(client, "_post", fake_post)
        result = await client.is_present(interface=Interface.HMIP_RF)
        assert result is False
        await client.stop()

    @pytest.mark.asyncio
    async def test_is_present_true(self, aiohttp_session: ClientSession, monkeypatch: pytest.MonkeyPatch) -> None:
        """is_present returns True when backend confirms the interface is present."""
        client = self._make_client(aiohttp_session)
        client._session_id = "s"  # type: ignore[attr-defined]
        client._supported_methods = None  # type: ignore[attr-defined]

        async def fake_post(
            *,
            method: _JsonRpcMethod,
            extra_params: Any = None,
            use_default_params: bool = True,
            keep_session: bool = True,
        ) -> dict[str, Any]:
            return {_JsonKey.ERROR: None, _JsonKey.RESULT: True}

        monkeypatch.setattr(client, "_post", fake_post)
        result = await client.is_present(interface=Interface.HMIP_RF)
        assert result is True
        await client.stop()

    @pytest.mark.asyncio
    async def test_is_service_available_returns_false_when_login_returns_none(
        self, aiohttp_session: ClientSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """is_service_available returns False when _do_login returns None."""
        client = self._make_client(aiohttp_session)

        async def fake_do_login() -> None:
            return None

        monkeypatch.setattr(client, "_do_login", fake_do_login)
        result = await client.is_service_available()
        assert result is False
        await client.stop()

    @pytest.mark.asyncio
    async def test_is_service_available_success(
        self, aiohttp_session: ClientSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """is_service_available returns True when login succeeds."""
        client = self._make_client(aiohttp_session)

        async def fake_do_login() -> str:
            return "session-123"

        monkeypatch.setattr(client, "_do_login", fake_do_login)
        result = await client.is_service_available()
        assert result is True
        await client.stop()

    @pytest.mark.asyncio
    async def test_is_service_available_unavailable_on_exception(
        self, aiohttp_session: ClientSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """is_service_available returns False when login raises a homematic exception."""
        client = self._make_client(aiohttp_session)

        async def fake_do_login() -> None:
            raise NoConnectionException("unreachable")

        monkeypatch.setattr(client, "_do_login", fake_do_login)
        result = await client.is_service_available()
        assert result is False
        await client.stop()

    @pytest.mark.asyncio
    async def test_set_install_mode_hmip_success(
        self, aiohttp_session: ClientSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """set_install_mode_hmip returns True when the backend responds with a non-None result."""
        client = self._make_client(aiohttp_session)
        client._session_id = "s"  # type: ignore[attr-defined]
        client._supported_methods = None  # type: ignore[attr-defined]

        async def fake_post(
            *,
            method: _JsonRpcMethod,
            extra_params: Any = None,
            use_default_params: bool = True,
            keep_session: bool = True,
        ) -> dict[str, Any]:
            return {_JsonKey.ERROR: None, _JsonKey.RESULT: True}

        monkeypatch.setattr(client, "_post", fake_post)
        result = await client.set_install_mode_hmip(interface=Interface.HMIP_RF)
        assert result is True
        await client.stop()

    @pytest.mark.asyncio
    async def test_set_install_mode_hmip_with_device_address(
        self, aiohttp_session: ClientSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """set_install_mode_hmip passes device_address to the backend correctly."""
        client = self._make_client(aiohttp_session)
        client._session_id = "s"  # type: ignore[attr-defined]
        client._supported_methods = None  # type: ignore[attr-defined]

        captured: dict[str, Any] = {}

        async def fake_post(
            *,
            method: _JsonRpcMethod,
            extra_params: Any = None,
            use_default_params: bool = True,
            keep_session: bool = True,
        ) -> dict[str, Any]:
            captured["extra_params"] = extra_params
            return {_JsonKey.ERROR: None, _JsonKey.RESULT: True}

        monkeypatch.setattr(client, "_post", fake_post)
        result = await client.set_install_mode_hmip(
            interface=Interface.HMIP_RF,
            on=False,
            time=120,
            device_address="VCU1234567",
        )
        assert result is True
        assert captured["extra_params"]["address"] == "VCU1234567"
        assert captured["extra_params"]["on"] == "false"
        await client.stop()

    @pytest.mark.asyncio
    async def test_set_program_state_disable(
        self, aiohttp_session: ClientSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """set_program_state returns True and sends state='0' when disabling a program."""
        client = self._make_client(aiohttp_session)

        captured: dict[str, Any] = {}

        async def fake_post_script(
            *, script_name: str, extra_params: Any = None, keep_session: bool = True
        ) -> dict[str, Any]:
            captured["extra_params"] = extra_params
            return {_JsonKey.ERROR: None, _JsonKey.RESULT: None}

        monkeypatch.setattr(client, "_post_script", fake_post_script)
        result = await client.set_program_state(pid="p2", state=False)
        assert result is True
        assert captured["extra_params"][_JsonKey.STATE] == "0"
        await client.stop()

    @pytest.mark.asyncio
    async def test_set_program_state_enable(
        self, aiohttp_session: ClientSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """set_program_state returns True and sends state='1' when enabling a program."""
        client = self._make_client(aiohttp_session)

        captured: dict[str, Any] = {}

        async def fake_post_script(
            *, script_name: str, extra_params: Any = None, keep_session: bool = True
        ) -> dict[str, Any]:
            captured["extra_params"] = extra_params
            return {_JsonKey.ERROR: None, _JsonKey.RESULT: {"ok": True}}

        monkeypatch.setattr(client, "_post_script", fake_post_script)
        result = await client.set_program_state(pid="p1", state=True)
        assert result is True
        assert captured["extra_params"][_JsonKey.STATE] == "1"
        await client.stop()

    @pytest.mark.asyncio
    async def test_stop_closes_internal_session(self) -> None:
        """stop() closes the internally created session when no external session is provided."""
        conn_state = hmcu.CentralConnectionState()
        client = AioJsonRpcAioHttpClient(
            username="u",
            password="p",
            device_url="http://example",
            connection_state=conn_state,
            tls=False,
        )
        assert client._is_internal_session is True
        # stop() must not raise even without a real server
        await client.stop()
        assert client._client_session.closed is True

    @pytest.mark.asyncio
    async def test_stop_does_not_close_external_session(self, aiohttp_session: ClientSession) -> None:
        """stop() must not close an externally supplied session."""
        client = self._make_client(aiohttp_session)
        assert client._is_internal_session is False
        await client.stop()
        assert aiohttp_session.closed is False

    @pytest.mark.asyncio
    async def test_trigger_firmware_update_json_decode_error(
        self, aiohttp_session: ClientSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """trigger_firmware_update returns False on JSONDecodeError."""
        client = self._make_client(aiohttp_session)

        async def fake_post_script(*, script_name: str, extra_params: Any = None, keep_session: bool = True) -> None:
            raise compat.JSONDecodeError("bad json")

        monkeypatch.setattr(client, "_post_script", fake_post_script)
        result = await client.trigger_firmware_update()
        assert result is False
        await client.stop()

    @pytest.mark.asyncio
    async def test_trigger_firmware_update_not_triggered(
        self, aiohttp_session: ClientSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """trigger_firmware_update returns False when the script reports not triggered."""
        client = self._make_client(aiohttp_session)

        async def fake_post_script(
            *, script_name: str, extra_params: Any = None, keep_session: bool = True
        ) -> dict[str, Any]:
            return {
                _JsonKey.ERROR: None,
                _JsonKey.RESULT: {_JsonKey.SUCCESS: False, _JsonKey.MESSAGE: "not supported"},
            }

        monkeypatch.setattr(client, "_post_script", fake_post_script)
        result = await client.trigger_firmware_update()
        assert result is False
        await client.stop()

    @pytest.mark.asyncio
    async def test_trigger_firmware_update_success(
        self, aiohttp_session: ClientSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """trigger_firmware_update returns True when the script reports success."""
        client = self._make_client(aiohttp_session)

        async def fake_post_script(
            *, script_name: str, extra_params: Any = None, keep_session: bool = True
        ) -> dict[str, Any]:
            return {
                _JsonKey.ERROR: None,
                _JsonKey.RESULT: {_JsonKey.SUCCESS: True, _JsonKey.MESSAGE: "started"},
            }

        monkeypatch.setattr(client, "_post_script", fake_post_script)
        result = await client.trigger_firmware_update()
        assert result is True
        await client.stop()

    def _make_client(self, aiohttp_session: ClientSession) -> AioJsonRpcAioHttpClient:
        """Return a client configured for unit testing without real network access."""
        conn_state = hmcu.CentralConnectionState()
        return AioJsonRpcAioHttpClient(
            username="u",
            password="p",
            device_url="http://example",
            connection_state=conn_state,
            client_session=aiohttp_session,
            tls=False,
        )


class TestMessageCodeResolution:
    """Tests for the service message code and display name helpers."""

    @pytest.mark.parametrize(
        ("name", "expected"),
        [
            ("AL-NEQ0632439:1.ERROR-7", ("ERROR", "7")),
            ("AL-NEQ0632439:0.LOW_BAT", ("LOW_BAT", "")),
            ("AL-000D1A49A3D83F:0.STICKY_UNREACH", ("STICKY_UNREACH", "")),
            ("AL-ABC.123:1.UNREACH", ("UNREACH", "")),
            ("ERROR-7", ("ERROR", "7")),
            ("CONFIG PENDING", ("CONFIG PENDING", "")),
            ("AL-ABC:1.ERROR-", ("ERROR-", "")),
            ("AL-ABC:1.-7", ("-7", "")),
        ],
    )
    def test_extract_message_code(self, name: str, expected: tuple[str, str]) -> None:
        """Split the parameter after the last dot into code and numeric value."""
        assert _extract_message_code(name=name) == expected

    @pytest.mark.parametrize(
        ("message_code", "value", "value_text", "expected"),
        [
            ("ERROR", "7", "SABOTAGE", "Sabotage"),
            ("ERROR", "7", "SOMETHING_NEW", "Error: SOMETHING_NEW"),
            ("ERROR", "3", "", "Error (3)"),
            ("ERROR", "", "", "Error"),
            ("LOW_BAT", "", "", "Low Battery"),
            ("UNKNOWN_CUSTOM_CODE", "", "", "UNKNOWN_CUSTOM_CODE"),
            ("UNKNOWN_CUSTOM_CODE", "2", "", "UNKNOWN_CUSTOM_CODE (2)"),
        ],
    )
    def test_resolve_message_display_name(self, message_code: str, value: str, value_text: str, expected: str) -> None:
        """Prefer the CCU's value-list entry, then the code, then the raw value."""
        i18n.set_locale(locale="en")
        assert _resolve_message_display_name(message_code=message_code, value=value, value_text=value_text) == expected


_ALL_JSON_RPC_METHODS: Final = tuple(str(method) for method in _JsonRpcMethod)
_WITHOUT_VALUE_CHANGE_METHODS: Final = tuple(
    method for method in _ALL_JSON_RPC_METHODS if method not in {str(m) for m in _VALUE_CHANGE_METHODS}
)


class TestJsonRpcValueChange:
    """Test the ValueChange.* long-polling methods of the JSON-RPC client."""

    @staticmethod
    def _client(*, base_url: str, aiohttp_session: ClientSession) -> AioJsonRpcAioHttpClient:
        return AioJsonRpcAioHttpClient(
            username="user",
            password="pass",
            device_url=base_url,
            connection_state=hmcu.CentralConnectionState(),
            client_session=aiohttp_session,
            tls=False,
        )

    @staticmethod
    def _result(result: Any) -> dict[str, Any]:
        return {"error": None, "result": result}

    @pytest.mark.asyncio
    async def test_access_denied_raises_auth_failure(
        self, mock_json_rpc_server: tuple[MockJsonRpc, str], aiohttp_session: ClientSession
    ) -> None:
        """An 'access denied' error raises AuthFailure and marks the session unverified."""
        srv, base_url = mock_json_rpc_server
        srv.listed_methods = _ALL_JSON_RPC_METHODS

        async def poll(params: dict[str, Any]) -> dict[str, Any]:
            return {"error": {"name": "JSONRPCError", "code": 501, "message": "access denied (sess)"}, "result": None}

        srv.handlers["ValueChange.poll"] = poll
        client = self._client(base_url=base_url, aiohttp_session=aiohttp_session)
        await client.is_value_change_supported()
        assert client._last_session_id_refresh is not None
        with pytest.raises(AuthFailure):
            await client.poll_value_changes(client_id="c1", max_wait_ms=1000)
        assert client._last_session_id_refresh is None
        await client.stop()

    @pytest.mark.asyncio
    async def test_cancelled_poll_releases_lock(
        self, mock_json_rpc_server: tuple[MockJsonRpc, str], aiohttp_session: ClientSession
    ) -> None:
        """A cancelled poll releases the poll lock."""
        srv, base_url = mock_json_rpc_server
        srv.listed_methods = _ALL_JSON_RPC_METHODS
        entered = asyncio.Event()
        release = asyncio.Event()

        async def poll(params: dict[str, Any]) -> dict[str, Any]:
            entered.set()
            await release.wait()
            return self._result({"changes": [], "lost": 0})

        srv.handlers["ValueChange.poll"] = poll
        client = self._client(base_url=base_url, aiohttp_session=aiohttp_session)
        try:
            task = asyncio.create_task(client.poll_value_changes(client_id="c1", max_wait_ms=5000))
            await asyncio.wait_for(entered.wait(), timeout=5)
            assert client._value_change_poll_lock.locked()
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            assert task.cancelled()
            assert not client._value_change_poll_lock.locked()
        finally:
            release.set()
            await client.stop()

    @pytest.mark.asyncio
    async def test_check_supported_methods_ignores_value_change_methods(
        self,
        mock_json_rpc_server: tuple[MockJsonRpc, str],
        aiohttp_session: ClientSession,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A backend without only the ValueChange.* methods is not reported."""
        srv, base_url = mock_json_rpc_server
        srv.listed_methods = _WITHOUT_VALUE_CHANGE_METHODS
        client = self._client(base_url=base_url, aiohttp_session=aiohttp_session)
        with caplog.at_level(logging.WARNING):
            assert await client._check_supported_methods() is True
        assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
        assert await client.is_value_change_supported() is False
        await client.stop()

    def test_convert_value_changes_malformed(self) -> None:
        """A result without changes or lost raises ClientException."""
        with pytest.raises(ClientException):
            _convert_value_changes(result={"lost": 0})
        with pytest.raises(ClientException):
            _convert_value_changes(result={"changes": []})
        with pytest.raises(ClientException):
            _convert_value_changes(result={"changes": [{"value": 1}], "lost": 0})
        with pytest.raises(ClientException):
            _convert_value_changes(result=None)

    @pytest.mark.parametrize("code", [404, 406, 409])
    @pytest.mark.asyncio
    async def test_error_code_keeps_session(
        self, mock_json_rpc_server: tuple[MockJsonRpc, str], aiohttp_session: ClientSession, code: int
    ) -> None:
        """Error codes 404, 406 and 409 raise ValueChangeException and keep the session verified."""
        srv, base_url = mock_json_rpc_server
        srv.listed_methods = _ALL_JSON_RPC_METHODS

        async def poll(params: dict[str, Any]) -> dict[str, Any]:
            return {"error": {"name": "JSONRPCError", "code": code, "message": "nope"}, "result": None}

        srv.handlers["ValueChange.poll"] = poll
        client = self._client(base_url=base_url, aiohttp_session=aiohttp_session)
        with pytest.raises(ValueChangeException) as exc_info:
            await client.poll_value_changes(client_id="c1", max_wait_ms=1000)
        assert exc_info.value.code == code
        assert client._last_session_id_refresh is not None
        await client.stop()

    @pytest.mark.asyncio
    async def test_get_subscribed_values_and_unsubscribe(
        self, mock_json_rpc_server: tuple[MockJsonRpc, str], aiohttp_session: ClientSession
    ) -> None:
        """GetValues is converted like a poll; unsubscribe returns True only for a True result."""
        srv, base_url = mock_json_rpc_server
        srv.listed_methods = _ALL_JSON_RPC_METHODS

        async def get_values(params: dict[str, Any]) -> dict[str, Any]:
            return self._result({"changes": [{"id": "7", "value": 3}], "lost": 0})

        async def unsubscribe(params: dict[str, Any]) -> dict[str, Any]:
            return self._result(params["client"] == "c1")

        srv.handlers["ValueChange.getValues"] = get_values
        srv.handlers["ValueChange.unsubscribe"] = unsubscribe
        client = self._client(base_url=base_url, aiohttp_session=aiohttp_session)
        assert await client.get_subscribed_values(client_id="c1") == SysvarValueChanges(
            changes=(SysvarValueChange(vid="7", value=3),), lost=0
        )
        assert await client.unsubscribe_value_changes(client_id="c1") is True
        assert await client.unsubscribe_value_changes(client_id="other") is False
        await client.stop()

    @pytest.mark.asyncio
    async def test_is_value_change_supported(
        self, mock_json_rpc_server: tuple[MockJsonRpc, str], aiohttp_session: ClientSession
    ) -> None:
        """Supported only when system.listMethods lists all four ValueChange.* methods."""
        srv, base_url = mock_json_rpc_server
        srv.listed_methods = _ALL_JSON_RPC_METHODS
        client = self._client(base_url=base_url, aiohttp_session=aiohttp_session)
        assert await client.is_value_change_supported() is True
        await client.stop()

        srv.listed_methods = tuple(m for m in _ALL_JSON_RPC_METHODS if m != "ValueChange.getValues")
        client = self._client(base_url=base_url, aiohttp_session=aiohttp_session)
        assert await client.is_value_change_supported() is False
        await client.stop()

    @pytest.mark.parametrize(
        "failed_answer",
        [
            {"error": {"name": "JSONRPCError", "code": 500, "message": "boom"}, "result": None},
            {"error": None, "result": []},
        ],
    )
    @pytest.mark.asyncio
    async def test_is_value_change_supported_methods_unknown(
        self,
        mock_json_rpc_server: tuple[MockJsonRpc, str],
        aiohttp_session: ClientSession,
        failed_answer: dict[str, Any],
    ) -> None:
        """A failed or empty listMethods raises ClientException; a later successful fetch is used."""
        srv, base_url = mock_json_rpc_server
        answers: list[dict[str, Any]] = [
            failed_answer,
            self._result([{"name": name} for name in _ALL_JSON_RPC_METHODS]),
        ]

        async def list_methods(params: dict[str, Any]) -> dict[str, Any]:
            return answers.pop(0)

        srv.handlers["system.listMethods"] = list_methods
        client = self._client(base_url=base_url, aiohttp_session=aiohttp_session)
        with pytest.raises(ClientException) as exc_info:
            await client.is_value_change_supported()
        assert not isinstance(exc_info.value, ValueChangeException)
        assert not client._supported_methods
        assert await client.is_value_change_supported() is True
        assert answers == []
        list_calls = [r for r in srv.requests if r["method"] == "system.listMethods"]
        assert len(list_calls) == 2
        await client.stop()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("body", "content_type"),
        [
            ("null", "application/json"),  # empty JSON value
            ("{not json", "application/json"),  # undecodable, even after control-char sanitising
            ('{"result": {"changes": [], "lost": 0}}', "application/json"),  # no error key
            ('["error", "result"]', "application/json"),  # not an object
            ('{"error": "boom", "result": null}', "application/json"),  # error is not an object
        ],
    )
    async def test_malformed_answer_raises_client_exception(
        self,
        mock_json_rpc_server: tuple[MockJsonRpc, str],
        aiohttp_session: ClientSession,
        body: str,
        content_type: str,
    ) -> None:
        """A malformed ValueChange answer raises ClientException, never a non-Homematic exception."""
        srv, base_url = mock_json_rpc_server
        srv.listed_methods = _ALL_JSON_RPC_METHODS

        async def poll(params: dict[str, Any]) -> web.Response:
            return web.Response(text=body, content_type=content_type)

        srv.handlers["ValueChange.poll"] = poll
        client = self._client(base_url=base_url, aiohttp_session=aiohttp_session)
        with pytest.raises(ClientException):
            await client.poll_value_changes(client_id="c1", max_wait_ms=1000)
        await client.stop()

    @pytest.mark.asyncio
    async def test_poll_converts_result(
        self, mock_json_rpc_server: tuple[MockJsonRpc, str], aiohttp_session: ClientSession
    ) -> None:
        """Poll converts bool, int, float and str values, keeps lost and ignores time."""
        srv, base_url = mock_json_rpc_server
        srv.listed_methods = _ALL_JSON_RPC_METHODS

        async def poll(params: dict[str, Any]) -> dict[str, Any]:
            return self._result(
                {
                    "changes": [
                        {"id": "1", "value": True},
                        {"id": 2, "value": 5},
                        {"id": "3", "value": 21.5},
                        {"id": "4", "value": "text"},
                    ],
                    "lost": 3,
                    "time": 1733300000,
                }
            )

        srv.handlers["ValueChange.poll"] = poll
        client = self._client(base_url=base_url, aiohttp_session=aiohttp_session)
        result = await client.poll_value_changes(client_id="c1", max_wait_ms=1000)
        assert result == SysvarValueChanges(
            changes=(
                SysvarValueChange(vid="1", value=True),
                SysvarValueChange(vid="2", value=5),
                SysvarValueChange(vid="3", value=21.5),
                SysvarValueChange(vid="4", value="text"),
            ),
            lost=3,
        )
        assert [type(change.value) for change in result.changes] == [bool, int, float, str]
        assert srv.requests[-1]["params"]["client"] == "c1"

        async def malformed(params: dict[str, Any]) -> dict[str, Any]:
            return self._result({"lost": 0})

        srv.handlers["ValueChange.poll"] = malformed
        with pytest.raises(ClientException) as exc_info:
            await client.poll_value_changes(client_id="c1", max_wait_ms=1000)
        assert not isinstance(exc_info.value, ValueChangeException)
        await client.stop()

    @pytest.mark.asyncio
    async def test_poll_does_not_take_http_session_semaphore(
        self, mock_json_rpc_server: tuple[MockJsonRpc, str], aiohttp_session: ClientSession
    ) -> None:
        """A poll completes while every request semaphore slot is taken."""
        srv, base_url = mock_json_rpc_server
        srv.listed_methods = _ALL_JSON_RPC_METHODS

        async def poll(params: dict[str, Any]) -> dict[str, Any]:
            return self._result({"changes": [], "lost": 0})

        srv.handlers["ValueChange.poll"] = poll
        client = self._client(base_url=base_url, aiohttp_session=aiohttp_session)
        # login and listMethods go through the semaphore; do them first
        assert await client.is_value_change_supported() is True
        for _ in range(MAX_CONCURRENT_HTTP_SESSIONS):
            await client._http_session_semaphore.acquire()
        try:
            assert client._http_session_semaphore.locked()
            result = await asyncio.wait_for(client.poll_value_changes(client_id="c1", max_wait_ms=1000), timeout=5)
            assert result == SysvarValueChanges(changes=(), lost=0)
        finally:
            for _ in range(MAX_CONCURRENT_HTTP_SESSIONS):
                client._http_session_semaphore.release()
        await client.stop()

    @pytest.mark.asyncio
    async def test_poll_timeout_raises_no_connection(
        self,
        mock_json_rpc_server: tuple[MockJsonRpc, str],
        aiohttp_session: ClientSession,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A poll past its HTTP timeout raises NoConnectionException and leaves the circuit breaker alone."""
        srv, base_url = mock_json_rpc_server
        srv.listed_methods = _ALL_JSON_RPC_METHODS
        release = asyncio.Event()

        async def poll(params: dict[str, Any]) -> dict[str, Any]:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(release.wait(), timeout=2)
            return self._result({"changes": [], "lost": 0})

        srv.handlers["ValueChange.poll"] = poll
        monkeypatch.setattr(json_rpc_module, "VALUE_CHANGE_POLL_TIMEOUT_MARGIN", 0.1)
        client = self._client(base_url=base_url, aiohttp_session=aiohttp_session)
        assert await client.is_value_change_supported() is True
        failures_before = client._circuit_breaker._failure_count
        try:
            with pytest.raises(NoConnectionException):
                await client.poll_value_changes(client_id="c1", max_wait_ms=50)
            assert client._circuit_breaker._failure_count == failures_before
            assert client._circuit_breaker.is_available
            assert not client._value_change_poll_lock.locked()
        finally:
            release.set()
            await client.stop()

    @pytest.mark.asyncio
    async def test_second_poll_waits_for_lock(
        self, mock_json_rpc_server: tuple[MockJsonRpc, str], aiohttp_session: ClientSession
    ) -> None:
        """A second concurrent poll waits until the first one has finished."""
        srv, base_url = mock_json_rpc_server
        srv.listed_methods = _ALL_JSON_RPC_METHODS
        entered = asyncio.Event()
        release = asyncio.Event()
        calls: list[str] = []

        async def poll(params: dict[str, Any]) -> dict[str, Any]:
            calls.append(params["client"])
            entered.set()
            await release.wait()
            return self._result({"changes": [{"id": "1", "value": len(calls)}], "lost": 0})

        srv.handlers["ValueChange.poll"] = poll
        client = self._client(base_url=base_url, aiohttp_session=aiohttp_session)
        try:
            first = asyncio.create_task(client.poll_value_changes(client_id="first", max_wait_ms=5000))
            await asyncio.wait_for(entered.wait(), timeout=5)
            assert client._value_change_poll_lock.locked()
            second = asyncio.create_task(client.poll_value_changes(client_id="second", max_wait_ms=5000))
            await asyncio.sleep(0.1)
            assert not first.done()
            assert not second.done()
            assert calls == ["first"]
            release.set()
            first_result = await asyncio.wait_for(first, timeout=5)
            second_result = await asyncio.wait_for(second, timeout=5)
            assert calls == ["first", "second"]
            assert first_result.changes[0].value == 1
            assert second_result.changes[0].value == 2
            assert not client._value_change_poll_lock.locked()
        finally:
            release.set()
            await client.stop()

    @pytest.mark.asyncio
    async def test_subscribe_payload(
        self, mock_json_rpc_server: tuple[MockJsonRpc, str], aiohttp_session: ClientSession
    ) -> None:
        """Subscribe sends maxWait/minWait as JSON ints with the session id and no ids, and returns the client id."""
        srv, base_url = mock_json_rpc_server
        srv.listed_methods = _ALL_JSON_RPC_METHODS

        async def subscribe(params: dict[str, Any]) -> dict[str, Any]:
            return self._result({"client": "vc-42"})

        srv.handlers["ValueChange.subscribe"] = subscribe
        client = self._client(base_url=base_url, aiohttp_session=aiohttp_session)
        assert await client.subscribe_value_changes(max_wait_ms=30000, min_wait_ms=500) == "vc-42"
        payload = next(r for r in srv.requests if r["method"] == "ValueChange.subscribe")
        params = payload["params"]
        assert params == {"_session_id_": "sess-1234", "maxWait": 30000, "minWait": 500}
        assert type(params["maxWait"]) is int
        assert type(params["minWait"]) is int
        assert "ids" not in params
        await client.stop()

    @pytest.mark.asyncio
    async def test_subscribe_unsupported_backend(
        self, mock_json_rpc_server: tuple[MockJsonRpc, str], aiohttp_session: ClientSession
    ) -> None:
        """A backend without the ValueChange.* methods raises UnsupportedException."""
        srv, base_url = mock_json_rpc_server
        client = self._client(base_url=base_url, aiohttp_session=aiohttp_session)
        with pytest.raises(UnsupportedException):
            await client.subscribe_value_changes(max_wait_ms=30000, min_wait_ms=500)
        assert not [r for r in srv.requests if str(r["method"]).startswith("ValueChange.")]
        await client.stop()
