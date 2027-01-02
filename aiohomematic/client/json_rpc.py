# SPDX-License-Identifier: MIT
# Copyright (c) 2021-2026
"""
Asynchronous JSON-RPC client for Homematic CCU-compatible backends.

Overview
--------
JsonRpcAioHttpClient wraps CCU JSON-RPC endpoints to provide:
- Login and session handling with automatic renewal
- Execution of ReGa scripts and JSON-RPC methods
- Access to system variables, programs, and device/channel metadata
- Reading/writing paramsets and values where supported
- Robust error handling, optional TLS, and rate-limiting via semaphores

Usage
-----
This client is usually managed by CentralUnit through ClientJsonCCU, but can be
used directly for advanced tasks. Typical flow:

    client = JsonRpcAioHttpClient(username, password, device_url, connection_state, aiohttp_session, tls=True)
    await client.get_system_information()
    data = await client.get_all_device_data(interface)

Notes
-----
- Some JSON-RPC methods are backend/firmware dependent. The client detects and
  store supported methods at runtime.
- Binary/text encodings are handled carefully (UTF-8 / ISO-8859-1) for script IO.

"""

import asyncio
from asyncio import Semaphore
from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime
from enum import StrEnum, unique
from functools import partial
import logging
from pathlib import Path
import re
from ssl import SSLContext
from typing import Any, Final, NamedTuple
from urllib.parse import quote, unquote, urlsplit

from aiohttp import (
    ClientConnectorCertificateError,
    ClientConnectorError,
    ClientError,
    ClientOSError,
    ClientResponse,
    ClientResponseError,
    ClientSession,
    ClientTimeout,
    ContentTypeError,
    ServerDisconnectedError,
    TCPConnector,
)

from aiohomematic import central as hmcu, compat, i18n
from aiohomematic.async_support import Looper
from aiohomematic.central.events import EventBus
from aiohomematic.client import CircuitBreaker, CircuitBreakerConfig
from aiohomematic.client._rpc_errors import LoginRefused, RpcContext, map_jsonrpc_error, sanitize_error_message
from aiohomematic.client.circuit_breaker import is_critical_call
from aiohomematic.compat import JSONDecodeError
from aiohomematic.const import (
    ALWAYS_ENABLE_SYSVARS_BY_ID,
    DEFAULT_INCLUDE_INTERNAL_PROGRAMS,
    DEFAULT_INCLUDE_INTERNAL_SYSVARS,
    DEFAULT_JSON_RPC_TLS_PORT,
    IGNORE_SYSVARS_BY_ID,
    ISO_8859_1,
    JSON_SESSION_AGE,
    LOGIN_BACKOFF_MULTIPLIER,
    LOGIN_INITIAL_BACKOFF_SECONDS,
    LOGIN_MAX_BACKOFF_SECONDS,
    LOGIN_MAX_FAILED_ATTEMPTS,
    MAX_BACKUP_SIZE,
    MAX_CONCURRENT_HTTP_SESSIONS,
    MAX_JSON_RESPONSE_SIZE,
    PATH_JSON_RPC,
    REGA_SCRIPT_PATH,
    RENAME_SYSVAR_BY_NAME,
    TIMEOUT,
    UTF_8,
    VALUE_CHANGE_POLL_TIMEOUT_MARGIN,
    AlarmMessageData,
    BackupStatus,
    BackupStatusData,
    CCUType,
    DescriptionMarker,
    DeviceDescription,
    DeviceDetail,
    HubValueType,
    InboxDeviceData,
    Interface,
    ParameterData,
    ParamsetKey,
    ProgramData,
    RegaScript,
    ServiceMessageData,
    ServiceMessageType,
    SystemInformation,
    SystemUpdateData,
    SystemVariableData,
    SysvarValueChange,
    SysvarValueChanges,
)
from aiohomematic.exceptions import (
    AuthFailure,
    BaseHomematicException,
    CircuitBreakerOpenException,
    ClientException,
    InternalBackendException,
    NoConnectionException,
    UnsupportedException,
    ValidationException,
    ValueChangeException,
)
from aiohomematic.interfaces import IncidentRecorderProtocol, SysvarValueChangeClientProtocol
from aiohomematic.model.support import convert_value
from aiohomematic.property_decorators import DelegatedProperty
from aiohomematic.store.persistent import SessionRecorder
from aiohomematic.store.types import IncidentSeverity, IncidentType
from aiohomematic.support import (
    changed_within_seconds,
    cleanup_text_from_html_tags,
    element_matches_key,
    extract_exc_args,
    get_tls_context,
    limit_log_text,
    log_boundary_error,
    parse_sys_var,
)
from aiohomematic.support.address import is_device_address
from aiohomematic.support.file_ops import cleanup_script_for_session_recorder
from aiohomematic.support.mixins import LogContextMixin

_LOGGER: Final = logging.getLogger(__name__)

# Pre-compiled pattern for removing description markers (HAHM, HX, INTERNAL, MQTT)
# from program/sysvar descriptions. Avoids per-marker string.replace() loops.
_DESCRIPTION_MARKER_PATTERN: Final = re.compile("|".join(re.escape(marker.value) for marker in DescriptionMarker))

# Pattern to match JSON string values (between quotes, handling escaped quotes).
# This allows us to sanitize control characters only within string values, not in JSON structure.
# A string without an end is matched up to the end of the data, so that the run time stays linear.
_JSON_STRING_PATTERN: Final = re.compile(r'"[^"\\]*+(?:\\.[^"\\]*+)*+(?:"|\\?\Z)', re.DOTALL)

# Pattern to match unescaped control characters (U+0000 to U+001F, U+007F) in strings.
# These must be escaped as \uXXXX per RFC 8259. An escape sequence is matched as a whole and kept:
# a control character after a backslash has no defined meaning, so the data stays invalid.
_CONTROL_CHAR_PATTERN: Final = re.compile(r"\\.|[\x00-\x1f\x7f]", re.DOTALL)

# Media types aiohttp accepts for JSON (ClientResponse.json).
_JSON_CONTENT_TYPE_PATTERN: Final = re.compile(r"^application/(?:[\w.+-]+?\+)?json$", re.IGNORECASE)

_READ_CHUNK_SIZE: Final = 64 * 1024

# Placeholder of a script parameter, with the quote in front of it.
_SCRIPT_PLACEHOLDER_PATTERN: Final = re.compile(r'(?P<quote>"?)##(?P<name>[A-Za-z_][A-Za-z0-9_]*)##')

# Characters that no script parameter may contain: all control characters and the Unicode line separators.
_SCRIPT_UNSAFE_CHAR_PATTERN: Final = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")

_SCRIPT_NUMBER_PATTERN: Final = re.compile(r"-?[0-9]+")

# Stands for user name, password, session id and written values in recordings and logs.
_MASKED: Final = "********"

# Name of the JSON-RPC connection in incidents, which must not contain the address of the backend.
_INCIDENT_SOURCE: Final = "JSON-RPC"


def _escape_rega_string(*, value: str) -> str:
    """
    Escape a string value for safe interpolation into ReGa script string literals.

    Escapes backslashes and double quotes. A control character cannot be escaped,
    _fill_script refuses it before.

    Args:
        value: The raw string value to escape.

    Returns:
        Escaped string safe for use inside ReGa double-quoted string literals.

    """
    return value.replace("\\", "\\\\").replace('"', '\\"')


def _sanitize_json_control_chars(*, data: str) -> str:
    """
    Escape unescaped control characters in JSON string values.

    The CCU may return JSON with unescaped control characters in string values
    (e.g., device names containing newlines or tabs). This function escapes them
    to valid JSON unicode escape sequences, but only within quoted strings to
    preserve structural whitespace (newlines between JSON objects, etc.).

    Args:
        data: Raw JSON string that may contain unescaped control characters.

    Returns:
        JSON string with control characters properly escaped within string values.

    """

    def escape_control_chars_in_string(match: re.Match[str]) -> str:
        """Escape control characters within a JSON string value."""
        string_value = match.group(0)

        def escape_control_char(char_match: re.Match[str]) -> str:
            """Convert control character to unicode escape sequence."""
            if (found := char_match.group()).startswith("\\"):
                return found
            return f"\\u{ord(char_match.group()):04x}"

        return _CONTROL_CHAR_PATTERN.sub(escape_control_char, string_value)

    # Replace each JSON string with a sanitized version
    return _JSON_STRING_PATTERN.sub(escape_control_chars_in_string, data)


def _fill_script(*, script_name: str, script: str, params: Mapping[Any, Any] | None) -> str:
    """
    Fill the placeholders of a ReGa script in one pass.

    A value is escaped for the string literal it stands in. A placeholder outside a literal takes an
    integer only. The header lines, which the session recorder reads, get a percent-encoded form.

    A value with a control character is refused: a line break ends the literal, no escape for it is
    known, and silently dropping it would store another text than the caller asked for.
    """
    values = {str(name): str(value) for name, value in (params or {}).items()}
    for name, value in values.items():
        if unsafe := _SCRIPT_UNSAFE_CHAR_PATTERN.search(value):
            raise ValidationException(
                i18n.tr(
                    key="exception.client.script.control_character",
                    parameter=name,
                    script=script_name,
                    character=f"U+{ord(unsafe.group()):04X}",
                )
            )

    def fill(line: str) -> str:  # kwonly: disable
        """Fill the placeholders of one line."""
        is_comment = line.lstrip().startswith("!")

        def replace(match: re.Match[str]) -> str:
            """Return the value of one placeholder."""
            name = match.group("name")
            if (value := values.get(name)) is None:
                raise ValidationException(
                    i18n.tr(key="exception.client.script.missing_parameter", parameter=name, script=script_name)
                )
            quote_char = match.group("quote")
            if is_comment:
                return f"{quote_char}{quote(value, safe=' :')}"
            if not quote_char and not _SCRIPT_NUMBER_PATTERN.fullmatch(value):
                raise ValidationException(
                    i18n.tr(key="exception.client.script.not_a_number", parameter=name, script=script_name)
                )
            return f"{quote_char}{_escape_rega_string(value=value)}"

        return _SCRIPT_PLACEHOLDER_PATTERN.sub(replace, line)

    return "\n".join(fill(line) for line in script.split("\n"))


def _loads_with_repair(*, data: str) -> Any:
    """Parse JSON; escape raw control characters in strings only if it cannot be parsed as it is."""
    try:
        return compat.loads(data=data)
    except JSONDecodeError:
        return compat.loads(data=_sanitize_json_control_chars(data=data))


def _describe_client_error(*, exc: ClientError) -> str:
    """Describe a client error without the URL of the request, which can contain the session id."""
    if isinstance(exc, ClientResponseError):
        return f"{type(exc).__name__}, HTTP status {exc.status}"
    if isinstance(exc, ClientConnectorError):
        return limit_log_text(text=f"{type(exc).__name__}: {exc}")
    return type(exc).__name__


def _get_loggable_params(*, params: Mapping[Any, Any]) -> dict[str, Any]:
    """Return the params for the debug log, without texts that are written and values of a paramset."""
    result: dict[str, Any] = {}
    for key, value in params.items():
        if key == _JsonKey.SET:
            result[str(key)] = [item.get(_JsonKey.NAME) if isinstance(item, Mapping) else _MASKED for item in value]
        elif key == _JsonKey.SESSION_ID or (key == _JsonKey.VALUE and isinstance(value, str)):
            result[str(key)] = _MASKED
        else:
            result[str(key)] = value
    return result


async def _read_body(*, response: ClientResponse, limit: int) -> bytes:
    """Read the body of a response, at most limit bytes after decompression."""
    chunks: list[bytes] = []
    size = 0
    async for chunk in response.content.iter_chunked(_READ_CHUNK_SIZE):
        if (size := size + len(chunk)) > limit:
            response.close()
            raise ClientException(i18n.tr(key="exception.client.json_post.response_too_large", limit=limit))
        chunks.append(chunk)
    return b"".join(chunks)


# Pattern to extract character position from JSON decode error messages.
# Matches formats like "(char 10957)" used by orjson and stdlib json.
_JSON_ERROR_CHAR_POS_PATTERN: Final = re.compile(r"\(char (\d+)\)")


def _log_json_parse_error_context(*, data: str, script_name: str, error: Exception) -> None:
    """Log context around a JSON parse error for diagnostics."""
    context = ""
    if match := _JSON_ERROR_CHAR_POS_PATTERN.search(str(error)):
        pos = int(match.group(1))
        if 0 <= pos < len(data):
            start = max(0, pos - 40)
            end = min(len(data), pos + 20)
            char = data[pos]
            context = f" at position {pos} (U+{ord(char):04X} {char!r}). Context: ...{data[start:end]!r}..."
    _LOGGER.warning(
        i18n.tr(
            key="log.client.json_rpc.post_script.json_parse_error",
            script_name=script_name,
            context=context,
            error=error,
        )
    )


def _parse_tab_separated(*, value: str) -> tuple[str, ...]:
    """Parse a tab-separated string into a tuple of decoded strings."""
    if not value:
        return ()
    return tuple(unquote(string=item, encoding=ISO_8859_1) for item in value.split("\t") if item)


def _extract_message_code(*, name: str) -> tuple[str, str]:
    """
    Extract parameter code and value from a message name.

    CCU message names have the format ``AL-{ADDRESS}:{CHANNEL}.{PARAMETER}``.
    For enum parameters the CCU appends the value with a hyphen
    (``AL-NEQ0632439:1.ERROR-7``). This returns the parameter part after the
    last dot, split into code and value; the value is empty when absent.
    If no dot is present, the full name is used.
    """
    dot_index = name.rfind(".")
    code = name[dot_index + 1 :] if dot_index >= 0 else name
    if (hyphen_index := code.find("-")) > 0 and code[hyphen_index + 1 :].isdigit():
        return code[:hyphen_index], code[hyphen_index + 1 :]
    return code, ""


def _translate_message_code(*, key: str) -> str | None:
    """Return the translation of a ``message.code`` key, or None when the catalog has no entry."""
    translated = i18n.tr(key=f"message.code.{key}")
    return None if translated.startswith("message.code.") else translated


