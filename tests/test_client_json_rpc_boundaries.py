# SPDX-License-Identifier: MIT
# Copyright (c) 2021-2026
"""Tests for the limits and the data handling of the JSON-RPC client."""

import asyncio
import gzip
import json
import logging
import ssl
import subprocess
import time
from typing import Any

from aiohttp import ClientSession, web
import pytest

from aiohomematic import central as hmcu, compat
from aiohomematic.client import AioJsonRpcAioHttpClient, CircuitState, json_rpc
from aiohomematic.client._rpc_errors import exception_to_failure_reason
from aiohomematic.client.json_rpc import _JsonKey, _JsonRpcMethod, _sanitize_json_control_chars
from aiohomematic.const import FailureReason, Interface, RegaScript
from aiohomematic.exceptions import AuthFailure, ClientException, ValidationException
from aiohomematic.store import cleanup_params_for_session, freeze_params
from aiohomematic.support import cleanup_text_from_html_tags

from tests.helpers.mock_json_rpc import MockJsonRpc

_SESSION_ID = "sess-1234"
_CONTROL_CHARS = [chr(code) for code in (*range(0x20), *range(0x7F, 0xA0), 0x2028, 0x2029)]
_SCRIPT_PARAMS: list[tuple[RegaScript, dict[_JsonKey, str], _JsonKey]] = [
    (RegaScript.ACCEPT_DEVICE_IN_INBOX, {_JsonKey.DEVICE_ADDRESS: "VCU1234567"}, _JsonKey.DEVICE_ADDRESS),
    (RegaScript.ACKNOWLEDGE_MESSAGE, {_JsonKey.MESSAGE_ID: "4711"}, _JsonKey.MESSAGE_ID),
    (RegaScript.FETCH_ALL_DEVICE_DATA, {_JsonKey.INTERFACE: "HmIP-RF"}, _JsonKey.INTERFACE),
    (RegaScript.SET_PROGRAM_STATE, {_JsonKey.ID: "4711", _JsonKey.STATE: "1"}, _JsonKey.ID),
    (RegaScript.SET_PROGRAM_STATE, {_JsonKey.ID: "4711", _JsonKey.STATE: "1"}, _JsonKey.STATE),
    (RegaScript.SET_SYSTEM_VARIABLE, {_JsonKey.NAME: "N", _JsonKey.VALUE: "V"}, _JsonKey.NAME),
    (RegaScript.SET_SYSTEM_VARIABLE, {_JsonKey.NAME: "N", _JsonKey.VALUE: "V"}, _JsonKey.VALUE),
]


class _Recorder:
    """Keep what would be recorded."""

    active = True

    def __init__(self) -> None:
        self.entries: list[dict[str, Any]] = []

    def add_json_rpc_session(self, **kwargs: Any) -> None:
        """Keep the entry."""
        self.entries.append(kwargs)


def _client(session: ClientSession, *, url: str = "http://example", **kwargs: Any) -> AioJsonRpcAioHttpClient:
    return AioJsonRpcAioHttpClient(
        username="user",
        password="pass",
        device_url=url,
        connection_state=hmcu.CentralConnectionState(),
        client_session=session,
        **kwargs,
    )


