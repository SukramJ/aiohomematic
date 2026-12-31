# SPDX-License-Identifier: MIT
# Copyright (c) 2021-2026
"""
Error mapping helpers for RPC transports.

This module centralizes small, transport-agnostic utilities to turn the backend
errors into domain-specific exceptions with useful context. It is used by both
JSON-RPC and XML-RPC clients.

Key types and functions
- RpcContext: Lightweight context container that formats protocol/method/host
  for readable error messages and logs.
- map_jsonrpc_error: Maps a JSON-RPC error object to an appropriate exception
  (AuthFailure, InternalBackendException, ClientException).
- map_transport_error: Maps generic transport-level exceptions like OSError to
  domain exceptions (NoConnectionException/ClientException).
- map_xmlrpc_fault: Maps XML-RPC faults to domain exceptions with context.
- sanitize_error_message: Sanitizes error messages to remove sensitive data.
"""

from asyncio import TimeoutError as AsyncTimeoutError
from collections.abc import Mapping
from dataclasses import dataclass
from ipaddress import IPv6Address
import re
from typing import Any, Final

from aiohomematic.const import MAX_LOG_TEXT_LENGTH, FailureReason
from aiohomematic.exceptions import (
    AuthFailure,
    CircuitBreakerOpenException,
    ClientException,
    InternalBackendException,
    NoConnectionException,
)
from aiohomematic.support import limit_log_text

# Method and error code with which the CCU refuses a login ("invalid credentials or too many sessions").
_LOGIN_METHOD: Final = "Session.login"
_LOGIN_REFUSED_CODE: Final = 501

# Longest text that is searched for sensitive information; the result is shorter.
_MAX_SANITIZE_LENGTH: Final = 4 * MAX_LOG_TEXT_LENGTH

# A value in quotes, with escaped quotes inside, or everything up to the next separator.
_QUOTED_OR_BARE: Final = r"""(?:"(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'|[^\s,;&}\])]+)"""

# Candidates for an IPv6 address; ipaddress decides.
_IPV6_CANDIDATE_PATTERN: Final = re.compile(r"(?<![\w:.])(?:[0-9a-f]{0,4}:){2,7}[0-9a-f]{0,4}(?![\w:])", re.IGNORECASE)

# Patterns that may contain sensitive information
_SENSITIVE_PATTERNS: Final[tuple[tuple[str, str], ...]] = (
    # IP addresses (IPv4)
    (r"\b\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}\b", "<ip-redacted>"),
    # Host of a URL and of a connection error, also without a domain
    (r"(?<=://)[^/\s:'\"<]+", "<host-redacted>"),
    (r"(?<=\bto host )[^\s:'\"<]+", "<host-redacted>"),
    # SGTIN of a device, with or without dashes
    (r"\b(?:[0-9A-F]{4}-?){5}[0-9A-F]{4}\b", "<sgtin-redacted>"),
    # Hostnames with domains
    (r"\b[a-zA-Z0-9][-a-zA-Z0-9]*(\.[a-zA-Z0-9][-a-zA-Z0-9]*)+\b", "<host-redacted>"),
    # Session IDs (common patterns)
    (rf"['\"]?_?session[_-]?id_?['\"]?\s*[:=]\s*{_QUOTED_OR_BARE}", "session_id=<redacted>"),
    (r"\bsid['\"]?\s*[:=]\s*['\"]?@?[^@&\s'\",)]+@?['\"]?", "sid=<redacted>"),
    # Passwords in URLs or params
    (rf"['\"]?password['\"]?\s*[:=]\s*{_QUOTED_OR_BARE}", "password=<redacted>"),
    (rf"['\"]?passwd['\"]?\s*[:=]\s*{_QUOTED_OR_BARE}", "passwd=<redacted>"),
    # HTTP Basic Authorization headers (Base64-encoded credentials)
    (r"Authorization\s*:\s*Basic\s+[\w+/=]+", "Authorization: Basic <redacted>"),
)


class LoginRefused(ClientException):
    """
    The CCU refused a login.

    The CCU gives the same answer for wrong credentials and for too many sessions. The second is
    temporary, so this is no AuthFailure, which consumers treat as a reason to ask for credentials.
    """


def _redact_ipv6(match: re.Match[str]) -> str:  # kwonly: disable
    """Replace an IPv6 address, keep a text that only looks like one."""
    try:
        IPv6Address(match.group(0))
    except ValueError:
        return match.group(0)
    return "<ip-redacted>"