def _resolve_message_display_name(*, message_code: str, value: str = "", value_text: str = "") -> str:
    """
    Resolve a message code to a human-readable display name via i18n.

    A value-list entry resolved by the CCU (``value_text``) is looked up first,
    qualified by the code and then on its own, so ``ERROR`` + ``SABOTAGE`` yields
    the same text as the CCU WebUI. Without a translation for the entry the
    translated code is suffixed with the entry, or with the raw value.
    """
    if value_text and (
        translated := _translate_message_code(key=f"{message_code}.{value_text}")
        or _translate_message_code(key=value_text)
    ):
        return translated
    code_text = _translate_message_code(key=message_code) or message_code
    if value_text:
        return f"{code_text}: {value_text}"
    if value:
        return f"{code_text} ({value})"
    return code_text


def _resolve_msg_type_name(*, msg_type: int) -> str:
    """Resolve a numeric message type to a human-readable name via i18n."""
    translated = i18n.tr(key=f"message.type.{msg_type}")
    return translated if not translated.startswith("message.type.") else str(msg_type)


class _ProgramDetails(NamedTuple):
    """Represent the program details that Program.getAll does not return."""

    descriptions: Mapping[str, str]
    copy_ids: frozenset[str]


@unique
class _JsonKey(StrEnum):
    """Enum for Homematic json keys."""

    ACTION = "action"
    ADDRESS = "address"
    AVAILABLE_FIRMWARE = "available_firmware"
    CHANGES = "changes"
    CHANNELS = "channels"
    CHANNEL_ADDRESS = "channelAddress"
    CHANNEL_IDS = "channelIds"
    CHN_ID = "chnID"
    CHECK_SCRIPT_AVAILABLE = "check_script_available"
    CLIENT = "client"
    COUNTER = "counter"
    CURRENT_FIRMWARE = "current_firmware"
    DESCRIPTION = "description"
    DEVICE_ADDRESS = "device_address"
    DEVICE_NAME = "device_name"
    ERROR = "error"
    FILE = "file"
    FILENAME = "filename"
    FUNCTIONS = "functions"
    HOSTNAME = "hostname"
    ID = "id"
    INIT_VAL = "init_val"
    INSTALL_MODE = "installMode"
    INTERFACE = "interface"
    INTERNAL = "internal"
    IS_ACTIVE = "isActive"
    IS_COPY = "isCopy"
    IS_HA_APP = "is_ha_app"
    IS_INTERNAL = "isInternal"
    KEY = "key"
    KEYMODE = "keymode"
    LAST_EXECUTE_TIME = "lastExecuteTime"
    LAST_TIMESTAMP = "last_timestamp"
    LAST_TRIGGER = "last_trigger"
    LOST = "lost"
    MAX_VALUE = "maxValue"
    MAX_WAIT = "maxWait"
    MESSAGE = "message"
    MESSAGE_ID = "message_id"
    MIN_VALUE = "minValue"
    MIN_WAIT = "minWait"
    MODE = "mode"
    NAME = "name"
    ON = "on"
    PARAMETER_ID = "parameterId"
    PARAMSET_KEY = "paramsetKey"
    PASSWORD = "password"  # noqa: S105  # nosec B105
    PRODUCT = "product"
    QUITTABLE = "quittable"
    RESULT = "result"
    ROOMS = "rooms"
    SCRIPT = "script"
    RECEIVER_ADDRESS = "receiverAddress"
    SENDER_ADDRESS = "senderAddress"
    SERIAL = "serial"
    SESSION_ID = "_session_id_"
    SET = "set"
    SUPPRESS = "suppress"
    SID = "sid"
    SIZE = "size"
    STATE = "state"
    STATUS = "status"
    SUCCESS = "success"
    TIME = "time"
    TIMESTAMP = "timestamp"
    TYPE = "type"
    UNIT = "unit"
    UPDATE_AVAILABLE = "update_available"
    URL = "url"
    USERNAME = "username"
    VALUE = "value"
    VALUE_TEXT = "value_text"
    VALUE_KEY = "valueKey"
    VALUE_LIST = "valueList"
    VERSION = "version"


@unique
class _JsonRpcMethod(StrEnum):
    """Enum for Homematic json rpc methods types."""

    CCU_GET_AUTH_ENABLED = "CCU.getAuthEnabled"
    CCU_GET_HTTPS_REDIRECT_ENABLED = "CCU.getHttpsRedirectEnabled"
    CHANNEL_HAS_PROGRAM_IDS = "Channel.hasProgramIds"
    CHANNEL_SET_NAME = "Channel.setName"
    DEVICE_LIST_ALL_DETAIL = "Device.listAllDetail"
    DEVICE_SET_NAME = "Device.setName"
    INTERFACE_GET_DEVICE_DESCRIPTION = "Interface.getDeviceDescription"
    INTERFACE_GET_INSTALL_MODE = "Interface.getInstallMode"
    INTERFACE_GET_LINK_INFO = "Interface.getLinkInfo"
    INTERFACE_GET_MASTER_VALUE = "Interface.getMasterValue"
    INTERFACE_GET_PARAMSET = "Interface.getParamset"
    INTERFACE_GET_PARAMSET_DESCRIPTION = "Interface.getParamsetDescription"
    INTERFACE_GET_VALUE = "Interface.getValue"
    INTERFACE_IS_PRESENT = "Interface.isPresent"
    INTERFACE_GET_SUPPRESSED_SERVICE_MESSAGES = "Interface.getSuppressedServiceMessages"
    INTERFACE_LIST_DEVICES = "Interface.listDevices"
    INTERFACE_LIST_INTERFACES = "Interface.listInterfaces"
    INTERFACE_PUT_PARAMSET = "Interface.putParamset"
    INTERFACE_SET_INSTALL_MODE_HMIP = "Interface.setInstallModeHMIP"
    INTERFACE_SET_LINK_INFO = "Interface.setLinkInfo"
    INTERFACE_SET_VALUE = "Interface.setValue"
    INTERFACE_SUPPRESS_SERVICE_MESSAGES = "Interface.suppressServiceMessages"
    PROGRAM_EXECUTE = "Program.execute"
    PROGRAM_GET_ALL = "Program.getAll"
    REGA_RUN_SCRIPT = "ReGa.runScript"
    ROOM_GET_ALL = "Room.getAll"
    SESSION_LOGIN = "Session.login"
    SESSION_LOGOUT = "Session.logout"
    SESSION_RENEW = "Session.renew"
    SUBSECTION_GET_ALL = "Subsection.getAll"
    SYSTEM_LIST_METHODS = "system.listMethods"
    SYSVAR_CREATE_BOOL = "SysVar.createBool"
    SYSVAR_CREATE_ENUM = "SysVar.createEnum"
    SYSVAR_CREATE_FLOAT = "SysVar.createFloat"
    SYSVAR_DELETE_SYSVAR_BY_NAME = "SysVar.deleteSysVarByName"
    SYSVAR_GET_ALL = "SysVar.getAll"
    SYSVAR_GET_VALUE_BY_NAME = "SysVar.getValueByName"
    SYSVAR_SET_BOOL = "SysVar.setBool"
    SYSVAR_SET_FLOAT = "SysVar.setFloat"
    VALUE_CHANGE_GET_VALUES = "ValueChange.getValues"
    VALUE_CHANGE_POLL = "ValueChange.poll"
    VALUE_CHANGE_SUBSCRIBE = "ValueChange.subscribe"
    VALUE_CHANGE_UNSUBSCRIBE = "ValueChange.unsubscribe"


# Methods allowed through even when circuit breaker is open (session management)
_CIRCUIT_BREAKER_BYPASS_METHODS: Final = (
    _JsonRpcMethod.SESSION_LOGIN,
    _JsonRpcMethod.SESSION_LOGOUT,
    _JsonRpcMethod.SESSION_RENEW,
)

# Optional long-polling methods for system variable values (opt-in, OptionalSettings.SYSVAR_VALUE_CHANGE).
# They are sent through _post_value_change only, never through _do_post, and a backend without them
# is not reported by _check_supported_methods.
_VALUE_CHANGE_METHODS: Final = frozenset(
    {
        _JsonRpcMethod.VALUE_CHANGE_GET_VALUES,
        _JsonRpcMethod.VALUE_CHANGE_POLL,
        _JsonRpcMethod.VALUE_CHANGE_SUBSCRIBE,
        _JsonRpcMethod.VALUE_CHANGE_UNSUBSCRIBE,
    }
)

# Read-only methods that are sent once more when the server drops the connection mid-request.
# aiohttp retries a dropped keep-alive connection itself only for idempotent HTTP methods
# (GET, HEAD, OPTIONS, TRACE, PUT, DELETE), never for POST, which JSON-RPC uses throughout.
# Session.* is left out on purpose: a repeated login may open a second session on the backend.
_RETRY_ON_DISCONNECT_METHODS: Final = frozenset(
    {
        _JsonRpcMethod.CCU_GET_AUTH_ENABLED,
        _JsonRpcMethod.CCU_GET_HTTPS_REDIRECT_ENABLED,
        _JsonRpcMethod.CHANNEL_HAS_PROGRAM_IDS,
        _JsonRpcMethod.DEVICE_LIST_ALL_DETAIL,
        _JsonRpcMethod.INTERFACE_GET_DEVICE_DESCRIPTION,
        _JsonRpcMethod.INTERFACE_GET_INSTALL_MODE,
        _JsonRpcMethod.INTERFACE_GET_LINK_INFO,
        _JsonRpcMethod.INTERFACE_GET_MASTER_VALUE,
        _JsonRpcMethod.INTERFACE_GET_PARAMSET,
        _JsonRpcMethod.INTERFACE_GET_PARAMSET_DESCRIPTION,
        _JsonRpcMethod.INTERFACE_GET_SUPPRESSED_SERVICE_MESSAGES,
        _JsonRpcMethod.INTERFACE_GET_VALUE,
        _JsonRpcMethod.INTERFACE_IS_PRESENT,
        _JsonRpcMethod.INTERFACE_LIST_DEVICES,
        _JsonRpcMethod.INTERFACE_LIST_INTERFACES,
        _JsonRpcMethod.PROGRAM_GET_ALL,
        _JsonRpcMethod.ROOM_GET_ALL,
        _JsonRpcMethod.SUBSECTION_GET_ALL,
        _JsonRpcMethod.SYSTEM_LIST_METHODS,
        _JsonRpcMethod.SYSVAR_GET_ALL,
        _JsonRpcMethod.SYSVAR_GET_VALUE_BY_NAME,
    }
)

# ReGa scripts that only read, retried like the methods above. A script belongs here only when
# nothing in it changes state: no State()/Active()/AlReceipt(), and system.Exec() only for
# reading commands (cat, grep, test, ps, hostname, printenv). get_system_update_info is left
# out because it runs checkFirmwareUpdate.sh.
_RETRY_ON_DISCONNECT_SCRIPTS: Final = frozenset(
    {
        RegaScript.CREATE_BACKUP_STATUS,
        RegaScript.FETCH_ALL_DEVICE_DATA,
        RegaScript.GET_ALARM_MESSAGES,
        RegaScript.GET_BACKEND_INFO,
        RegaScript.GET_INBOX_DEVICES,
        RegaScript.GET_PROGRAM_DESCRIPTIONS,
        RegaScript.GET_SERIAL,
        RegaScript.GET_SERVICE_MESSAGES,
        RegaScript.GET_SYSTEM_VARIABLE_DESCRIPTIONS,
    }
)


