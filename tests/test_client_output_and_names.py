# SPDX-License-Identifier: MIT
# Copyright (c) 2021-2026
"""Tests for names and texts of the backend: patterns, file names, log lines and error texts."""

import logging
from typing import Any
from unittest.mock import MagicMock

from pydantic import ValidationError
import pytest

from aiohomematic.central import CentralConfig
from aiohomematic.client._rpc_errors import (
    LoginRefused,
    RpcContext,
    map_jsonrpc_error,
    map_xmlrpc_fault,
    sanitize_error_message,
)
from aiohomematic.client.backends.ccu import CcuBackend
from aiohomematic.const import HOSTNAME_PATTERN, IPV4_PATTERN, MAX_LOG_TEXT_LENGTH
from aiohomematic.exceptions import AuthFailure, ClientException
from aiohomematic.support import limit_log_text, log_boundary_error
from aiohomematic.support.address import is_channel_address, is_device_address


def _config(**kwargs: Any) -> CentralConfig:
    return CentralConfig.for_ccu(name="main", host="ccu", username="user", password="s3cret", central_id="c", **kwargs)


@pytest.mark.parametrize(
    "is_valid",
    [
        lambda end: is_device_address(address=f"VCU1234567{end}"),
        lambda end: is_channel_address(address=f"VCU1234567:1{end}"),
        lambda end: HOSTNAME_PATTERN.match(f"ccu.local{end}") is not None,
        lambda end: IPV4_PATTERN.match(f"192.168.1.2{end}") is not None,
    ],
)
def test_patterns_refuse_a_line_break_at_the_end(is_valid: Any) -> None:
    """An address or a host name with a line break at its end is not valid."""
    assert is_valid("") is True
    assert is_valid("\n") is False


@pytest.mark.parametrize(
    ("hostname", "version", "expected"),
    [
        ("ccu3-abc", "3.61.345", "ccu3-abc-3.61.345-"),
        ("../../etc/x", "1/..\\2", "_.._etc_x-1_.._2-"),
        ("a\nb:c", "", "a_b_c-unknown-"),
    ],
)
def test_backup_file_name_has_no_path(hostname: str, version: str, expected: str) -> None:
    """The name of a backup consists of letters, digits, dot, underscore and dash."""
    backend = CcuBackend.__new__(CcuBackend)
    backend._system_information = MagicMock(hostname=hostname, version=version)
    name = backend._generate_backup_filename()
    assert name.startswith(expected)
    assert name.endswith(".sbk")
    assert not set(name) & set("/\\:\n")


class TestConfig:
    """Tests for the output of the configuration."""

    def test_error_has_no_password(self) -> None:
        """The text of a validation error does not repeat the input."""
        with pytest.raises(ValidationError) as err:
            CentralConfig(password="s3cret")
        assert "s3cret" not in str(err.value)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("kwargs", "expected"),
        [
            ({"tls": False}, ["log.central.config.tls_disabled"]),
            ({"tls": True, "verify_tls": False}, ["log.central.config.tls_not_verified"]),
            ({"tls": True, "verify_tls": True}, []),
        ],
    )
    async def test_transport_warning(
        self,
        kwargs: dict[str, Any],
        expected: list[str],
        caplog: pytest.LogCaptureFixture,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A central warns once about a connection that is not encrypted or not verified."""
        config = _config(**kwargs)

        async def check_config(self: Any) -> None:
            """Skip the check."""

        monkeypatch.setattr(CentralConfig, "check_config", check_config)
        monkeypatch.setattr("aiohomematic.central.config.CentralUnit", MagicMock())
        monkeypatch.setattr("aiohomematic.central.config.i18n.tr", lambda *, key, **kwargs: key)
        with caplog.at_level(logging.WARNING):
            await config.create_central()
        assert [rec.getMessage() for rec in caplog.records if ".tls_" in rec.getMessage()] == expected


class TestTexts:
    """Tests for texts of the backend in errors and logs."""

    def test_boundary_error_is_one_limited_line(self, caplog: pytest.LogCaptureFixture) -> None:
        """A long text with line breaks gives one log line of limited length."""
        logger = logging.getLogger("test_boundary")
        with caplog.at_level(logging.DEBUG, logger="test_boundary"):
            log_boundary_error(
                logger=logger, boundary="b", action="a", err=ClientException("x\ny" * 100_000), message="m\nn"
            )
        message = caplog.records[0].getMessage()
        assert "\n" not in message
        assert len(message) < 3 * MAX_LOG_TEXT_LENGTH

    def test_limit_log_text(self) -> None:
        """A short text stays as it is, a line break becomes visible, a long text is cut."""
        assert limit_log_text(text="Gerät ü 1") == "Gerät ü 1"
        assert limit_log_text(text="a\r\nb\u2028") == "a\\r\\nb\\u2028"
        assert limit_log_text(text="x" * 501) == "x" * 500 + "... [501 characters]"

    def test_mapped_errors_are_limited(self) -> None:
        """The message of a mapped error has no line break and a limited length."""
        text = "x\n" * 100_000
        for exc in (
            map_jsonrpc_error(error={"code": 1, "message": text}, ctx=RpcContext(protocol="json-rpc", method="m")),
            map_xmlrpc_fault(code=1, fault_string=text, ctx=RpcContext(protocol="xml-rpc", method="m")),
        ):
            assert "\n" not in str(exc)
            assert len(str(exc)) < 2 * MAX_LOG_TEXT_LENGTH

    def test_refused_login_is_not_an_auth_failure(self) -> None:
        """Error 501 of a login has a type of its own and stays a ClientException."""
        error = {"code": 501, "message": "invalid credentials or too many sessions"}
        login = map_jsonrpc_error(error=error, ctx=RpcContext(protocol="json-rpc", method="Session.login"))
        other = map_jsonrpc_error(error=error, ctx=RpcContext(protocol="json-rpc", method="Room.getAll"))
        assert isinstance(login, LoginRefused)
        assert isinstance(other, ClientException)
        assert not isinstance(login, AuthFailure)
        assert not isinstance(other, LoginRefused)

    @pytest.mark.parametrize(
        "message", ["Timeout at 12:34:56", "code: 500, message: internal error", "VCU1234567:1 LEVEL"]
    )
    def test_sanitizer_keeps(self, message: str) -> None:
        """Ordinary texts stay readable."""
        assert sanitize_error_message(message=message) == message

    @pytest.mark.parametrize(
        ("message", "secret"),
        [
            ('{"_session_id_": "aB3dE5fG"}', "aB3dE5fG"),
            ("{'_session_id_': 'aB3dE5fG'}", "aB3dE5fG"),
            ("http://1.2.3.4/config/cp_security.cgi?sid=@aB3dE5fG@&action=x", "aB3dE5fG"),
            ("password=aB3dE5fG, x", "aB3dE5fG"),
            ('{"password": "a\\"B3dE5fG"}', "B3dE5fG"),
            ("Cannot connect to host ccu-keller:80 ssl:default", "ccu-keller"),
            ("url http://ccu-keller/api failed", "ccu-keller"),
            ("connect to fd00::1:2:3 failed", "fd00"),
            ("connect to [fe80::1c2d:3e4f]:2010 failed", "1c2d"),
            ("device 3014-F711-A000-1234-5678-9ABC refused", "1234"),
            ("device 3014F711A000123456789ABC refused", "3014F711"),
        ],
    )
    def test_sanitizer_removes(self, message: str, secret: str) -> None:
        """Session ids, passwords, hosts and device identifiers do not pass."""
        assert secret not in sanitize_error_message(message=message)