def sanitize_error_message(*, message: str) -> str:
    """
    Sanitize error message by removing potentially sensitive information.

    Removes or masks:
    - IP addresses
    - Hostnames
    - Session IDs
    - Passwords
    - SGTINs

    The result is one line of limited length.

    Args:
        message: The error message to sanitize.

    Returns:
        Sanitized error message.

    """
    result = _IPV6_CANDIDATE_PATTERN.sub(_redact_ipv6, message[:_MAX_SANITIZE_LENGTH])
    for pattern, replacement in _SENSITIVE_PATTERNS:
        result = re.sub(pattern, replacement, result, flags=re.IGNORECASE)
    return limit_log_text(text=result)


@dataclass(slots=True)
class RpcContext:
    """
    Context container for RPC operations.

    Provides formatted output for error messages with optional sanitization
    to protect sensitive information in logs.
    """

    protocol: str
    method: str
    host: str | None = None
    interface: str | None = None
    params: Mapping[str, Any] | None = None

    def fmt(self, *, sanitize: bool = False) -> str:
        """
        Format context for error messages.

        Args:
            sanitize: If True, omit host information for security.

        Returns:
            Formatted context string.

        """
        parts: list[str] = [f"protocol={self.protocol}", f"method={self.method}"]
        if self.interface:
            parts.append(f"interface={self.interface}")
        if self.host and not sanitize:
            parts.append(f"host={self.host}")
        return ", ".join(parts)

    def fmt_sanitized(self) -> str:
        """Format context with sensitive information redacted."""
        return self.fmt(sanitize=True)


def map_jsonrpc_error(*, error: Mapping[str, Any], ctx: RpcContext) -> Exception:
    """Map JSON-RPC error to exception."""
    # JSON-RPC 2.0 like error: {code, message, data?}
    code = int(error.get("code", 0))
    message = str(error.get("message", ""))
    # Enrich message with context
    base_msg = f"{limit_log_text(text=message)} ({ctx.fmt()})"

    # Map common codes
    if message.startswith("access denied") or code in (401, -32001):
        return AuthFailure(base_msg)
    if ctx.method == _LOGIN_METHOD and code == _LOGIN_REFUSED_CODE:
        return LoginRefused(base_msg)
    if "internal error" in message.lower() or code in (-32603, 500):
        return InternalBackendException(base_msg)
    # Generic client exception for others
    return ClientException(base_msg)


def map_transport_error(*, exc: BaseException, ctx: RpcContext) -> Exception:
    """Map transport error to exception."""
    msg = f"{exc} ({ctx.fmt()})"
    if isinstance(exc, OSError):
        return NoConnectionException(msg)
    return ClientException(msg)


def map_xmlrpc_fault(*, code: int, fault_string: str, ctx: RpcContext) -> Exception:
    """Map XML-RPC fault to exception."""
    # Enrich message with context
    fault_msg = f"XMLRPC Fault {code}: {limit_log_text(text=fault_string)} ({ctx.fmt()})"
    # Simple mappings
    if "unauthorized" in fault_string.lower():
        return AuthFailure(fault_msg)
    if "internal" in fault_string.lower():
        return InternalBackendException(fault_msg)
    return ClientException(fault_msg)


def exception_to_failure_reason(*, exc: BaseException) -> FailureReason:
    """
    Map an exception to a FailureReason enum value.

    This function translates exceptions into categorized failure reasons
    that can be used by state machines and propagated to integrations.

    Args:
        exc: The exception to categorize.

    Returns:
        The appropriate FailureReason for the exception type.

    Example:
        ```python
        try:
            await client.login()
        except BaseException as exc:
            reason = exception_to_failure_reason(exc=exc)
            state_machine.transition_to(
                target=ClientState.FAILED,
                reason=str(exc),
                failure_reason=reason,
            )
        ```

    """
    if isinstance(exc, AuthFailure):
        return FailureReason.AUTH
    if isinstance(exc, NoConnectionException):
        return FailureReason.NETWORK
    if isinstance(exc, InternalBackendException):
        return FailureReason.INTERNAL
    if isinstance(exc, CircuitBreakerOpenException):
        return FailureReason.CIRCUIT_BREAKER
    if isinstance(exc, TimeoutError | AsyncTimeoutError):
        return FailureReason.TIMEOUT
    return FailureReason.UNKNOWN