class AioJsonRpcAioHttpClient(LogContextMixin, SysvarValueChangeClientProtocol):
    """Connection to CCU JSON-RPC Server."""

    def __init__(
        self,
        *,
        username: str,
        password: str,
        device_url: str,
        connection_state: hmcu.CentralConnectionState,
        client_session: ClientSession | None = None,
        tls: bool = False,
        verify_tls: bool = False,
        session_recorder: SessionRecorder | None = None,
        circuit_breaker_config: CircuitBreakerConfig | None = None,
        event_bus: EventBus | None = None,
        incident_recorder: IncidentRecorderProtocol | None = None,
    ) -> None:
        """Session setup."""
        self._client_session: Final = (
            # One connection more than the request semaphore allows: the slot for a waiting ValueChange.poll.
            ClientSession(connector=TCPConnector(limit=MAX_CONCURRENT_HTTP_SESSIONS + 1))
            if client_session is None
            else client_session
        )
        self._is_internal_session: Final = bool(client_session is None)
        self._connection_state: Final = connection_state
        self._username: Final = username
        self._password: Final = password
        self._looper = Looper()
        self._tls: Final = tls
        self._tls_context: Final[SSLContext | bool] = get_tls_context(verify_tls=verify_tls) if tls else False
        self._url: Final = f"{device_url}{PATH_JSON_RPC}"
        # Address after a redirect of the backend to HTTPS. _url stays the name of the connection.
        self._https_url: str | None = None
        self._https_redirect_reported: bool = False
        self._script_cache: Final[dict[RegaScript, str]] = {}
        # Sysvar ids already reported with a declared-type/value mismatch, to log them only once.
        self._sysvar_type_mismatches: Final[set[str]] = set()
        self._last_session_id_refresh: datetime | None = None
        self._session_id: str | None = None
        # Session that was dropped without a logout; it is closed before the next login.
        self._abandoned_session_id: str | None = None
        self._session_recorder: Final = session_recorder
        self._supported_methods: tuple[str, ...] | None = None
        self._http_session_semaphore: Final = Semaphore(value=MAX_CONCURRENT_HTTP_SESSIONS)
        self._session_lock: Final = asyncio.Lock()
        self._value_change_poll_lock: Final = asyncio.Lock()

        # Login rate limiting state
        self._failed_login_attempts: int = 0
        self._last_failed_login: datetime | None = None
        self._current_backoff: float = LOGIN_INITIAL_BACKOFF_SECONDS

        # Incident recorder for diagnostic events
        self._incident_recorder = incident_recorder

        # Circuit breaker for preventing retry-storms during backend outages
        # Use interface_id for health tracking; fall back to URL for logging only
        self._circuit_breaker: Final = CircuitBreaker(
            config=circuit_breaker_config,
            interface_id=self._url,
            connection_state=connection_state,
            issuer=self,
            event_bus=event_bus,
            incident_recorder=incident_recorder,
            incident_source=_INCIDENT_SOURCE,
            task_scheduler=self._looper,
        )

    @staticmethod
    def _convert_device_description(*, json_data: dict[str, Any]) -> DeviceDescription:
        """Convert json data to device description."""
        device_description = DeviceDescription(
            TYPE=json_data["type"],
            ADDRESS=json_data["address"],
            PARAMSETS=json_data["paramsets"],
        )
        if available_firmware := json_data.get("availableFirmware"):
            device_description["AVAILABLE_FIRMWARE"] = available_firmware
        if children := json_data.get("children"):
            device_description["CHILDREN"] = children
        if firmware := json_data.get("firmware"):
            device_description["FIRMWARE"] = firmware
        if firmware_updatable := json_data.get("firmwareUpdatable"):
            device_description["FIRMWARE_UPDATABLE"] = firmware_updatable
        if firmware_update_state := json_data.get("firmwareUpdateState"):
            device_description["FIRMWARE_UPDATE_STATE"] = firmware_update_state
        if interface := json_data.get("interface"):
            device_description["INTERFACE"] = interface
        if parent := json_data.get("parent"):
            device_description["PARENT"] = parent
        if link_source_role := json_data.get("linkSourceRole"):
            device_description["LINK_SOURCE_ROLES"] = link_source_role
        if link_target_role := json_data.get("linkTargetRole"):
            device_description["LINK_TARGET_ROLES"] = link_target_role
        if rx_mode := json_data.get("rxMode"):
            device_description["RX_MODE"] = rx_mode
        if subtype := json_data.get("subType"):
            device_description["SUBTYPE"] = subtype
        if updatable := json_data.get("updatable"):
            device_description["UPDATABLE"] = updatable
        return device_description

    @staticmethod
    def _convert_parameter_data(*, json_data: dict[str, Any]) -> ParameterData:
        """Convert json data to parameter data."""
        _type = json_data["TYPE"]
        _value_list = json_data.get("VALUE_LIST", ())

        parameter_data = ParameterData(
            DEFAULT=convert_value(value=json_data["DEFAULT"], target_type=_type, value_list=_value_list),
            FLAGS=int(json_data["FLAGS"]),
            ID=json_data["ID"],
            MAX=convert_value(value=json_data.get("MAX"), target_type=_type, value_list=_value_list),
            MIN=convert_value(value=json_data.get("MIN"), target_type=_type, value_list=_value_list),
            OPERATIONS=int(json_data["OPERATIONS"]),
            TYPE=_type,
        )
        if special := json_data.get("SPECIAL"):
            parameter_data["SPECIAL"] = special
        if unit := json_data.get("UNIT"):
            parameter_data["UNIT"] = str(unit)
        if value_list := _value_list:
            parameter_data["VALUE_LIST"] = value_list.split(" ")

        return parameter_data

    circuit_breaker: Final = DelegatedProperty[CircuitBreaker](path="_circuit_breaker")
    tls: Final = DelegatedProperty[bool](path="_tls", log_context=True)
    url: Final = DelegatedProperty[str | None](path="_url", log_context=True)

    @property
    def _has_credentials(self) -> bool:
        """Return if credentials are available."""
        return self._username is not None and self._username != "" and self._password is not None

    @property
    def _has_session_recently_refreshed(self) -> bool:
        """Check if session id has been modified within 90 seconds."""
        if self._last_session_id_refresh is None:
            return False
        return changed_within_seconds(last_change=self._last_session_id_refresh, max_age=JSON_SESSION_AGE)

    @property
    def _request_url(self) -> str:
        """Return the address for the next request."""
        return self._https_url or self._url

    @property
    def is_activated(self) -> bool:
        """If session exists, then it is activated."""
        return self._session_id is not None

    async def accept_device_in_inbox(self, *, device_address: str) -> bool:
        """
        Accept a device from the CCU inbox.

        Args:
            device_address: The address of the device to accept.

        Returns:
            True if the device was accepted successfully.

        """
        if not is_device_address(address=device_address):
            _LOGGER.error(
                i18n.tr(
                    key="log.client.json_rpc.accept_device_in_inbox.invalid_address",
                    device_address=device_address,
                )
            )
            return False
        try:
            response = await self._post_script(
                script_name=RegaScript.ACCEPT_DEVICE_IN_INBOX,
                extra_params={_JsonKey.DEVICE_ADDRESS: device_address},
            )

            _LOGGER.debug("ACCEPT_DEVICE_IN_INBOX: Accepting device %s", device_address)
            if json_result := response[_JsonKey.RESULT]:
                return bool(json_result.get(_JsonKey.SUCCESS, False))
        except JSONDecodeError as jderr:
            _LOGGER.error(
                i18n.tr(
                    key="log.client.json_rpc.accept_device_in_inbox.failed",
                    device_address=device_address,
                    reason=extract_exc_args(exc=jderr),
                )
            )

        return False

    async def acknowledge_message(self, *, message_id: str) -> bool:
        """
        Acknowledge (receipt) a service message or alarm message.

        Args:
            message_id: The Rega ID of the message to acknowledge.

        Returns:
            True if the message was acknowledged successfully.

        """
        try:
            response = await self._post_script(
                script_name=RegaScript.ACKNOWLEDGE_MESSAGE,
                extra_params={_JsonKey.MESSAGE_ID: message_id},
            )

            _LOGGER.debug("ACKNOWLEDGE_MESSAGE: Acknowledging message %s", message_id)
            if json_result := response[_JsonKey.RESULT]:
                return bool(json_result.get(_JsonKey.SUCCESS, False))
        except JSONDecodeError as jderr:
            _LOGGER.error(
                i18n.tr(
                    key="log.client.json_rpc.acknowledge_message.decode_failed",
                    message_id=message_id,
                    reason=extract_exc_args(exc=jderr),
                )
            )

        return False

    def clear_session(self) -> None:
        """Clear the current session. The next login closes it on the backend first."""
        if self._session_id:
            self._abandoned_session_id = self._session_id
        self._session_id = None

    async def create_backup_start(self) -> bool:
        """Start a system backup on the CCU in the background."""
        try:
            response = await self._post_script(script_name=RegaScript.CREATE_BACKUP_START)

            _LOGGER.debug("CREATE_BACKUP_START: Starting system backup in background")
            if json_result := response[_JsonKey.RESULT]:
                return bool(json_result.get(_JsonKey.SUCCESS, False))
        except JSONDecodeError as jderr:
            _LOGGER.error(
                i18n.tr(
                    key="log.client.json_rpc.create_backup_start.failed",
                    reason=extract_exc_args(exc=jderr),
                )
            )

        return False

    async def create_backup_status(self) -> BackupStatusData:
        """Check the status of a backup started by create_backup_start."""
        try:
            response = await self._post_script(script_name=RegaScript.CREATE_BACKUP_STATUS)

            _LOGGER.debug("CREATE_BACKUP_STATUS: Checking backup status")
            if json_result := response[_JsonKey.RESULT]:
                status_str = json_result.get(_JsonKey.STATUS, BackupStatus.IDLE)
                try:
                    status = BackupStatus(status_str)
                except ValueError:
                    status = BackupStatus.IDLE

                return BackupStatusData(
                    status=status,
                    file_path=json_result.get(_JsonKey.FILE, ""),
                    filename=json_result.get(_JsonKey.FILENAME, ""),
                    size=json_result.get(_JsonKey.SIZE, 0),
                )
        except JSONDecodeError as jderr:
            _LOGGER.error(
                i18n.tr(
                    key="log.client.json_rpc.create_backup_status.failed",
                    reason=extract_exc_args(exc=jderr),
                )
            )

        return BackupStatusData(status=BackupStatus.IDLE)

    async def create_system_variable_bool(self, *, name: str, init_val: bool = False) -> dict[str, Any]:
        """Create a boolean system variable on the backend."""
        params = {
            _JsonKey.NAME: name,
            _JsonKey.INIT_VAL: int(init_val),
            _JsonKey.INTERNAL: 0,
            _JsonKey.CHN_ID: -1,
        }
        response = await self._post(method=_JsonRpcMethod.SYSVAR_CREATE_BOOL, extra_params=params)
        result: dict[str, Any] = response.get(_JsonKey.RESULT, {})
        _LOGGER.debug("CREATE_SYSTEM_VARIABLE_BOOL: Created bool sysvar '%s'", name)
        return result

    async def create_system_variable_enum(
        self,
        *,
        name: str,
        value_list: tuple[str, ...],
    ) -> dict[str, Any]:
        """Create an enum system variable on the backend."""
        params = {
            _JsonKey.NAME: name,
            _JsonKey.VALUE_LIST: ";".join(value_list),
            _JsonKey.INTERNAL: 0,
            _JsonKey.CHN_ID: -1,
        }
        response = await self._post(method=_JsonRpcMethod.SYSVAR_CREATE_ENUM, extra_params=params)
        result: dict[str, Any] = response.get(_JsonKey.RESULT, {})
        _LOGGER.debug("CREATE_SYSTEM_VARIABLE_ENUM: Created enum sysvar '%s'", name)
        return result

    async def create_system_variable_float(
        self,
        *,
        name: str,
        min_value: float = 0.0,
        max_value: float = 65000.0,
    ) -> dict[str, Any]:
        """Create a float system variable on the backend."""
        params = {
            _JsonKey.NAME: name,
            _JsonKey.MIN_VALUE: min_value,
            _JsonKey.MAX_VALUE: max_value,
            _JsonKey.INTERNAL: 0,
            _JsonKey.CHN_ID: -1,
        }
        response = await self._post(method=_JsonRpcMethod.SYSVAR_CREATE_FLOAT, extra_params=params)
        result: dict[str, Any] = response.get(_JsonKey.RESULT, {})
        _LOGGER.debug("CREATE_SYSTEM_VARIABLE_FLOAT: Created float sysvar '%s'", name)
        return result

    async def delete_system_variable(self, *, name: str) -> bool:
        """Delete a system variable from the backend."""
        params = {_JsonKey.NAME: name}
        response = await self._post(
            method=_JsonRpcMethod.SYSVAR_DELETE_SYSVAR_BY_NAME,
            extra_params=params,
        )

        _LOGGER.debug("DELETE_SYSTEM_VARIABLE: Getting System variable")
        if json_result := response[_JsonKey.RESULT]:
            deleted = json_result
            _LOGGER.debug("DELETE_SYSTEM_VARIABLE: Deleted: %s", str(deleted))

        return True

    async def download_backup(self) -> bytes | None:
        """
        Download a backup file from the CCU.

        The CCU's cp_security.cgi endpoint creates and downloads a fresh backup.

        Returns:
            Backup file content as bytes, or None if download failed.

        """
        if not self._client_session:
            _LOGGER.error(i18n.tr(key="exception.client.json_post.no_session"))
            return None

        # Get session ID for authentication
        await self._login_or_renew()
        if not self._session_id:
            _LOGGER.error(i18n.tr(key="log.client.json_rpc.download_backup.no_session"))
            return None

        # Build download URL - CCU creates and serves backup via cp_security.cgi
        # Session ID must be wrapped in @ symbols: sid=@SESSION_ID@
        download_url = f"{self._request_url.replace(PATH_JSON_RPC, '')}/config/cp_security.cgi?sid=@{self._session_id}@&action=create_backup"

        try:
            _LOGGER.debug("DOWNLOAD_BACKUP: Downloading backup from %s", download_url.partition("?")[0])
            async with self._client_session.get(
                url=download_url,
                timeout=ClientTimeout(total=300),  # 5 minutes timeout for large backups
                ssl=self._tls_context,
                allow_redirects=False,
            ) as response:
                if response.status == 200:
                    content = await _read_body(response=response, limit=MAX_BACKUP_SIZE)
                    _LOGGER.debug("DOWNLOAD_BACKUP: Downloaded %d bytes", len(content))
                    return content
                _LOGGER.error(
                    i18n.tr(
                        key="log.client.json_rpc.download_backup.failed",
                        status=response.status,
                    )
                )
        except ClientError as cerr:
            _LOGGER.error(
                i18n.tr(
                    key="log.client.json_rpc.download_backup.error",
                    reason=_describe_client_error(exc=cerr),
                )
            )
        except ClientException as cexc:
            _LOGGER.error(
                i18n.tr(
                    key="log.client.json_rpc.download_backup.error",
                    reason=extract_exc_args(exc=cexc),
                )
            )

        return None

    async def download_firmware(self, *, firmware_url: str) -> bool:
        """
        Download firmware to the CCU for installation.

        Args:
            firmware_url: URL to download the firmware from. Only http and https schemes are allowed.

        Returns:
            True if firmware was downloaded successfully, False otherwise.

        """
        if not self._client_session:
            _LOGGER.error(i18n.tr(key="exception.client.json_post.no_session"))
            return False

        if not firmware_url.startswith(("http://", "https://")):
            _LOGGER.error(
                i18n.tr(
                    key="log.client.json_rpc.download_firmware.invalid_url",
                    url=firmware_url,
                )
            )
            return False

        # CCU downloads firmware via /config/cp_maintenance.cgi with POST
        upload_url = f"{self._request_url.replace(PATH_JSON_RPC, '')}/config/cp_maintenance.cgi"

        try:
            _LOGGER.debug("DOWNLOAD_FIRMWARE: Downloading firmware from %s", firmware_url)
            # Get session ID for authentication
            await self._login_or_renew()
            if not self._session_id:
                _LOGGER.error(i18n.tr(key="log.client.json_rpc.download_firmware.no_session"))
                return False

            # CCU expects firmware URL to be passed to maintenance CGI
            params = {
                _JsonKey.SID: self._session_id,
                _JsonKey.ACTION: "download_firmware",
                _JsonKey.URL: firmware_url,
            }

            async with self._client_session.post(
                url=upload_url,
                data=params,
                timeout=ClientTimeout(total=600),  # 10 minutes timeout for large firmware
                ssl=self._tls_context,
                allow_redirects=False,
            ) as response:
                if response.status == 200:
                    _LOGGER.debug("DOWNLOAD_FIRMWARE: Firmware download initiated")
                    return True
                _LOGGER.error(
                    i18n.tr(
                        key="log.client.json_rpc.download_firmware.failed",
                        status=response.status,
                    )
                )
        except ClientError as cerr:
            _LOGGER.error(
                i18n.tr(
                    key="log.client.json_rpc.download_firmware.error",
                    reason=_describe_client_error(exc=cerr),
                )
            )

        return False

    async def execute_program(self, *, pid: str) -> bool:
        """Execute a program on the backend."""
        params = {
            _JsonKey.ID: pid,
        }

        response = await self._post(method=_JsonRpcMethod.PROGRAM_EXECUTE, extra_params=params)
        _LOGGER.debug("EXECUTE_PROGRAM: Executing a program")

        if json_result := response[_JsonKey.RESULT]:
            _LOGGER.debug(
                "EXECUTE_PROGRAM: Result while executing program: %s",
                str(json_result),
            )

        return True

    async def get_alarm_messages(self) -> tuple[AlarmMessageData, ...]:
        """Get all active alarm messages from the backend."""
        messages: list[AlarmMessageData] = []

        try:
            response = await self._post_script(script_name=RegaScript.GET_ALARM_MESSAGES)

            _LOGGER.debug("GET_ALARM_MESSAGES: Getting alarm messages")
            if json_result := response[_JsonKey.RESULT]:
                for msg in json_result:
                    name = unquote(string=msg[_JsonKey.NAME], encoding=ISO_8859_1)
                    message_code, _ = _extract_message_code(name=name)
                    messages.append(
                        AlarmMessageData(
                            alarm_id=msg[_JsonKey.ID],
                            name=name,
                            display_name=_resolve_message_display_name(message_code=message_code),
                            description=unquote(string=msg.get(_JsonKey.DESCRIPTION, ""), encoding=ISO_8859_1),
                            device_name=unquote(string=msg.get(_JsonKey.DEVICE_NAME, ""), encoding=ISO_8859_1),
                            timestamp=msg.get(_JsonKey.TIMESTAMP, ""),
                            last_timestamp=msg.get(_JsonKey.LAST_TIMESTAMP, ""),
                            counter=msg.get(_JsonKey.COUNTER, 0),
                            last_trigger=unquote(string=msg.get(_JsonKey.LAST_TRIGGER, ""), encoding=ISO_8859_1),
                            rooms=_parse_tab_separated(
                                value=msg.get(_JsonKey.ROOMS, ""),
                            ),
                        )
                    )
        except JSONDecodeError as jderr:
            _LOGGER.error(
                i18n.tr(
                    key="log.client.json_rpc.get_alarm_messages.decode_failed",
                    reason=extract_exc_args(exc=jderr),
                )
            )

        return tuple(messages)

    async def get_all_channel_ise_ids_function(self) -> Mapping[int, set[str]]:
        """Get all ise_ids per function from the backend."""
        ise_ids_function: dict[int, set[str]] = {}

        response = await self._post(
            method=_JsonRpcMethod.SUBSECTION_GET_ALL,
        )

        _LOGGER.debug("GET_ALL_CHANNEL_IDS_PER_FUNCTION: Getting all functions")
        if json_result := response[_JsonKey.RESULT]:
            for function in json_result:
                function_id = int(function[_JsonKey.ID])
                function_name = function[_JsonKey.NAME]
                if function_id not in ise_ids_function:
                    ise_ids_function[function_id] = set()
                ise_ids_function[function_id].add(function_name)
                for ise_id in function[_JsonKey.CHANNEL_IDS]:
                    if ise_id not in ise_ids_function:
                        ise_ids_function[ise_id] = set()
                    ise_ids_function[ise_id].add(function_name)

        return ise_ids_function

    async def get_all_channel_ise_ids_room(self) -> Mapping[int, set[str]]:
        """Get all ise_ids per room from the backend."""
        ise_ids_room: dict[int, set[str]] = {}

        response = await self._post(
            method=_JsonRpcMethod.ROOM_GET_ALL,
        )

        _LOGGER.debug("GET_ALL_CHANNEL_IDS_PER_ROOM: Getting all rooms")
        if json_result := response[_JsonKey.RESULT]:
            for room in json_result:
                room_id = int(room[_JsonKey.ID])
                room_name = room[_JsonKey.NAME]
                if room_id not in ise_ids_room:
                    ise_ids_room[room_id] = set()
                ise_ids_room[room_id].add(room_name)
                for ise_id in room[_JsonKey.CHANNEL_IDS]:
                    if ise_id not in ise_ids_room:
                        ise_ids_room[ise_id] = set()
                    ise_ids_room[ise_id].add(room_name)

        return ise_ids_room

    async def get_all_device_data(self, *, interface: Interface) -> Mapping[str, Any]:
        """Get the all device data of the backend."""
        all_device_data: dict[str, Any] = {}
        params = {
            _JsonKey.INTERFACE: interface,
        }
        try:
            response = await self._post_script(script_name=RegaScript.FETCH_ALL_DEVICE_DATA, extra_params=params)

            if json_result := response[_JsonKey.RESULT]:
                all_device_data = {
                    unquote(string=k, encoding=ISO_8859_1): unquote(string=v, encoding=ISO_8859_1)
                    if isinstance(v, str)
                    else v
                    for k, v in json_result.items()
                }

        except (ContentTypeError, JSONDecodeError) as cerr:
            raise ClientException(
                i18n.tr(
                    key="exception.client.get_all_device_data.failed",
                    interface=interface,
                )
            ) from cerr

        # The size is the only externally visible evidence of what the bulk fetch returned;
        # an empty result is what distinguishes "the backend has no timestamped value" from
        # "the value never reached the data point".
        _LOGGER.debug("GET_ALL_DEVICE_DATA: Got %i values for interface %s", len(all_device_data), interface)
        return all_device_data

    async def get_all_programs(self, *, markers: tuple[DescriptionMarker | str, ...]) -> tuple[ProgramData, ...]:
        """Get the all programs of the backend."""
        all_programs: list[ProgramData] = []

        response = await self._post(
            method=_JsonRpcMethod.PROGRAM_GET_ALL,
        )

        _LOGGER.debug("GET_ALL_PROGRAMS: Getting all programs")
        if json_result := response[_JsonKey.RESULT]:
            details = await self._get_program_details()
            for prog in json_result:
                # The WebUI editor works on a copy of the program; it is not a program of its own.
                if (pid := prog[_JsonKey.ID]) in details.copy_ids:
                    continue
                enabled_default = False
                if (is_internal := prog[_JsonKey.IS_INTERNAL]) is True:
                    if markers:
                        if DescriptionMarker.INTERNAL not in markers:
                            continue
                        enabled_default = True
                    elif DEFAULT_INCLUDE_INTERNAL_PROGRAMS is False:
                        continue

                description = details.descriptions.get(pid)
                if not is_internal and markers:
                    if not element_matches_key(
                        search_elements=markers,
                        compare_with=description,
                        ignore_case=False,
                        do_left_wildcard_search=True,
                    ):
                        continue
                    enabled_default = True
                if description:
                    # Remove default markers from description
                    description = _DESCRIPTION_MARKER_PATTERN.sub("", description).strip()
                name = prog[_JsonKey.NAME]
                is_active = prog[_JsonKey.IS_ACTIVE]
                last_execute_time = prog[_JsonKey.LAST_EXECUTE_TIME]

                all_programs.append(
                    ProgramData(
                        pid=pid,
                        legacy_name=name,
                        description=description,
                        is_active=is_active,
                        is_internal=is_internal,
                        last_execute_time=last_execute_time,
                        enabled_default=enabled_default,
                    )
                )

        return tuple(all_programs)

    async def get_all_system_variables(
        self, *, markers: tuple[DescriptionMarker | str, ...]
    ) -> tuple[SystemVariableData, ...]:
        """Get all system variables from the backend."""
        variables: list[SystemVariableData] = []

        response = await self._post(
            method=_JsonRpcMethod.SYSVAR_GET_ALL,
        )

        _LOGGER.debug("GET_ALL_SYSTEM_VARIABLES: Getting all system variables")
        if json_result := response[_JsonKey.RESULT]:
            descriptions = await self._get_system_variable_descriptions()
            for var in json_result:
                if (var_id := var[_JsonKey.ID]) in IGNORE_SYSVARS_BY_ID:
                    continue
                enabled_default, include = _resolve_sysvar_enabled_default(
                    var_id=var_id,
                    is_internal=var[_JsonKey.IS_INTERNAL],
                    description=descriptions.get(var_id),
                    markers=markers,
                )
                if not include:
                    continue

                legacy_name = RENAME_SYSVAR_BY_NAME.get(var[_JsonKey.NAME], var[_JsonKey.NAME])
                variables.append(
                    _build_sysvar_record(
                        var=var,
                        var_id=var_id,
                        legacy_name=legacy_name,
                        description=descriptions.get(var_id),
                        enabled_default=enabled_default,
                        type_mismatches=self._sysvar_type_mismatches,
                    )
                )

        return tuple(variables)

    async def get_device_description(self, *, interface: Interface, address: str) -> DeviceDescription | None:
        """Get device descriptions from the backend."""
        device_description: DeviceDescription | None = None
        params = {
            _JsonKey.INTERFACE: interface,
            _JsonKey.ADDRESS: address,
        }

        response = await self._post(method=_JsonRpcMethod.INTERFACE_GET_DEVICE_DESCRIPTION, extra_params=params)

        _LOGGER.debug("GET_DEVICE_DESCRIPTION: Getting the device description")
        if json_result := response[_JsonKey.RESULT]:
            device_description = self._convert_device_description(json_data=json_result)

        return device_description

    async def get_device_details(self) -> tuple[DeviceDetail, ...]:
        """Get the device details of the backend."""
        device_details: tuple[DeviceDetail, ...] = ()

        response = await self._post(
            method=_JsonRpcMethod.DEVICE_LIST_ALL_DETAIL,
        )

        _LOGGER.debug("GET_DEVICE_DETAILS: Getting the device details")
        if json_result := response[_JsonKey.RESULT]:
            device_details = tuple(json_result)

        return device_details

    async def get_inbox_devices(self) -> tuple[InboxDeviceData, ...]:
        """Get all devices in the inbox (not yet configured)."""
        devices: list[InboxDeviceData] = []

        try:
            response = await self._post_script(script_name=RegaScript.GET_INBOX_DEVICES)

            _LOGGER.debug("GET_INBOX_DEVICES: Getting inbox devices")
            if json_result := response[_JsonKey.RESULT]:
                devices.extend(
                    InboxDeviceData(
                        device_id=dev[_JsonKey.ID],
                        address=dev.get(_JsonKey.ADDRESS, ""),
                        name=unquote(string=dev.get(_JsonKey.NAME, ""), encoding=ISO_8859_1),
                        device_type=dev.get(_JsonKey.TYPE, ""),
                        interface=dev.get(_JsonKey.INTERFACE, ""),
                    )
                    for dev in json_result
                )
        except JSONDecodeError as jderr:
            _LOGGER.error(
                i18n.tr(
                    key="log.client.json_rpc.get_inbox_devices.decode_failed",
                    reason=extract_exc_args(exc=jderr),
                )
            )

        return tuple(devices)

    async def get_install_mode(self, *, interface: Interface) -> int:
        """Get the remaining install mode time for an interface."""
        params = {_JsonKey.INTERFACE: interface}

        response = await self._post(method=_JsonRpcMethod.INTERFACE_GET_INSTALL_MODE, extra_params=params)

        _LOGGER.debug("GET_INSTALL_MODE: Getting remaining install mode time for %s", interface)
        if json_result := response[_JsonKey.RESULT]:
            return int(json_result)

        return 0

    async def get_ise_id_by_address(self, *, address: str) -> int | None:
        """
        Get the ReGa ID for a device or channel address.

        Args:
            address: The address of the device or channel.

        Returns:
            The ReGa ID if found, None otherwise.

        """
        is_dev = is_device_address(address=address)

        details = await self.get_device_details()
        for detail in details:
            if is_dev:
                if detail["address"] == address:
                    return detail["id"]
            else:
                for channel in detail["channels"]:
                    if channel["address"] == address:
                        return channel["id"]

        return None

    async def get_link_info(
        self,
        *,
        interface: Interface,
        sender_address: str,
        receiver_address: str,
    ) -> dict[str, Any]:
        """Get link info (name and description) from the backend."""
        params = {
            _JsonKey.INTERFACE: interface,
            _JsonKey.SENDER_ADDRESS: sender_address,
            _JsonKey.RECEIVER_ADDRESS: receiver_address,
        }
        response = await self._post(method=_JsonRpcMethod.INTERFACE_GET_LINK_INFO, extra_params=params)
        result: dict[str, Any] = response.get(_JsonKey.RESULT, {})
        _LOGGER.debug("GET_LINK_INFO: Got link info for %s -> %s", sender_address, receiver_address)
        return result

    async def get_paramset(
        self, *, interface: Interface, address: str, paramset_key: ParamsetKey | str
    ) -> dict[str, Any] | None:
        """Get paramset from the backend."""
        paramset: dict[str, Any] = {}
        params = {
            _JsonKey.INTERFACE: interface,
            _JsonKey.ADDRESS: address,
            _JsonKey.PARAMSET_KEY: paramset_key,
        }

        response = await self._post(
            method=_JsonRpcMethod.INTERFACE_GET_PARAMSET,
            extra_params=params,
        )

        _LOGGER.debug("GET_PARAMSET: Getting the paramset")
        if json_result := response[_JsonKey.RESULT]:
            paramset = json_result

        return paramset

    async def get_paramset_description(
        self, *, interface: Interface, address: str, paramset_key: ParamsetKey
    ) -> Mapping[str, ParameterData] | None:
        """Get paramset description from the backend."""
        paramset_description: dict[str, ParameterData] = {}
        params = {
            _JsonKey.INTERFACE: interface,
            _JsonKey.ADDRESS: address,
            _JsonKey.PARAMSET_KEY: paramset_key,
        }

        response = await self._post(method=_JsonRpcMethod.INTERFACE_GET_PARAMSET_DESCRIPTION, extra_params=params)

        _LOGGER.debug("GET_PARAMSET_DESCRIPTIONS: Getting the paramset descriptions")
        if json_result := response[_JsonKey.RESULT]:
            paramset_description = {data["NAME"]: self._convert_parameter_data(json_data=data) for data in json_result}

        return paramset_description

    async def get_service_messages(
        self,
        *,
        message_type: ServiceMessageType | None = None,
    ) -> tuple[ServiceMessageData, ...]:
        """
        Get all active service messages from the backend.

        Args:
            message_type: Filter by message type. If None, return all messages.

        """
        messages: list[ServiceMessageData] = []

        try:
            response = await self._post_script(script_name=RegaScript.GET_SERVICE_MESSAGES)

            _LOGGER.debug("GET_SERVICE_MESSAGES: Getting service messages")
            if json_result := response[_JsonKey.RESULT]:
                for msg in json_result:
                    msg_type = msg[_JsonKey.TYPE]
                    if message_type is not None and msg_type != message_type:
                        continue
                    name = unquote(string=msg[_JsonKey.NAME], encoding=ISO_8859_1)
                    message_code, value = _extract_message_code(name=name)
                    value_text = unquote(string=msg.get(_JsonKey.VALUE_TEXT, ""), encoding=ISO_8859_1)
                    messages.append(
                        ServiceMessageData(
                            msg_id=msg[_JsonKey.ID],
                            name=name,
                            timestamp=msg[_JsonKey.TIMESTAMP],
                            msg_type=msg_type,
                            message_code=message_code,
                            value=str(msg.get(_JsonKey.VALUE, value)),
                            value_text=value_text,
                            display_name=_resolve_message_display_name(
                                message_code=message_code, value=value, value_text=value_text
                            ),
                            msg_type_name=_resolve_msg_type_name(msg_type=msg_type),
                            address=msg.get(_JsonKey.ADDRESS, ""),
                            device_name=unquote(string=msg.get(_JsonKey.DEVICE_NAME, ""), encoding=ISO_8859_1),
                            last_timestamp=msg.get(_JsonKey.LAST_TIMESTAMP, ""),
                            counter=msg.get(_JsonKey.COUNTER, 0),
                            rooms=_parse_tab_separated(
                                value=msg.get(_JsonKey.ROOMS, ""),
                            ),
                            functions=_parse_tab_separated(
                                value=msg.get(_JsonKey.FUNCTIONS, ""),
                            ),
                            quittable=msg.get(_JsonKey.QUITTABLE, False),
                        )
                    )
        except JSONDecodeError as jderr:
            _LOGGER.error(
                i18n.tr(
                    key="log.client.json_rpc.get_service_messages.decode_failed",
                    reason=extract_exc_args(exc=jderr),
                )
            )

        return tuple(messages)

    async def get_subscribed_values(self, *, client_id: str) -> SysvarValueChanges:
        """Return the current values of all system variables of a ValueChange client."""
        result = await self._post_value_change(
            method=_JsonRpcMethod.VALUE_CHANGE_GET_VALUES,
            params={str(_JsonKey.CLIENT): client_id},
            http_timeout=TIMEOUT,
        )
        return _convert_value_changes(result=result)

    async def get_suppressed_service_messages(
        self,
        *,
        interface: Interface,
        channel_address: str,
    ) -> tuple[str, ...]:
        """Get suppressed service message parameter IDs for a channel."""
        params = {
            _JsonKey.INTERFACE: interface,
            _JsonKey.CHANNEL_ADDRESS: channel_address,
        }
        response = await self._post(
            method=_JsonRpcMethod.INTERFACE_GET_SUPPRESSED_SERVICE_MESSAGES,
            extra_params=params,
        )
        result = response.get(_JsonKey.RESULT, [])
        _LOGGER.debug(
            "GET_SUPPRESSED_SERVICE_MESSAGES: Got %d suppressed messages for %s",
            len(result),
            channel_address,
        )
        return tuple(result) if isinstance(result, list) else ()

    async def get_system_information(self) -> SystemInformation:
        """Get system information of the the backend."""
        auth_enabled = await self._get_auth_enabled()

        # Get backend info (version, product, hostname, ccu_type, is_ha_app)
        version = ""
        hostname = ""
        ccu_type = CCUType.UNKNOWN
        is_ha_app = False
        try:
            response = await self._post_script(script_name=RegaScript.GET_BACKEND_INFO)
            _LOGGER.debug("GET_SYSTEM_INFORMATION: Getting backend information")
            if json_result := response[_JsonKey.RESULT]:
                version = json_result.get(_JsonKey.VERSION, "")
                ccu_type = _determine_ccu_type(product=json_result.get(_JsonKey.PRODUCT, ""))
                hostname = json_result.get(_JsonKey.HOSTNAME, "")
                is_ha_app = json_result.get(_JsonKey.IS_HA_APP, False)
        except JSONDecodeError as jderr:
            _LOGGER.error(
                i18n.tr(
                    key="log.client.json_rpc.get_backend_info.failed",
                    reason=extract_exc_args(exc=jderr),
                )
            )

        return SystemInformation(
            auth_enabled=auth_enabled,
            available_interfaces=await self._list_interfaces(),
            https_redirect_enabled=await self._get_https_redirect_enabled(),
            serial=await self._get_serial(),
            version=version,
            hostname=hostname,
            ccu_type=ccu_type,
            is_ha_app=is_ha_app,
        )

    async def get_system_update_info(self) -> SystemUpdateData:
        """Get system update information from the backend."""
        try:
            response = await self._post_script(script_name=RegaScript.GET_SYSTEM_UPDATE_INFO)

            _LOGGER.debug("GET_SYSTEM_UPDATE_INFO: Getting system update info")
            if json_result := response[_JsonKey.RESULT]:
                return SystemUpdateData(
                    current_firmware=json_result.get(_JsonKey.CURRENT_FIRMWARE, ""),
                    available_firmware=json_result.get(_JsonKey.AVAILABLE_FIRMWARE, ""),
                    update_available=json_result.get(_JsonKey.UPDATE_AVAILABLE, False),
                    check_script_available=json_result.get(_JsonKey.CHECK_SCRIPT_AVAILABLE, False),
                )
        except JSONDecodeError as jderr:
            _LOGGER.error(
                i18n.tr(
                    key="log.client.json_rpc.get_system_update_info.decode_failed",
                    reason=extract_exc_args(exc=jderr),
                )
            )

        return SystemUpdateData(
            current_firmware="",
            available_firmware="",
            update_available=False,
        )

    async def get_system_variable(self, *, name: str) -> Any:
        """Get single system variable from the backend."""
        params = {_JsonKey.NAME: name}
        response = await self._post(
            method=_JsonRpcMethod.SYSVAR_GET_VALUE_BY_NAME,
            extra_params=params,
        )

        _LOGGER.debug("GET_SYSTEM_VARIABLE: Getting System variable")
        return response[_JsonKey.RESULT]

    async def get_value(self, *, interface: Interface, address: str, paramset_key: ParamsetKey, parameter: str) -> Any:
        """Get value from the backend."""
        value: Any = None
        params = {
            _JsonKey.INTERFACE: interface,
            _JsonKey.ADDRESS: address,
            _JsonKey.VALUE_KEY: parameter,
        }

        response = (
            await self._post(method=_JsonRpcMethod.INTERFACE_GET_MASTER_VALUE, extra_params=params)
            if paramset_key == ParamsetKey.MASTER
            else await self._post(method=_JsonRpcMethod.INTERFACE_GET_VALUE, extra_params=params)
        )

        _LOGGER.debug("GET_VALUE: Getting the value")
        if json_result := response[_JsonKey.RESULT]:
            value = json_result

        return value

    async def has_program_ids(self, *, ise_id: int) -> bool:
        """Return if a channel has program ids."""
        params = {_JsonKey.ID: ise_id}
        response = await self._post(
            method=_JsonRpcMethod.CHANNEL_HAS_PROGRAM_IDS,
            extra_params=params,
        )

        _LOGGER.debug("HAS_PROGRAM_IDS: Checking if channel has program ids")
        if json_result := response[_JsonKey.RESULT]:
            return bool(json_result)

        return False

    async def is_present(self, *, interface: Interface) -> bool:
        """Get value from the backend."""
        value: bool = False
        params = {_JsonKey.INTERFACE: interface}

        response = await self._post(method=_JsonRpcMethod.INTERFACE_IS_PRESENT, extra_params=params)

        _LOGGER.debug("IS_PRESENT: Getting the value")
        if json_result := response[_JsonKey.RESULT]:
            value = bool(json_result)

        return value

    async def is_service_available(self) -> bool:
        """
        Check if the JSON-RPC service is available.

        This method attempts a login to verify the service is ready.
        Useful after CCU restart to ensure the service is fully available
        before attempting other operations.

        Returns True if login succeeds, False otherwise.
        """
        try:
            return await self._login_or_renew()
        except BaseHomematicException:
            return False

    async def is_value_change_supported(self) -> bool:
        """
        Return True if the backend lists all ValueChange.* methods.

        An empty method list means the fetch failed (_get_supported_methods returns () on
        any error), not that the backend offers nothing: it is fetched again, and if it
        stays empty a ClientException is raised instead of answering False.
        """
        if not self._supported_methods:
            self._supported_methods = await self._get_supported_methods()
        if not self._supported_methods:
            raise ClientException(i18n.tr(key="exception.client.json_rpc.value_change.methods_unknown"))
        return all(method in self._supported_methods for method in _VALUE_CHANGE_METHODS)

    async def list_devices(self, *, interface: Interface) -> tuple[DeviceDescription, ...]:
        """List devices from the backend."""
        devices: tuple[DeviceDescription, ...] = ()
        _LOGGER.debug("LIST_DEVICES: Getting all available interfaces")
        params = {
            _JsonKey.INTERFACE: interface,
        }

        response = await self._post(
            method=_JsonRpcMethod.INTERFACE_LIST_DEVICES,
            extra_params=params,
        )

        if json_result := response[_JsonKey.RESULT]:
            devices = tuple(self._convert_device_description(json_data=data) for data in json_result)

        return devices

    async def logout(self) -> None:
        """Logout of the backend."""
        try:
            await self._looper.block_till_done()
            await self._do_logout(session_id=self._session_id)
        except BaseHomematicException:
            _LOGGER.debug("LOGOUT: logout failed")

    async def poll_value_changes(self, *, client_id: str, max_wait_ms: int) -> SysvarValueChanges:
        """Wait for value changes of a ValueChange client. Never runs twice at the same time."""
        async with self._value_change_poll_lock:
            result = await self._post_value_change(
                method=_JsonRpcMethod.VALUE_CHANGE_POLL,
                params={str(_JsonKey.CLIENT): client_id},
                http_timeout=max_wait_ms / 1000 + VALUE_CHANGE_POLL_TIMEOUT_MARGIN,
            )
        return _convert_value_changes(result=result)

    async def put_paramset(
        self,
        *,
        interface: Interface,
        address: str,
        paramset_key: ParamsetKey | str,
        values: list[dict[str, Any]],
    ) -> None:
        """Set paramset to the backend."""
        params = {
            _JsonKey.INTERFACE: interface,
            _JsonKey.ADDRESS: address,
            _JsonKey.PARAMSET_KEY: paramset_key,
            _JsonKey.SET: values,
        }

        response = await self._post(
            method=_JsonRpcMethod.INTERFACE_PUT_PARAMSET,
            extra_params=params,
        )

        _LOGGER.debug("PUT_PARAMSET: Putting the paramset")
        if json_result := response[_JsonKey.RESULT]:
            _LOGGER.debug(
                "PUT_PARAMSET: Result while putting the paramset: %s",
                str(json_result),
            )

    async def rename_channel(self, *, ise_id: int, new_name: str) -> bool:
        """
        Rename a channel on the CCU.

        Args:
            ise_id: The ReGa ID of the channel to rename.
            new_name: The new name for the channel.

        Returns:
            True if the channel was renamed successfully.

        """
        params = {
            _JsonKey.ID: ise_id,
            _JsonKey.NAME: new_name,
        }

        response = await self._post(method=_JsonRpcMethod.CHANNEL_SET_NAME, extra_params=params)
        _LOGGER.debug("RENAME_CHANNEL: Renaming channel with ise_id %s to %s", ise_id, new_name)

        return response.get(_JsonKey.RESULT) is True

    async def rename_device(self, *, ise_id: int, new_name: str) -> bool:
        """
        Rename a device on the CCU.

        Args:
            ise_id: The ReGa ID of the device to rename.
            new_name: The new name for the device.

        Returns:
            True if the device was renamed successfully.

        """
        params = {
            _JsonKey.ID: ise_id,
            _JsonKey.NAME: new_name,
        }

        response = await self._post(method=_JsonRpcMethod.DEVICE_SET_NAME, extra_params=params)
        _LOGGER.debug("RENAME_DEVICE: Renaming device with ise_id %s to %s", ise_id, new_name)

        return response.get(_JsonKey.RESULT) is True

    async def set_install_mode_hmip(
        self,
        *,
        interface: Interface,
        on: bool = True,
        time: int = 60,
        device_address: str | None = None,
    ) -> bool:
        """
        Set the install mode on the backend for HmIP-RF.

        Args:
            interface: The interface to set install mode for.
            on: Enable or disable install mode.
            time: Duration in seconds (default 60).
            device_address: Optional device SGTIN to limit pairing.

        Returns:
            True if successful.

        """
        params: dict[str, Any] = {
            _JsonKey.INTERFACE: interface,
            _JsonKey.ON: "true" if on else "false",
            _JsonKey.TIME: time,
            _JsonKey.INSTALL_MODE: "ALL",
            _JsonKey.ADDRESS: device_address or "",
            _JsonKey.KEY: "",
            _JsonKey.KEYMODE: "",
        }

        response = await self._post(method=_JsonRpcMethod.INTERFACE_SET_INSTALL_MODE_HMIP, extra_params=params)

        _LOGGER.debug("SET_INSTALL_MODE_HMIP: Setting install mode for HmIP-RF")
        return response[_JsonKey.RESULT] is not None

    async def set_link_info(
        self,
        *,
        interface: Interface,
        sender_address: str,
        receiver_address: str,
        name: str,
        description: str,
    ) -> bool:
        """Set link info (name and description) on the backend."""
        params = {
            _JsonKey.INTERFACE: interface,
            _JsonKey.SENDER_ADDRESS: sender_address,
            _JsonKey.RECEIVER_ADDRESS: receiver_address,
            _JsonKey.NAME: name,
            _JsonKey.DESCRIPTION: description,
        }
        response = await self._post(method=_JsonRpcMethod.INTERFACE_SET_LINK_INFO, extra_params=params)
        _LOGGER.debug("SET_LINK_INFO: Set link info for %s -> %s", sender_address, receiver_address)
        return response.get(_JsonKey.RESULT) is not None

    async def set_program_state(self, *, pid: str, state: bool) -> bool:
        """Set the program state on the backend."""
        params = {
            _JsonKey.ID: pid,
            _JsonKey.STATE: "1" if state else "0",
        }
        response = await self._post_script(script_name=RegaScript.SET_PROGRAM_STATE, extra_params=params)

        _LOGGER.debug("SET_PROGRAM_STATE: Setting program state: %s", state)
        if json_result := response[_JsonKey.RESULT]:
            _LOGGER.debug(
                "SET_PROGRAM_STATE: Result while setting program state: %s",
                str(json_result),
            )

        return True

    async def set_system_variable(self, *, legacy_name: str, value: Any) -> bool:
        """Set a system variable on the backend."""
        params = {_JsonKey.NAME: legacy_name, _JsonKey.VALUE: value}
        if isinstance(value, bool):
            params[_JsonKey.VALUE] = int(value)
            response = await self._post(method=_JsonRpcMethod.SYSVAR_SET_BOOL, extra_params=params)
        elif isinstance(value, str):
            if (clean_text := cleanup_text_from_html_tags(text=value)) != value:
                params[_JsonKey.VALUE] = clean_text
                _LOGGER.error(
                    i18n.tr(
                        key="log.client.json_rpc.set_system_variable.value_contains_html",
                        name=legacy_name,
                    )
                )
            response = await self._post_script(script_name=RegaScript.SET_SYSTEM_VARIABLE, extra_params=params)
        else:
            response = await self._post(method=_JsonRpcMethod.SYSVAR_SET_FLOAT, extra_params=params)

        _LOGGER.debug("SET_SYSTEM_VARIABLE: Setting System variable")
        if json_result := response[_JsonKey.RESULT]:
            _LOGGER.debug(
                "SET_SYSTEM_VARIABLE: Result while setting variable: %s",
                str(json_result),
            )

        return True

    async def set_value(
        self, *, interface: Interface, address: str, parameter: str, value_type: str, value: Any
    ) -> None:
        """Set value to the backend."""
        params = {
            _JsonKey.INTERFACE: interface,
            _JsonKey.ADDRESS: address,
            _JsonKey.VALUE_KEY: parameter,
            _JsonKey.TYPE: value_type,
            _JsonKey.VALUE: value,
        }

        response = await self._post(
            method=_JsonRpcMethod.INTERFACE_SET_VALUE,
            extra_params=params,
        )

        _LOGGER.debug("SET_VALUE: Setting the value")
        if json_result := response[_JsonKey.RESULT]:
            _LOGGER.debug(
                "SET_VALUE: Result while setting the value: %s",
                str(json_result),
            )

    async def stop(self) -> None:
        """Stop the json rpc client."""
        if self._is_internal_session:
            await self._client_session.close()

    async def subscribe_value_changes(self, *, max_wait_ms: int, min_wait_ms: int) -> str:
        """Register a ValueChange client for the values of all system variables and return its id."""
        result = await self._post_value_change(
            method=_JsonRpcMethod.VALUE_CHANGE_SUBSCRIBE,
            params={str(_JsonKey.MAX_WAIT): max_wait_ms, str(_JsonKey.MIN_WAIT): min_wait_ms},
            http_timeout=TIMEOUT,
        )
        try:
            return str(result[_JsonKey.CLIENT])
        except (KeyError, TypeError) as exc:
            raise ClientException(exc) from exc

    async def suppress_service_message(
        self,
        *,
        interface: Interface,
        channel_address: str,
        parameter_id: str = "",
        suppress: bool = True,
    ) -> bool:
        """Suppress or unsuppress a service message for a channel."""
        params = {
            _JsonKey.INTERFACE: interface,
            _JsonKey.CHANNEL_ADDRESS: channel_address,
            _JsonKey.PARAMETER_ID: parameter_id,
            _JsonKey.SUPPRESS: suppress,
        }
        response = await self._post(
            method=_JsonRpcMethod.INTERFACE_SUPPRESS_SERVICE_MESSAGES,
            extra_params=params,
        )
        _LOGGER.debug(
            "SUPPRESS_SERVICE_MESSAGE: %s message '%s' for %s",
            "Suppressed" if suppress else "Unsuppressed",
            parameter_id or "all",
            channel_address,
        )
        return response.get(_JsonKey.RESULT) is not None

    async def trigger_firmware_update(self) -> bool:
        """
        Trigger unattended firmware update.

        Only supported on OpenCCU (uses checkFirmwareUpdate.sh).
        The script runs with nohup in the background and will download the update
        and reboot to apply. Use create_backup_and_download() before this method
        to create a backup.

        Returns:
            True if update was successfully triggered, False otherwise.

        """
        try:
            response = await self._post_script(script_name=RegaScript.TRIGGER_FIRMWARE_UPDATE)

            _LOGGER.debug("TRIGGER_FIRMWARE_UPDATE: Triggering firmware update")
            if json_result := response[_JsonKey.RESULT]:
                success = bool(json_result.get(_JsonKey.SUCCESS, False))
                message = json_result.get(_JsonKey.MESSAGE, "")

                if success:
                    _LOGGER.info(
                        i18n.tr(
                            key="log.client.json_rpc.trigger_firmware_update.success",
                            message=message,
                        )
                    )
                else:
                    _LOGGER.warning(
                        i18n.tr(
                            key="log.client.json_rpc.trigger_firmware_update.not_triggered",
                            message=message,
                        )
                    )
                return success
        except JSONDecodeError as jderr:
            _LOGGER.error(
                i18n.tr(
                    key="log.client.json_rpc.trigger_firmware_update.failed",
                    reason=extract_exc_args(exc=jderr),
                )
            )

        return False

    async def unsubscribe_value_changes(self, *, client_id: str) -> bool:
        """Unregister a ValueChange client."""
        result = await self._post_value_change(
            method=_JsonRpcMethod.VALUE_CHANGE_UNSUBSCRIBE,
            params={str(_JsonKey.CLIENT): client_id},
            http_timeout=TIMEOUT,
        )
        return result is True

    async def _check_supported_methods(self) -> bool:
        """Check, if all required api methods are supported by the backend."""
        if self._supported_methods is None:
            self._supported_methods = await self._get_supported_methods()
        if unsupported_methods := tuple(
            method
            for method in _JsonRpcMethod
            if method not in _VALUE_CHANGE_METHODS and method not in self._supported_methods
        ):
            _LOGGER.warning(  # i18n-log: ignore
                "CHECK_SUPPORTED_METHODS: methods not supported by the backend: %s",
                ", ".join(unsupported_methods),
            )
            return False
        return True

    async def _do_login(self) -> str | None:
        """Login to the backend and return session with rate limiting."""
        if not self._has_credentials:
            _LOGGER.error(i18n.tr(key="log.client.json_rpc.do_login.no_credentials"))
            return None

        # Apply rate limiting if we've had recent failed attempts
        if (
            self._failed_login_attempts > 0
            and self._last_failed_login
            and 0 <= (elapsed := (datetime.now() - self._last_failed_login).total_seconds()) < self._current_backoff
        ):
            wait_time = self._current_backoff - elapsed
            _LOGGER.warning(
                i18n.tr(
                    key="log.client.json_rpc.do_login.rate_limited",
                    attempts=self._failed_login_attempts,
                    wait_time=wait_time,
                )
            )
            await asyncio.sleep(wait_time)

        session_id: str | None = None

        params = {
            _JsonKey.USERNAME: self._username,
            _JsonKey.PASSWORD: self._password,
        }
        method = _JsonRpcMethod.SESSION_LOGIN
        try:
            response = await self._do_post(
                session_id=False,
                method=method,
                extra_params=params,
                use_default_params=False,
            )
        except AuthFailure, LoginRefused:
            self._register_failed_login()
            raise

        if result := response[_JsonKey.RESULT]:
            session_id = result
            # Reset rate limiting on successful login
            self._failed_login_attempts = 0
            self._current_backoff = LOGIN_INITIAL_BACKOFF_SECONDS
            self._last_failed_login = None
        else:
            self._register_failed_login()

        _LOGGER.debug("DO_LOGIN: method: %s [%s]", method, "session opened" if session_id else "no session")

        return session_id

    async def _do_logout(self, *, session_id: str | None) -> None:
        """Logout of the backend."""
        if not session_id:
            _LOGGER.debug("DO_LOGOUT: Not logged in. Not logging out.")
            return

        method = _JsonRpcMethod.SESSION_LOGOUT
        params = {_JsonKey.SESSION_ID: session_id}
        try:
            await self._do_post(
                session_id=session_id,
                method=method,
                extra_params=params,
            )
            _LOGGER.debug("DO_LOGOUT: method: %s", method)
        finally:
            self._session_id = None
            self._abandoned_session_id = None

    async def _do_post(  # noqa: C901 - JSON-RPC boundary translates 6 distinct exception types (homematic, cert, connector, OS, generic) with bespoke logging and circuit-breaker handling per type
        self,
        *,
        session_id: bool | str,
        method: _JsonRpcMethod,
        extra_params: Mapping[Any, Any] | None = None,
        use_default_params: bool = True,
        read_only_script: bool = False,
    ) -> dict[str, Any] | Any:
        """Reusable JSON-RPC POST function."""
        if not self._client_session:
            raise ClientException(i18n.tr(key="exception.client.json_post.no_session"))
        if not self._has_credentials:
            raise ClientException(i18n.tr(key="exception.client.json_post.no_credentials"))
        if self._supported_methods and method not in self._supported_methods:
            raise UnsupportedException(i18n.tr(key="exception.client.json_post.method_unsupported", method=method))

        # Check circuit breaker state (allow session management methods and critical commands through)
        is_critical = is_critical_call()
        if method not in _CIRCUIT_BREAKER_BYPASS_METHODS and not self._circuit_breaker.is_available and not is_critical:
            self._circuit_breaker.record_rejection()
            raise CircuitBreakerOpenException(i18n.tr(key="exception.client.json_rpc.circuit_open", url=self._url))

        params = _get_params(session_id=session_id, extra_params=extra_params, use_default_params=use_default_params)

        try:
            payload = compat.dumps(obj={"method": method, "params": params, "jsonrpc": "1.1", "id": 0})

            headers = {
                "Content-Type": "application/json",
                "Content-Length": str(len(payload)),
            }

            post_call = partial(
                self._client_session.post,
                data=payload,
                headers=headers,
                timeout=ClientTimeout(total=TIMEOUT),
                ssl=self._tls_context,
                allow_redirects=False,
            )
            # Limit all JSON-RPC requests to prevent CCU session overload
            async with self._http_session_semaphore:
                send = partial(
                    self._send_post,
                    method=method,
                    retry_on_disconnect=read_only_script or method in _RETRY_ON_DISCONNECT_METHODS,
                )
                url = self._request_url
                response = await send(post_call=partial(post_call, url=url))
                if response is not None and self._switch_to_https(source=url, response=response):
                    response.release()
                    response = await send(post_call=partial(post_call, url=self._request_url))
                if response is None:
                    raise ClientException(i18n.tr(key="exception.client.json_post.no_response"))

            if 300 <= response.status < 400:
                response.release()
                raise ClientException(i18n.tr(key="exception.client.json_post.redirect", status=response.status))

            if response.status == 200:
                json_response = await asyncio.shield(self._get_json_reponse(response=response))
                self._record_session(method=method, params=params, response=json_response)
                if error := json_response[_JsonKey.ERROR]:
                    # Map JSON-RPC error to actionable exception with context
                    ctx = RpcContext(protocol="json-rpc", method=str(method), host=self._url)
                    exc = map_jsonrpc_error(error=error, ctx=ctx)
                    # For session management methods (login, renew), use DEBUG level
                    # as these may fail during CCU restart polling and are expected
                    # For other methods, use WARNING level
                    level = logging.DEBUG if method in _CIRCUIT_BREAKER_BYPASS_METHODS else logging.WARNING
                    log_boundary_error(
                        logger=_LOGGER,
                        boundary="json-rpc",
                        action=str(method),
                        err=exc,
                        level=level,
                        log_context=self.log_context,
                    )
                    _LOGGER.debug("POST: %s", exc)
                    # Record incident only for non-session methods
                    if method not in _CIRCUIT_BREAKER_BYPASS_METHODS:
                        self._record_rpc_error_incident(
                            method=str(method),
                            error_type="JSONRPCError",
                            error_message=str(error.get("message", "")),
                        )
                    raise exc

                self._connection_state.remove_issue(issuer=self, iid=self._url)
                self._circuit_breaker.record_success(probe=is_critical)
                return json_response

            message = i18n.tr(key="exception.client.json_post.http_status", status=response.status)
            json_response = await asyncio.shield(self._get_json_reponse(response=response))
            if error := json_response[_JsonKey.ERROR]:
                ctx = RpcContext(protocol="json-rpc", method=str(method), host=self._url)
                exc = map_jsonrpc_error(error=error, ctx=ctx)
                # Use DEBUG level for session management methods during CCU restart polling
                level = logging.DEBUG if method in _CIRCUIT_BREAKER_BYPASS_METHODS else logging.WARNING
                log_boundary_error(
                    logger=_LOGGER,
                    boundary="json-rpc",
                    action=str(method),
                    err=exc,
                    level=level,
                    log_context=dict(self.log_context) | {"status": response.status},
                )
                # Record incident only for non-session methods
                if method not in _CIRCUIT_BREAKER_BYPASS_METHODS:
                    self._record_rpc_error_incident(
                        method=str(method),
                        error_type="HTTPError",
                        error_message=f"HTTP {response.status}: {error.get('message', '')}",
                    )
                raise exc
            raise ClientException(message)
        except BaseHomematicException as bhe:
            self._record_session(method=method, params=params, exc=bhe)
            if method in _CIRCUIT_BREAKER_BYPASS_METHODS:
                self.clear_session()
            # Note: Don't log here - the exception was already logged at its source
            # (either by map_jsonrpc_error handler above or by the caller)
            raise

        except ClientConnectorCertificateError as cccerr:
            self._mark_session_unverified()
            self._circuit_breaker.record_failure()
            message = f"ClientConnectorCertificateError[{cccerr}]"
            if self._tls is False and cccerr.ssl is True:
                message = (
                    f"{message}. Possible reason: 'Automatic forwarding to HTTPS' is enabled in the backend, "
                    f"but this integration is not configured to use TLS"
                )
            # Log ERROR only on first occurrence, DEBUG for subsequent failures
            level = logging.ERROR if self._connection_state.add_issue(issuer=self, iid=self._url) else logging.DEBUG
            log_boundary_error(
                logger=_LOGGER,
                boundary="json-rpc",
                action=str(method),
                err=cccerr,
                level=level,
                log_context=self.log_context,
            )
            self._record_rpc_error_incident(
                method=str(method),
                error_type="ClientConnectorCertificateError",
                error_message=message,
            )
            raise ClientException(
                i18n.tr(key="exception.client.json_post.connector_certificate_error", reason=message)
            ) from cccerr
        except ClientConnectorError as cceerr:
            self._mark_session_unverified()
            # Start at the configured address again, in case HTTPS was switched off in the backend.
            self._https_url = None
            self._circuit_breaker.record_failure()
            message = f"ClientConnectorError[{cceerr}]"
            # Log ERROR only on first occurrence, DEBUG for subsequent failures
            level = logging.ERROR if self._connection_state.add_issue(issuer=self, iid=self._url) else logging.DEBUG
            log_boundary_error(
                logger=_LOGGER,
                boundary="json-rpc",
                action=str(method),
                err=cceerr,
                level=level,
                log_context=self.log_context,
            )
            self._record_rpc_error_incident(
                method=str(method),
                error_type="ClientConnectorError",
                error_message=message,
            )
            raise ClientException(i18n.tr(key="exception.client.json_post.connector_error", reason=message)) from cceerr
        except (ClientError, OSError) as err:
            self._mark_session_unverified()
            self._circuit_breaker.record_failure()
            # Log ERROR only on first occurrence, DEBUG for subsequent failures
            level = logging.ERROR if self._connection_state.add_issue(issuer=self, iid=self._url) else logging.DEBUG
            log_boundary_error(
                logger=_LOGGER,
                boundary="json-rpc",
                action=str(method),
                err=err,
                level=level,
                log_context=self.log_context,
            )
            self._record_rpc_error_incident(
                method=str(method),
                error_type=type(err).__name__,
                error_message=str(err),
            )
            raise NoConnectionException(err) from err
        except (TypeError, Exception) as exc:
            if method in _CIRCUIT_BREAKER_BYPASS_METHODS:
                self.clear_session()
            else:
                # The answer says nothing about the session: keep it, so that it can be logged out.
                self._mark_session_unverified()
            log_boundary_error(
                logger=_LOGGER,
                boundary="json-rpc",
                action=str(method),
                err=exc,
                level=logging.ERROR,
                log_context=self.log_context,
            )
            self._record_rpc_error_incident(
                method=str(method),
                error_type=type(exc).__name__,
                error_message=str(exc),
            )
            raise ClientException(exc) from exc

    async def _do_renew_login(self, *, session_id: str) -> str | None:
        """Renew JSON-RPC session or perform login."""
        if self._has_session_recently_refreshed:
            return session_id
        method = _JsonRpcMethod.SESSION_RENEW
        try:
            response = await self._do_post(
                session_id=session_id,
                method=method,
                extra_params={_JsonKey.SESSION_ID: session_id},
            )
            if response[_JsonKey.RESULT] is True:
                self._last_session_id_refresh = datetime.now()
                _LOGGER.debug("DO_RENEW_LOGIN: method: %s", method)
                return session_id
        except AuthFailure:
            # Session is invalid (e.g., after CCU restart)
            # Try to logout old session before creating new one to prevent session leaks
            _LOGGER.debug("DO_RENEW_LOGIN: Session expired, attempting logout before fresh login")
            try:
                await self._do_logout(session_id=session_id)
            except BaseHomematicException:
                # Logout may fail if CCU was restarted, but that's okay
                # The CCU will eventually clean up expired sessions
                _LOGGER.debug("DO_RENEW_LOGIN: Logout of expired session failed (expected after CCU restart)")

        return await self._do_login()

    async def _get_auth_enabled(self) -> bool:
        """
        Get the auth_enabled flag of the backend.

        Note:
            If CCU.getAuthEnabled fails with AuthFailure (e.g., "access denied (ADMIN needed)"),
            we assume auth is enabled. This error indicates that the user doesn't have ADMIN
            rights, which itself proves that authentication is enabled on the CCU.

        """
        _LOGGER.debug("GET_AUTH_ENABLED: Getting the flag auth_enabled")
        try:
            response = await self._post(method=_JsonRpcMethod.CCU_GET_AUTH_ENABLED)
            if (json_result := response[_JsonKey.RESULT]) is not None:
                return bool(json_result)
        except AuthFailure, InternalBackendException:
            # AuthFailure: "access denied (ADMIN needed)" means auth is enabled
            # InternalBackendException: Backend error, assume auth is enabled to be safe
            return True

        return True

    async def _get_https_redirect_enabled(self) -> bool | None:
        """Get the auth_enabled flag of the backend."""
        _LOGGER.debug("GET_HTTPS_REDIRECT_ENABLED: Getting the flag https_redirect_enabled")

        response = await self._post(method=_JsonRpcMethod.CCU_GET_HTTPS_REDIRECT_ENABLED)
        if (json_result := response[_JsonKey.RESULT]) is not None:
            return bool(json_result)
        return None

    async def _get_json_reponse(self, *, response: ClientResponse) -> dict[str, Any] | Any:
        """Return the json object from response."""
        body = await _read_body(response=response, limit=MAX_JSON_RESPONSE_SIZE)
        if not _JSON_CONTENT_TYPE_PATTERN.match(response.content_type):
            raise ContentTypeError(
                response.request_info,
                response.history,
                status=response.status,
                message=f"Attempt to decode JSON with unexpected mimetype: {response.content_type}",
                headers=response.headers,
            )
        if not (data := body.strip()):
            return None
        # Workaround for bug in CCU: device names may contain unescaped control characters
        return _loads_with_repair(data=data.decode(encoding=UTF_8))

    async def _get_program_details(self) -> _ProgramDetails:
        """Get all program descriptions and the ids of editor copies from the backend via script."""
        descriptions: dict[str, str] = {}
        copy_ids: set[str] = set()
        try:
            response = await self._post_script(script_name=RegaScript.GET_PROGRAM_DESCRIPTIONS)

            _LOGGER.debug("GET_PROGRAM_DESCRIPTIONS: Getting program descriptions")
            if json_result := response[_JsonKey.RESULT]:
                for data in json_result:
                    descriptions[data[_JsonKey.ID]] = cleanup_text_from_html_tags(
                        text=unquote(string=data[_JsonKey.DESCRIPTION], encoding=ISO_8859_1)
                    )
                    if data.get(_JsonKey.IS_COPY) is True:
                        copy_ids.add(data[_JsonKey.ID])
        except JSONDecodeError as jderr:
            _LOGGER.error(
                i18n.tr(
                    key="log.client.json_rpc.get_program_descriptions.decode_failed",
                    reason=extract_exc_args(exc=jderr),
                )
            )
        return _ProgramDetails(descriptions=descriptions, copy_ids=frozenset(copy_ids))

    async def _get_script(self, *, script_name: RegaScript) -> str | None:
        """Return a script from the script cache. Load if required."""
        if script_name in self._script_cache:
            return self._script_cache[script_name]

        def _load_script(script_name: RegaScript) -> str | None:
            """Load script from file system."""
            script_file = Path(__file__).resolve().parent / REGA_SCRIPT_PATH / script_name.value
            try:
                if script := script_file.read_text(encoding=UTF_8):
                    self._script_cache[script_name] = script
                    return script
            except FileNotFoundError:
                return None
            return None

        return await self._looper.async_add_executor_job(_load_script, script_name, name=f"load_script-{script_name}")

    async def _get_serial(self) -> str | None:
        """Get the serial of the backend."""
        _LOGGER.debug("GET_SERIAL: Getting the backend serial")
        try:
            response = await self._post_script(script_name=RegaScript.GET_SERIAL)

            if json_result := response[_JsonKey.RESULT]:
                # The backend may return a JSON string which needs to be decoded first
                # or an already-parsed dict. Support both.
                if isinstance(json_result, str):
                    try:
                        json_result = _loads_with_repair(data=json_result)
                    except JSONDecodeError:
                        # Fall back to plain string handling; return last 10 chars
                        serial_exc = str(json_result)
                        return serial_exc[-10:] if len(serial_exc) > 10 else serial_exc
                serial: str = str(json_result.get(_JsonKey.SERIAL) if isinstance(json_result, dict) else json_result)
                if len(serial) > 10:
                    serial = serial[-10:]
                return serial
        except JSONDecodeError as jderr:
            raise ClientException(jderr) from jderr
        return None

    async def _get_supported_methods(self) -> tuple[str, ...]:
        """Get the supported methods of the backend."""
        supported_methods: tuple[str, ...] = ()

        try:
            await self._login_or_renew()
            if not (session_id := self._session_id):
                raise ClientException(i18n.tr(key="exception.client.json_post.login_failed"))

            response = await self._do_post(
                session_id=session_id,
                method=_JsonRpcMethod.SYSTEM_LIST_METHODS,
            )

            _LOGGER.debug("GET_SUPPORTED_METHODS: Getting the supported methods")
            if json_result := response[_JsonKey.RESULT]:
                supported_methods = tuple(method_description[_JsonKey.NAME] for method_description in json_result)
        except BaseHomematicException:
            return ()

        return supported_methods

    async def _get_system_variable_descriptions(self) -> Mapping[str, str]:
        """Get all system variable descriptions from the backend via script."""
        descriptions: dict[str, str] = {}
        try:
            response = await self._post_script(script_name=RegaScript.GET_SYSTEM_VARIABLE_DESCRIPTIONS)

            _LOGGER.debug("GET_SYSTEM_VARIABLE_DESCRIPTIONS: Getting system variable descriptions")
            if json_result := response[_JsonKey.RESULT]:
                for data in json_result:
                    descriptions[data[_JsonKey.ID]] = cleanup_text_from_html_tags(
                        text=unquote(string=data[_JsonKey.DESCRIPTION], encoding=ISO_8859_1)
                    )
        except JSONDecodeError as jderr:
            _LOGGER.error(
                i18n.tr(
                    key="log.client.json_rpc.get_system_variable_descriptions.decode_failed",
                    reason=extract_exc_args(exc=jderr),
                )
            )
        return descriptions

    async def _list_interfaces(self) -> tuple[str, ...]:
        """List all available interfaces from the backend."""
        _LOGGER.debug("LIST_INTERFACES: Getting all available interfaces")

        response = await self._post(
            method=_JsonRpcMethod.INTERFACE_LIST_INTERFACES,
        )

        if json_result := response[_JsonKey.RESULT]:
            return tuple(interface[_JsonKey.NAME] for interface in json_result)
        return ()

    async def _login_or_renew(self) -> bool:
        """Renew JSON-RPC session or perform login."""
        # Fast path: a valid, recently refreshed session needs neither network nor lock.
        if self.is_activated and self._has_session_recently_refreshed:
            return True
        # Serialize login/renew so a burst of concurrent callers at cold start does not
        # race into multiple parallel Session.login calls, which would create several CCU
        # sessions at once and trip the CCU's "too many sessions" limit.
        async with self._session_lock:
            # Re-check under the lock: another coroutine may have logged in or renewed
            # the session while we were waiting for it.
            if self.is_activated and self._has_session_recently_refreshed:
                return True
            if not self.is_activated:
                await self._logout_abandoned_session()
                self._session_id = await self._do_login()
                self._last_session_id_refresh = datetime.now()
                return self._session_id is not None
            if self._session_id:
                self._session_id = await self._do_renew_login(session_id=self._session_id)
            return self._session_id is not None

    async def _logout_abandoned_session(self) -> None:
        """Close a session that was dropped without a logout, as far as the backend still knows it."""
        if not (session_id := self._abandoned_session_id):
            return
        try:
            await self._do_logout(session_id=session_id)
        except NoConnectionException:
            # The login would fail the same way: do not wait for a second timeout, try again later.
            self._abandoned_session_id = session_id
            raise
        except BaseHomematicException:
            _LOGGER.debug("LOGOUT_ABANDONED_SESSION: logout failed")

    def _mark_session_unverified(self) -> None:
        """
        Force the next request to renew the session before using it.

        A transport error says nothing about the session on the backend, so the
        session id is kept: dropping it would leave the session open on the CCU,
        because logout() only logs out a known id, and repeated failures then end
        in "too many sessions". A session that is no longer valid is handled by
        the renew path: _do_renew_login logs out and logs in again on AuthFailure.
        """
        self._last_session_id_refresh = None

    async def _post(
        self,
        *,
        method: _JsonRpcMethod,
        extra_params: Mapping[Any, Any] | None = None,
        use_default_params: bool = True,
        keep_session: bool = True,
    ) -> dict[str, Any] | Any:
        """Reusable JSON-RPC POST function."""
        if keep_session:
            await self._login_or_renew()
            session_id = self._session_id
        else:
            session_id = await self._do_login()

        if not session_id:
            raise ClientException(i18n.tr(key="exception.client.json_post.login_failed"))

        if self._supported_methods is None:
            await self._check_supported_methods()

        response = await self._do_post(
            session_id=session_id,
            method=method,
            extra_params=extra_params,
            use_default_params=use_default_params,
        )

        if extra_params:
            _LOGGER.debug("POST method: %s [%s]", method, _get_loggable_params(params=extra_params))
        else:
            _LOGGER.debug("POST method: %s", method)

        if not keep_session:
            await self._do_logout(session_id=session_id)

        return response

    async def _post_script(
        self,
        *,
        script_name: RegaScript,
        extra_params: dict[_JsonKey, Any] | None = None,
        keep_session: bool = True,
    ) -> dict[str, Any] | Any:
        """Reusable JSON-RPC POST_SCRIPT function."""
        # Load and validate script first to avoid any network when script is missing
        if (script := await self._get_script(script_name=script_name)) is None:
            raise ClientException(i18n.tr(key="exception.client.script.missing", script=script_name))
        script = _fill_script(script_name=script_name, script=script, params=extra_params)

        # Prepare session only after we know we have a script to run
        if keep_session:
            await self._login_or_renew()
            session_id = self._session_id
        else:
            session_id = await self._do_login()

        if not session_id:
            raise ClientException(i18n.tr(key="exception.client.json_post.login_failed"))

        if self._supported_methods is None:
            await self._check_supported_methods()

        method = _JsonRpcMethod.REGA_RUN_SCRIPT
        response = await self._do_post(
            session_id=session_id,
            method=method,
            extra_params={_JsonKey.SCRIPT: script},
            read_only_script=script_name in _RETRY_ON_DISCONNECT_SCRIPTS,
        )

        _LOGGER.debug("POST_SCRIPT: method: %s [%s]", method, script_name)

        try:
            if not response[_JsonKey.ERROR] and (resp := response[_JsonKey.RESULT]) and isinstance(resp, str):
                # ReGa scripts may return JSON with unescaped control characters in device names/values
                # (same workaround as in _get_json_reponse)
                try:
                    response[_JsonKey.RESULT] = _loads_with_repair(data=resp)
                except JSONDecodeError as jderr:
                    # The position in the error refers to the repaired data
                    _log_json_parse_error_context(
                        data=_sanitize_json_control_chars(data=resp), script_name=script_name, error=jderr
                    )
                    raise
        finally:
            if not keep_session:
                await self._do_logout(session_id=session_id)

        return response

    async def _post_value_change(
        self, *, method: _JsonRpcMethod, params: Mapping[str, Any], http_timeout: float
    ) -> Any:
        """
        Send a ValueChange.* request and return its result.

        Separate from _do_post on purpose: no request semaphore (a waiting poll must not
        take a slot), no shield (a cancelled poll closes its connection), no retry, an own
        timeout, typed params, no circuit breaker accounting, no incident, no session
        recording, and the error code is kept.
        """
        if not await self.is_value_change_supported():
            raise UnsupportedException(i18n.tr(key="exception.client.json_post.method_unsupported", method=method))
        if not self._circuit_breaker.is_available:
            raise CircuitBreakerOpenException(i18n.tr(key="exception.client.json_rpc.circuit_open", url=self._url))
        await self._login_or_renew()
        if not (session_id := self._session_id):
            raise ClientException(i18n.tr(key="exception.client.json_post.login_failed"))
        payload = compat.dumps(
            obj={
                "method": method,
                "params": {str(_JsonKey.SESSION_ID): session_id, **params},
                "jsonrpc": "1.1",
                "id": 0,
            }
        )
        post_call = partial(
            self._client_session.post,
            data=payload,
            headers={"Content-Type": "application/json", "Content-Length": str(len(payload))},
            timeout=ClientTimeout(total=http_timeout),
            ssl=self._tls_context,
            allow_redirects=False,
        )
        try:
            url = self._request_url
            response = await post_call(url=url)
            if self._switch_to_https(source=url, response=response):
                response.release()
                response = await post_call(url=self._request_url)
            async with response:
                if 300 <= response.status < 400:
                    raise ClientException(i18n.tr(key="exception.client.json_post.redirect", status=response.status))
                if response.status != 200:
                    raise ClientException(i18n.tr(key="exception.client.json_post.http_status", status=response.status))
                json_response = await self._get_json_reponse(response=response)
        except (ClientError, OSError) as err:  # a timeout is an OSError
            self._mark_session_unverified()
            raise NoConnectionException(err) from err
        except (compat.JSONDecodeError, ValueError) as err:
            raise ClientException(
                i18n.tr(key="exception.client.json_rpc.value_change.malformed", method=method)
            ) from err
        _LOGGER.debug("POST_VALUE_CHANGE: %s answered", method)
        # a malformed answer must surface as a ClientException, never as a TypeError/KeyError/AttributeError
        if not isinstance(json_response, dict) or _JsonKey.ERROR not in json_response:
            raise ClientException(i18n.tr(key="exception.client.json_rpc.value_change.malformed", method=method))
        if error := json_response[_JsonKey.ERROR]:
            if not isinstance(error, dict) or not isinstance(code := error.get("code", 0), int):
                raise ClientException(i18n.tr(key="exception.client.json_rpc.value_change.malformed", method=method))
            message = limit_log_text(text=str(error.get(_JsonKey.MESSAGE, "")))
            if code not in (404, 406, 409):
                # anything else may be a dead session: renew before the next request
                self._mark_session_unverified()
            if message.startswith("access denied") or code in (401, -32001):
                raise AuthFailure(message)
            raise ValueChangeException(
                i18n.tr(key="exception.client.json_rpc.value_change.error", method=method, code=code, message=message),
                code=code,
            )
        return json_response.get(_JsonKey.RESULT)

    def _record_rpc_error_incident(
        self,
        *,
        method: str,
        error_type: str,
        error_message: str,
        is_expected: bool = False,
    ) -> None:
        """
        Record an RPC_ERROR incident for diagnostics.

        Args:
            method: RPC method that failed.
            error_type: Type of error (e.g., JSONRPCError, HTTPError).
            error_message: Error message from the exception.
            is_expected: If True, use WARNING severity instead of ERROR.
                Expected errors are common during data loading and should
                not clutter logs.

        """
        if (incident_recorder := self._incident_recorder) is None:
            return

        # Sanitize error message to remove sensitive information
        sanitized_message = sanitize_error_message(message=error_message)

        interface_id = _INCIDENT_SOURCE

        # Use WARNING for expected errors to reduce log noise
        severity = IncidentSeverity.WARNING if is_expected else IncidentSeverity.ERROR

        context = {
            "protocol": "json-rpc",
            "method": method,
            "error_type": error_type,
            "error_message": sanitized_message,
            "tls_enabled": self._tls,
        }

        async def _record() -> None:
            try:
                await incident_recorder.record_incident(
                    incident_type=IncidentType.RPC_ERROR,
                    severity=severity,
                    message=f"RPC error on {interface_id}: {error_type} during {method}",
                    interface_id=interface_id,
                    context=context,
                )
            except Exception as err:  # noqa: BLE001 - incident recording must never fail RPC error handling  # pragma: no cover
                _LOGGER.debug(
                    "JSON_RPC: Failed to record RPC error incident for %s: %s",
                    interface_id,
                    err,
                )

        # Schedule the async recording via looper
        self._looper.create_task(
            target=_record(),
            name=f"record_rpc_error_incident_{interface_id}",
        )

    def _record_session(
        self,
        *,
        method: str,
        params: Mapping[str, Any],
        response: dict[str, Any] | None = None,
        exc: Exception | None = None,
    ) -> bool:
        """
        Record the session.

        The session id is replaced by the same constant in the answer of the login and in the params
        of all calls. A player that answers the login from a recording hands out the recorded id, so
        the following calls find their entries, in recordings with the constant and in older ones.
        """
        params = dict(params)
        if method == _JsonRpcMethod.SESSION_LOGIN:
            for key in (_JsonKey.USERNAME, _JsonKey.PASSWORD):
                if params.get(key):
                    params[key] = _MASKED
            if isinstance(response, dict) and response.get(_JsonKey.RESULT):
                response = {**response, _JsonKey.RESULT: _MASKED}
        if params.get(_JsonKey.SESSION_ID):
            params[_JsonKey.SESSION_ID] = _MASKED

        if script := params.get(_JsonKey.SCRIPT):
            params[_JsonKey.SCRIPT] = cleanup_script_for_session_recorder(script=script)

        if self._session_recorder and self._session_recorder.active:
            self._session_recorder.add_json_rpc_session(
                method=method, params=params, response=response, session_exc=exc
            )
            return True
        return False

    def _register_failed_login(self) -> None:
        """Count a login the backend refused; the next one waits longer."""
        self._failed_login_attempts += 1
        self._last_failed_login = datetime.now()
        # Apply exponential backoff up to max
        self._current_backoff = min(
            self._current_backoff * LOGIN_BACKOFF_MULTIPLIER,
            LOGIN_MAX_BACKOFF_SECONDS,
        )
        if self._failed_login_attempts >= LOGIN_MAX_FAILED_ATTEMPTS:
            _LOGGER.error(
                i18n.tr(
                    key="log.client.json_rpc.do_login.max_attempts_reached",
                    max_attempts=LOGIN_MAX_FAILED_ATTEMPTS,
                )
            )

    async def _send_post(
        self,
        *,
        post_call: Callable[[], Awaitable[ClientResponse | None]],
        method: _JsonRpcMethod,
        retry_on_disconnect: bool,
    ) -> ClientResponse | None:
        """
        Send the request, once more if a read-only request lost its connection.

        The second attempt covers a keep-alive connection the server closed while it sat in
        the pool. A failed connect is not retried: ClientConnectorError subclasses
        ClientOSError, but there the request never left this host.
        """
        try:
            return await asyncio.shield(post_call())
        except ClientConnectorError:
            raise
        except (ServerDisconnectedError, ClientOSError) as err:
            if not retry_on_disconnect:
                raise
            _LOGGER.debug("POST: %s lost the connection (%s), sending it once more", method, err)
        return await asyncio.shield(post_call())

    def _switch_to_https(self, *, source: str, response: ClientResponse) -> bool:
        """
        Use HTTPS from now on if the backend redirects to it, and return if it does.

        The certificate is not checked then, because TLS is off in the configuration.
        """
        if (https_url := _get_https_redirect(source=source, response=response)) is None:
            return False
        self._https_url = https_url
        if not self._https_redirect_reported:
            self._https_redirect_reported = True
            _LOGGER.warning(i18n.tr(key="log.client.json_rpc.https_redirect", url=self._url))
        return True