@pytest.fixture(scope="module")
def server_certificate(tmp_path_factory: pytest.TempPathFactory) -> ssl.SSLContext:
    """Return the TLS context of a server with a self-signed certificate."""
    path = tmp_path_factory.mktemp("tls")
    key, cert = path / "key.pem", path / "cert.pem"
    subprocess.run(  # noqa: S603
        [  # noqa: S607
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-days",
            "2",
            "-subj",
            "/CN=localhost",
            "-keyout",
            str(key),
            "-out",
            str(cert),
        ],
        check=True,
        capture_output=True,
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    return context


@pytest.fixture
def scripts(monkeypatch: pytest.MonkeyPatch, aiohttp_session: ClientSession) -> tuple[Any, list[str], list[str]]:
    """Return a logged in client, the scripts it sends and the logins it does."""
    client = _client(aiohttp_session)
    sent: list[str] = []
    logins: list[str] = []

    async def login() -> bool:
        logins.append("login")
        client._session_id = _SESSION_ID
        return True

    async def do_post(*, method: str, extra_params: Any = None, **kwargs: Any) -> dict[str, Any]:
        sent.append(extra_params[_JsonKey.SCRIPT])
        return {_JsonKey.ERROR: None, _JsonKey.RESULT: '{"success":true,"error":""}'}

    client._supported_methods = ()
    monkeypatch.setattr(client, "_login_or_renew", login)
    monkeypatch.setattr(client, "_do_post", do_post)
    return client, sent, logins


class TestScriptParameters:
    """Tests for the values that are filled into a ReGa script."""

    @pytest.mark.asyncio
    async def test_bare_placeholder_takes_a_number_only(self, scripts: tuple[Any, list[str], list[str]]) -> None:
        """A placeholder outside a string literal accepts an integer and nothing else."""
        client, sent, _ = scripts
        with pytest.raises(ValidationException):
            await client._post_script(
                script_name=RegaScript.SET_PROGRAM_STATE, extra_params={_JsonKey.ID: "1", _JsonKey.STATE: "1; x = 2"}
            )
        assert sent == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("script_name", "params", "key"), _SCRIPT_PARAMS)
    async def test_control_characters_are_refused(
        self,
        scripts: tuple[Any, list[str], list[str]],
        script_name: RegaScript,
        params: dict[_JsonKey, str],
        key: _JsonKey,
    ) -> None:
        """No parameter of any script may contain a control character, and nothing is sent for one."""
        client, sent, logins = scripts
        for char in _CONTROL_CHARS:
            with pytest.raises(ValidationException) as err:
                await client._post_script(
                    script_name=script_name, extra_params=params | {key: f"{params[key]}{char}MARKER"}
                )
            assert "MARKER" not in str(err.value)
        assert sent == []
        assert logins == []

    @pytest.mark.asyncio
    async def test_every_script_parameter_is_covered(self) -> None:
        """The table above names every placeholder of every script."""
        rega_dir = json_rpc.Path(json_rpc.__file__).resolve().parent / json_rpc.REGA_SCRIPT_PATH
        found = {
            (path.name, name)
            for path in rega_dir.glob("*.fn")
            for name in json_rpc.re.findall(r"##([a-z_]+)##", path.read_text(encoding="utf-8"))
        }
        assert found == {(str(script), str(key)) for script, _, key in _SCRIPT_PARAMS}

    @pytest.mark.asyncio
    async def test_header_holds_no_raw_value(self, scripts: tuple[Any, list[str], list[str]]) -> None:
        """A comment line of the script gets the encoded form of a value, the literal the escaped one."""
        client, sent, _ = scripts
        value = 'a"b\\c;D'
        assert await client.set_system_variable(legacy_name="My Var:1", value=value) is True
        lines = sent[0].splitlines()
        assert [line for line in lines if line.startswith("!# param:")] == [
            '!# param: "My Var:1"',
            '!# param: "a%22b%5Cc%3BD"',
        ]
        assert 'string sv_value = "a\\"b\\\\c;D";' in lines

    @pytest.mark.asyncio
    async def test_line_break_in_system_variable_is_refused(self, scripts: tuple[Any, list[str], list[str]]) -> None:
        """A text with a line break is refused with an exception before any request."""
        client, sent, logins = scripts
        with pytest.raises(ValidationException):
            await client.set_system_variable(legacy_name="N", value="a\nMARKER;\n!")
        assert sent == []
        assert logins == []

    @pytest.mark.asyncio
    async def test_parameter_is_filled_in_once(self, scripts: tuple[Any, list[str], list[str]]) -> None:
        """A value that looks like another placeholder stays as it is."""
        client, sent, _ = scripts
        await client.set_system_variable(legacy_name="##value##", value="V")
        assert 'string sv_name = "##value##";' in sent[0]

    @pytest.mark.asyncio
    async def test_recorded_key_of_the_bundled_recordings_is_unchanged(
        self, scripts: tuple[Any, list[str], list[str]]
    ) -> None:
        """The key of a recorded script call with an interface stays the one of existing recordings."""
        client, sent, _ = scripts
        for interface in Interface:
            await client.get_all_device_data(interface=interface)
            assert cleanup_params_for_session(params={"script": sent[-1]}) == {
                "script": f'!# name: fetch_all_device_data.fn\n!# param: "{interface}"'
            }