def _get_https_redirect(*, source: str, response: ClientResponse) -> str | None:
    """
    Return the target of a redirect that only changes the scheme from HTTP to HTTPS.

    The CCU sends it if its HTTPS redirect is switched on. The method and the body are kept with the
    status 307 and 308 only. The target must have the same host and the same path.
    """
    if response.status not in (307, 308) or not (location := response.headers.get("Location")):
        return None
    source_url = urlsplit(source)
    try:
        target = urlsplit(location)
        port = target.port or DEFAULT_JSON_RPC_TLS_PORT
    except ValueError:
        return None
    if (
        source_url.scheme != "http"
        or target.scheme != "https"
        or not (host := target.hostname)
        or host != source_url.hostname
        or target.path != source_url.path
        or target.username is not None
        or target.password is not None
        or target.query
    ):
        return None
    return f"https://{f'[{host}]' if ':' in host else host}:{port}{source_url.path}"


def _convert_value_changes(*, result: Any) -> SysvarValueChanges:
    """Convert the answer of ValueChange.poll or ValueChange.getValues."""
    try:
        return SysvarValueChanges(
            changes=tuple(
                SysvarValueChange(vid=str(change[_JsonKey.ID]), value=change[_JsonKey.VALUE])
                for change in result[_JsonKey.CHANGES]
            ),
            lost=int(result[_JsonKey.LOST]),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise ClientException(exc) from exc


def _determine_ccu_type(*, product: str) -> CCUType:
    """
    Determine the CCU type.

    CCU types:
    - CCU: Original CCU2/CCU3 hardware and debmatic (CCU clone)
    - OPENCCU: OpenCCU (modern variants with online update check)

    get_backend_info.fn normalises the product to exactly "CCU" or "OpenCCU", so the
    comparison is exact (case-insensitive). Anything else, including an empty product,
    is UNKNOWN.

    """
    # Check for original CCU hardware and debmatic
    if (product_lower := product.lower()) == "ccu":
        return CCUType.CCU

    if product_lower == "openccu":
        return CCUType.OPENCCU

    return CCUType.UNKNOWN


def _get_params(
    *,
    session_id: bool | str,
    extra_params: Mapping[Any, Any] | None,
    use_default_params: bool,
) -> Mapping[str, Any]:
    """Add additional params to default prams."""
    params: dict[Any, Any] = {_JsonKey.SESSION_ID: session_id} if use_default_params else {}
    if extra_params:
        params.update(extra_params)

    return {str(key): str(value) for key, value in params.items()}


def _resolve_sysvar_enabled_default(
    *,
    var_id: str,
    is_internal: bool,
    description: str | None,
    markers: tuple[DescriptionMarker | str, ...],
) -> tuple[bool, bool]:
    """
    Resolve the enabled_default flag and filter inclusion for a system variable.

    Returns (enabled_default, include) where include is False if the variable
    should be skipped from the result list.
    """
    enabled_default = False

    if var_id in ALWAYS_ENABLE_SYSVARS_BY_ID:
        enabled_default = True

    if enabled_default is False and is_internal is True:
        if var_id in ALWAYS_ENABLE_SYSVARS_BY_ID:
            enabled_default = True
        elif markers:
            if DescriptionMarker.INTERNAL not in markers:
                return enabled_default, False
            enabled_default = True
        elif DEFAULT_INCLUDE_INTERNAL_SYSVARS is False:
            return enabled_default, False

    if enabled_default is False and not is_internal and markers:
        if not element_matches_key(
            search_elements=markers,
            compare_with=description,
            ignore_case=False,
            do_left_wildcard_search=True,
        ):
            return enabled_default, False
        enabled_default = True

    return enabled_default, True


def _build_sysvar_record(
    *,
    var: dict[str, Any],
    var_id: str,
    legacy_name: str,
    description: str | None,
    enabled_default: bool,
    type_mismatches: set[str],
) -> SystemVariableData:
    """Build a ``SystemVariableData`` record from the raw JSON response entry."""
    org_data_type = var[_JsonKey.TYPE]
    raw_value = var[_JsonKey.VALUE]
    if org_data_type == HubValueType.NUMBER:
        data_type = HubValueType.FLOAT if "." in raw_value else HubValueType.INTEGER
    else:
        data_type = org_data_type

    extended_sysvar = False
    if description:
        extended_sysvar = DescriptionMarker.HAHM in description
        # Remove default markers from description
        description = _DESCRIPTION_MARKER_PATTERN.sub("", description).strip()

    unit = var[_JsonKey.UNIT]
    values: tuple[str, ...] | None = None
    if val_list := var.get(_JsonKey.VALUE_LIST):
        values = tuple(val_list.split(";"))

    try:
        value = parse_sys_var(data_type=data_type, raw_value=raw_value)
        max_value = None
        if raw_max_value := var.get(_JsonKey.MAX_VALUE):
            max_value = parse_sys_var(data_type=data_type, raw_value=raw_max_value)
        min_value = None
        if raw_min_value := var.get(_JsonKey.MIN_VALUE):
            min_value = parse_sys_var(data_type=data_type, raw_value=raw_min_value)
    except (ValueError, TypeError) as vterr:
        # The backend declares a numeric/list type while the stored value is not convertible
        # (e.g. a variable created by a script without setting its value type). Keep the
        # variable and expose the raw value as a string instead of dropping it.
        if var_id not in type_mismatches:
            type_mismatches.add(var_id)
            _LOGGER.warning(
                i18n.tr(
                    key="log.client.json_rpc.get_all_system_variables.type_mismatch",
                    legacy_name=legacy_name,
                    data_type=org_data_type,
                    exc_type=vterr.__class__.__name__,
                    reason=extract_exc_args(exc=vterr),
                )
            )
        data_type = HubValueType.STRING
        value = raw_value
        max_value = None
        min_value = None
        # The declared type is untrustworthy, so don't offer a writable data point for it.
        extended_sysvar = False

    return SystemVariableData(
        vid=var_id,
        legacy_name=legacy_name,
        data_type=data_type,
        description=description,
        unit=unit,
        value=value,
        values=values,
        max_value=max_value,
        min_value=min_value,
        extended_sysvar=extended_sysvar,
        enabled_default=enabled_default,
    )