class TestTextProcessing:
    """Tests for the run time of the text processing."""

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("a <b>x</b> &amp; y", "a x  y"),
            ("a <<b>x", "a x"),
            ("a < b", "a < b"),
            ("a < b\nc > d", "a < b\nc > d"),
            ("a < &nbsp;b", "a < b"),
            ("<<b>script>", "script>"),
        ],
    )
    def test_html_tags(self, text: str, expected: str) -> None:
        """The removal of tags keeps its result."""
        assert cleanup_text_from_html_tags(text=text) == expected

    @pytest.mark.parametrize("text", ["<" * 200_000, "&a" * 100_000, "<a" * 100_000])
    def test_html_tags_run_time(self, text: str) -> None:
        """The removal of tags takes linear time."""
        started = time.perf_counter()
        assert cleanup_text_from_html_tags(text=text) == text
        assert time.perf_counter() - started < 1

    def test_json_repair_leaves_a_broken_escape(self) -> None:
        """A line break after a backslash is ambiguous and stays an error."""
        with pytest.raises(compat.JSONDecodeError):
            compat.loads(data=_sanitize_json_control_chars(data='{"a": "x\\\ny"}'))

    @pytest.mark.parametrize("tail", ["", "\\"])
    def test_json_repair_run_time(self, tail: str) -> None:
        """The repair of control characters takes linear time for a string without an end."""
        data = '"' + '\\"' * 500_000 + tail
        started = time.perf_counter()
        assert _sanitize_json_control_chars(data=data) == data
        assert time.perf_counter() - started < 1


class TestAnswers:
    """Tests for the answers of the backend."""

    @pytest.mark.asyncio
    async def test_answer_above_the_limit(
        self,
        mock_json_rpc_server: tuple[MockJsonRpc, str],
        aiohttp_session: ClientSession,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A too large answer is an error, sent plain or compressed."""
        (srv, base_url) = mock_json_rpc_server
        monkeypatch.setattr(json_rpc, "MAX_JSON_RESPONSE_SIZE", 100_000)
        body = json.dumps({"error": None, "result": "x" * 200_000}).encode()
        answers = [
            lambda: web.Response(body=body, content_type="application/json"),
            lambda: web.Response(
                body=gzip.compress(body), content_type="application/json", headers={"Content-Encoding": "gzip"}
            ),
        ]
        client = _client(aiohttp_session, url=base_url)
        for answer in answers:

            async def handler(params: dict[str, Any], answer: Any = answer) -> Any:
                return answer()

            srv.handlers["CCU.getAuthEnabled"] = handler
            with pytest.raises(ClientException) as err:
                await client._do_post(session_id="s", method=_JsonRpcMethod.CCU_GET_AUTH_ENABLED)
            assert "100000" in str(err.value) or "response_too_large" in str(err.value)

    @pytest.mark.asyncio
    async def test_backup_above_the_limit(
        self, aiohttp_session: ClientSession, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A backup above the limit is not returned, one below it comes back as bytes."""

        async def backup(request: web.Request) -> web.StreamResponse:
            response = web.StreamResponse()
            await response.prepare(request)
            for _ in range(4):
                await response.write(b"x" * 25_000)
            return response

        async with _server(get=backup) as url:
            client = _client(aiohttp_session, url=url)
            _logged_in(client)
            assert await client.download_backup() == b"x" * 100_000
            monkeypatch.setattr(json_rpc, "MAX_BACKUP_SIZE", 50_000)
            assert await client.download_backup() is None

    @pytest.mark.asyncio
    async def test_malformed_answers_keep_the_session(
        self, mock_json_rpc_server: tuple[MockJsonRpc, str], aiohttp_session: ClientSession
    ) -> None:
        """Two answers that cannot be parsed lead to one login only."""
        (srv, base_url) = mock_json_rpc_server
        srv.listed_methods = tuple(_JsonRpcMethod)

        async def broken(params: dict[str, Any]) -> web.Response:
            return web.Response(body=b'{"error": null, "result": [', content_type="application/json")

        srv.handlers["Room.getAll"] = broken
        client = _client(aiohttp_session, url=base_url)
        for _ in range(3):
            with pytest.raises(ClientException):
                await client.get_all_channel_ise_ids_room()
        assert [r["method"] for r in srv.requests].count("Session.login") == 1

    @pytest.mark.asyncio
    async def test_redirects_are_not_followed(self, aiohttp_session: ClientSession) -> None:
        """No request follows a redirect, so nothing reaches another server."""
        reached: list[str] = []

        async def other(request: web.Request) -> web.Response:
            reached.append(await request.text())
            return web.json_response({"error": None, "result": "other"})

        async with _server(get=other, post=other) as other_url:

            async def redirect(request: web.Request) -> web.Response:
                raise web.HTTPTemporaryRedirect(location=f"{other_url}/x")

            async with _server(get=redirect, post=redirect) as url:
                client = _client(aiohttp_session, url=url)
                with pytest.raises(ClientException) as err:
                    await client._do_login()
                assert "TLS" in str(err.value) or "redirect" in str(err.value)
                _logged_in(client)
                assert await client.download_backup() is None
                assert await client.download_firmware(firmware_url="http://example.com/x") is False
                client._supported_methods = tuple(_JsonRpcMethod)
                with pytest.raises(ClientException):
                    await client.subscribe_value_changes(max_wait_ms=1000, min_wait_ms=0)
        assert reached == []


class TestHttpsRedirect:
    """Tests for a backend that redirects HTTP to HTTPS on the same host."""

    @staticmethod
    def _answer(*, log: list[str]) -> Any:
        results = {"Session.login": _SESSION_ID, "ValueChange.subscribe": {"client": "x"}}

        async def answer(request: web.Request) -> web.Response:
            if request.method == "GET":
                log.append("GET")
                return web.Response(body=b"backup")
            method = (await request.json())["method"]
            log.append(method)
            return web.json_response({"error": None, "result": results.get(method, "x")})

        return answer

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("status", "location"),
        [
            (308, "https://localhost:{port}{path}"),
            (308, "http://127.0.0.1:{port}{path}"),
            (308, "https://127.0.0.1:{port}/other"),
            (308, "https://127.0.0.1:{port}{path}?a=b"),
            (308, "https://user@127.0.0.1:{port}{path}"),
            (308, "https://127.0.0.1:port{path}"),
            (308, "{path}"),
            (308, ""),
            (301, "https://127.0.0.1:{port}{path}"),
            (302, "https://127.0.0.1:{port}{path}"),
            (303, "https://127.0.0.1:{port}{path}"),
        ],
    )
    async def test_other_redirects_are_refused(
        self, aiohttp_session: ClientSession, server_certificate: ssl.SSLContext, status: int, location: str
    ) -> None:
        """Another host, scheme, path or status is refused and the target sees no request."""
        log: list[str] = []
        answer = self._answer(log=log)
        async with _server(post=answer, tls=server_certificate) as target:

            async def redirect(request: web.Request) -> web.Response:
                port = target.rpartition(":")[2]
                return web.Response(status=status, headers={"Location": location.format(port=port, path=request.path)})

            async with _server(post=redirect) as url:
                client = _client(aiohttp_session, url=url)
                with pytest.raises(ClientException, match="redirect"):
                    await client._do_login()
                _logged_in(client)
                client._supported_methods = tuple(_JsonRpcMethod)
                with pytest.raises(ClientException, match="redirect"):
                    await client.subscribe_value_changes(max_wait_ms=1000, min_wait_ms=0)
        assert log == []

    @pytest.mark.asyncio
    async def test_same_host_is_followed_once(
        self,
        aiohttp_session: ClientSession,
        server_certificate: ssl.SSLContext,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """The client changes to HTTPS, stays there and warns once."""
        log: list[str] = []
        plain: list[str] = []
        answer = self._answer(log=log)
        async with _server(get=answer, post=answer, tls=server_certificate) as target:

            async def redirect(request: web.Request) -> web.Response:
                plain.append(request.path)
                return web.Response(status=308, headers={"Location": f"{target}{request.path}"})

            async with _server(get=redirect, post=redirect) as url:
                client = _client(aiohttp_session, url=url)
                client._supported_methods = tuple(_JsonRpcMethod)
                with caplog.at_level(logging.WARNING, logger="aiohomematic"):
                    await client._login_or_renew()
                    assert await client._do_post(session_id="s", method=_JsonRpcMethod.CCU_GET_AUTH_ENABLED)
                    assert await client.subscribe_value_changes(max_wait_ms=1000, min_wait_ms=0) == "x"
                    assert await client.download_backup() == b"backup"
        assert len(plain) == 1
        assert log == ["Session.login", "CCU.getAuthEnabled", "ValueChange.subscribe", "GET"]
        own = [rec.getMessage() for rec in caplog.records if rec.name.startswith("aiohomematic")]
        assert len(own) == 1
        assert "https_redirect" in own[0] or "TLS" in own[0]

    @pytest.mark.asyncio
    async def test_second_redirect_is_refused(
        self, aiohttp_session: ClientSession, server_certificate: ssl.SSLContext
    ) -> None:
        """A redirect of the HTTPS address is not followed."""
        seen: list[str] = []

        async def redirect(request: web.Request) -> web.Response:
            seen.append(request.scheme)
            return web.Response(status=308, headers={"Location": f"{targets[0]}{request.path}"})

        targets: list[str] = []
        async with _server(post=redirect, tls=server_certificate) as target, _server(post=redirect) as url:
            targets.append(target)
            client = _client(aiohttp_session, url=url)
            with pytest.raises(ClientException, match="redirect"):
                await client._do_login()
        assert seen == ["http", "https"]

    @pytest.mark.asyncio
    async def test_simultaneous_requests_are_redirected(
        self, aiohttp_session: ClientSession, server_certificate: ssl.SSLContext
    ) -> None:
        """Requests that meet the redirect at the same time all reach the HTTPS address."""
        log: list[str] = []
        both = asyncio.Barrier(2)
        async with _server(post=self._answer(log=log), tls=server_certificate) as target:

            async def redirect(request: web.Request) -> web.Response:
                await both.wait()
                return web.Response(status=308, headers={"Location": f"{target}{request.path}"})

            async with _server(post=redirect) as url:
                client = _client(aiohttp_session, url=url)
                calls = [client._do_post(session_id="s", method=_JsonRpcMethod.CCU_GET_AUTH_ENABLED) for _ in range(2)]
                await asyncio.gather(*calls)
        assert log == ["CCU.getAuthEnabled"] * 2

    @pytest.mark.asyncio
    async def test_value_change_is_redirected(
        self, aiohttp_session: ClientSession, server_certificate: ssl.SSLContext
    ) -> None:
        """A ValueChange request that meets the redirect first is sent to the HTTPS address."""
        log: list[str] = []
        async with _server(post=self._answer(log=log), tls=server_certificate) as target:

            async def redirect(request: web.Request) -> web.Response:
                return web.Response(status=307, headers={"Location": f"{target}{request.path}"})

            async with _server(post=redirect) as url:
                client = _client(aiohttp_session, url=url)
                _logged_in(client)
                client._supported_methods = tuple(_JsonRpcMethod)
                assert await client.subscribe_value_changes(max_wait_ms=1000, min_wait_ms=0) == "x"
        assert log == ["ValueChange.subscribe"]

    @pytest.mark.asyncio
    async def test_verified_connection_stays_verified(
        self, aiohttp_session: ClientSession, server_certificate: ssl.SSLContext
    ) -> None:
        """A client with TLS and certificate check refuses a self-signed certificate."""
        log: list[str] = []
        async with _server(post=self._answer(log=log), tls=server_certificate) as target:
            client = _client(aiohttp_session, url=target, tls=True, verify_tls=True)
            with pytest.raises(ClientException):
                await client._do_login()
        assert log == []


class TestLogin:
    """Tests for refused logins."""

    @pytest.mark.asyncio
    async def test_is_service_available_opens_one_session(
        self, mock_json_rpc_server: tuple[MockJsonRpc, str], aiohttp_session: ClientSession
    ) -> None:
        """Repeated checks use one session."""
        (srv, base_url) = mock_json_rpc_server
        client = _client(aiohttp_session, url=base_url)
        for _ in range(3):
            assert await client.is_service_available() is True
        assert [r["method"] for r in srv.requests].count("Session.login") == 1

    @pytest.mark.asyncio
    async def test_refused_login_starts_the_back_off(
        self,
        mock_json_rpc_server: tuple[MockJsonRpc, str],
        aiohttp_session: ClientSession,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """
        After a login the CCU refuses with error 501, the next one waits.

        The error also means "too many sessions", so it is not reported as an AuthFailure.
        """
        (srv, base_url) = mock_json_rpc_server

        async def refuse(params: dict[str, Any]) -> dict[str, Any]:
            return {
                "error": {"name": "JSONRPCError", "code": 501, "message": "invalid credentials or too many sessions"},
                "result": None,
            }

        srv.handlers["Session.login"] = refuse
        waited: list[float] = []

        async def sleep(delay: float) -> None:
            waited.append(delay)

        client = _client(aiohttp_session, url=base_url)
        monkeypatch.setattr(json_rpc.asyncio, "sleep", sleep)
        for expected_waits in (0, 1):
            with pytest.raises(ClientException) as err:
                await client._do_login()
            assert not isinstance(err.value, AuthFailure)
            assert exception_to_failure_reason(exc=err.value) == FailureReason.UNKNOWN
            assert len(waited) == expected_waits
        assert client._failed_login_attempts == 2

    @pytest.mark.asyncio
    async def test_session_dropped_for_recovery_is_logged_out(
        self, mock_json_rpc_server: tuple[MockJsonRpc, str], aiohttp_session: ClientSession
    ) -> None:
        """clear_session() leads to a new login that closes the old session first."""
        (srv, base_url) = mock_json_rpc_server
        client = _client(aiohttp_session, url=base_url)
        await client._login_or_renew()
        client.clear_session()
        assert client.is_activated is False
        await client._login_or_renew()
        assert [r["method"] for r in srv.requests] == ["Session.login", "Session.logout", "Session.login"]
        assert client.is_activated is True

    @pytest.mark.asyncio
    async def test_session_dropped_for_recovery_is_unknown(
        self,
        mock_json_rpc_server: tuple[MockJsonRpc, str],
        aiohttp_session: ClientSession,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A backend that does not know the old session any more still gets a login."""
        (srv, base_url) = mock_json_rpc_server

        async def refuse(params: dict[str, Any]) -> dict[str, Any]:
            return {"error": {"code": 400, "message": "access denied"}, "result": None}

        srv.handlers["Session.logout"] = refuse
        client = _client(aiohttp_session, url=base_url)
        await client._login_or_renew()
        client.clear_session()
        with caplog.at_level(logging.WARNING, logger="aiohomematic"):
            assert await client._login_or_renew() is True
        assert client.circuit_breaker.state == CircuitState.CLOSED
        assert [rec for rec in caplog.records if rec.name.startswith("aiohomematic")] == []

    @pytest.mark.asyncio
    async def test_unreachable_backend_does_not_start_the_back_off(self, aiohttp_session: ClientSession) -> None:
        """A failed connection says nothing about the credentials."""
        async with _server() as url:
            pass
        client = _client(aiohttp_session, url=url)
        with pytest.raises(ClientException):
            await client._do_login()
        assert client._failed_login_attempts == 0


class TestSecretsInOutput:
    """Tests for what reaches logs, incidents and recordings."""

    @pytest.mark.asyncio
    async def test_incident_does_not_name_the_host(self, aiohttp_session: ClientSession) -> None:
        """The incident of a failed JSON-RPC call has no address in any field."""
        incidents: list[dict[str, Any]] = []

        class _Incidents:
            async def record_incident(self, **kwargs: Any) -> None:
                incidents.append(kwargs)

        client = _client(aiohttp_session, url="http://ccu-host", incident_recorder=_Incidents())
        client._record_rpc_error_incident(
            method="m", error_type="t", error_message="Cannot connect to host ccu-host:80"
        )
        await client._looper.block_till_done()
        assert len(incidents) == 1
        assert "ccu-host" not in str(incidents)

    @pytest.mark.asyncio
    async def test_recording_holds_no_session_id(
        self, mock_json_rpc_server: tuple[MockJsonRpc, str], aiohttp_session: ClientSession
    ) -> None:
        """A recording has a constant for the session id, and the constant links login and calls."""
        (_srv, base_url) = mock_json_rpc_server
        recorder = _Recorder()
        client = _client(aiohttp_session, url=base_url, session_recorder=recorder)
        await client.get_system_information()
        assert client._session_id == _SESSION_ID
        await client.logout()
        assert {entry["method"] for entry in recorder.entries} >= {"Session.login", "Interface.listInterfaces"}
        assert _SESSION_ID not in str(recorder.entries)

        login = next(entry for entry in recorder.entries if entry["method"] == "Session.login")
        call = next(entry for entry in recorder.entries if entry["method"] == "Interface.listInterfaces")
        # A player answers the login with the recorded id; the client then asks with that id.
        assert freeze_params(params={"_session_id_": login["response"]["result"]}) == freeze_params(
            params=call["params"]
        )

    @pytest.mark.asyncio
    async def test_session_id_is_not_logged(
        self,
        mock_json_rpc_server: tuple[MockJsonRpc, str],
        aiohttp_session: ClientSession,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Login, renew, a backup that fails and logout leave no session id in the log."""
        (_srv, base_url) = mock_json_rpc_server
        caplog.set_level(logging.DEBUG)
        client = _client(aiohttp_session, url=base_url)
        await client._login_or_renew()
        client._mark_session_unverified()
        await client._login_or_renew()
        await client.download_backup()

        async def loop(request: web.Request) -> web.Response:
            raise web.HTTPFound(location=str(request.rel_url))

        async with _server(get=loop) as url:
            other = _client(aiohttp_session, url=url)
            _logged_in(other)
            await other.download_backup()
        gone = _client(aiohttp_session, url=url)
        _logged_in(gone)
        await gone.download_backup()
        await client.logout()
        own = [rec.getMessage() for rec in caplog.records if rec.name.startswith("aiohomematic")]
        assert len(own) > 5
        assert not [message for message in own if _SESSION_ID in message]

    @pytest.mark.asyncio
    async def test_text_values_are_not_logged(
        self,
        mock_json_rpc_server: tuple[MockJsonRpc, str],
        aiohttp_session: ClientSession,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A written text does not appear in the log, a number does."""
        (srv, base_url) = mock_json_rpc_server
        srv.listed_methods = tuple(_JsonRpcMethod)

        async def answer(params: dict[str, Any]) -> dict[str, Any]:
            return {"error": None, "result": None}

        for method in ("Interface.setValue", "Interface.putParamset", "Device.setName"):
            srv.handlers[method] = answer
        caplog.set_level(logging.DEBUG, logger="aiohomematic")
        client = _client(aiohttp_session, url=base_url)
        await client.set_value(
            interface=Interface.CUXD, address="CUX1:1", parameter="TEXT", value_type="string", value="s3cret"
        )
        await client.set_value(
            interface=Interface.CUXD, address="CUX1:1", parameter="LEVEL", value_type="double", value=0.125
        )
        await client.put_paramset(
            interface=Interface.CUXD,
            address="CUX1:1",
            paramset_key="MASTER",
            values=[{"name": "CODE", "type": "string", "value": "s3cret"}],
        )
        assert "s3cret" not in caplog.text
        assert "0.125" in caplog.text
        assert "CODE" in caplog.text


def _logged_in(client: AioJsonRpcAioHttpClient) -> None:
    client._session_id = _SESSION_ID
    client._last_session_id_refresh = json_rpc.datetime.now()


class _server:
    """Run a small HTTP server with one handler per HTTP method."""

    def __init__(self, *, get: Any = None, post: Any = None, tls: ssl.SSLContext | None = None) -> None:
        self._tls = tls
        self._app = web.Application()
        if get:
            self._app.router.add_get("/{path:.*}", get)
        if post:
            self._app.router.add_post("/{path:.*}", post)
        self._runner = web.AppRunner(self._app)

    async def __aenter__(self) -> str:
        await self._runner.setup()
        site = web.TCPSite(self._runner, host="127.0.0.1", port=0, ssl_context=self._tls)
        await site.start()
        return f"{'https' if self._tls else 'http'}://127.0.0.1:{self._runner.addresses[0][1]}"

    async def __aexit__(self, *args: object) -> None:
        await self._runner.cleanup()
        await asyncio.sleep(0)
