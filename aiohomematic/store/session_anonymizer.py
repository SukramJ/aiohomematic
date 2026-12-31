# SPDX-License-Identifier: MIT
# Copyright (c) 2021-2026
"""
Anonymizer for session recordings.

A recording holds the answers of a real installation. This module rewrites it, so that it
can be passed on and is still playable: every value is replaced consistently in the
parameters and in the answers of the whole recording.

Replaced:
- addresses of devices, channels, groups, teams and gateways, one-to-one by random ones
  of the same form (see AddressRandomizer)
- RF addresses, one-to-one by random ones
- names and descriptions of devices, channels, rooms, functions, programs, system
  variables and links; equal names stay equal, and the channel suffix (":1") is kept
- text values of system variables, metadata and of parameters of the type STRING
- serial and host name of the backend, IP addresses, hosts in URLs, the callback URL, the
  interface ids, the session id and the credentials of the login

Kept: models, firmware versions, parameter names and descriptions, numbers and switching
states, internal ids of the backend, timestamps, and names the backend itself defines as a
placeholder like ${sysVarPresence}.

The functions need no central and accept a recording as the SessionRecorder holds it, as
well as one that has been loaded from its JSON file.

Public API
----------
- anonymize_session: Return an anonymized copy of a recording
"""

import ast
from collections.abc import Iterable, Iterator, Mapping
import ipaddress
import re
import secrets
from typing import Any, Final
from urllib.parse import unquote

from aiohomematic.const import (
    ADDRESS_SEPARATOR,
    CHANNEL_ADDRESS_PATTERN,
    DEVICE_ADDRESS_PATTERN,
    VIRTUAL_REMOTE_ADDRESSES,
    DescriptionMarker,
    Interface,
    RPCType,
)
from aiohomematic.store.serialization import cleanup_params_for_session, freeze_params
from aiohomematic.support.address import AddressRandomizer, randomize_characters

__all__ = ["anonymize_session"]

_ANONYMOUS_HOST: Final = "192.0.2.1"  # reserved for documentation (RFC 5737)  # nosec B104
_ANONYMOUS_SESSION_ID: Final = "0000000000"
_RECORDED_ERROR: Final = "Recorded error"
_SCRIPT_ENCODING: Final = "iso-8859-1"
_SCRIPT_PARAM_PREFIX: Final = "!# param:"

# Fields of the answers and of the JSON-RPC parameters. INTERFACE holds an address in XML-RPC
# device descriptions, "interface" the name of an interface in JSON-RPC.
_ADDRESS_FIELDS: Final = frozenset(
    {
        "ADDRESS",
        "CHILDREN",
        "GROUP",
        "INTERFACE",
        "PARENT",
        "RECEIVER",
        "SENDER",
        "TEAM",
        "TEAM_CHANNELS",
        "address",
        "channelAddress",
        "children",
        "device_address",
        "group",
        "parent",
        "peerAddress",
        "receiver",
        "receiverAddress",
        "sender",
        "senderAddress",
        "team",
        "teamChannels",
    }
)
_DESCRIPTION_FIELDS: Final = frozenset({"DESCRIPTION", "description"})
_FIXED_FIELDS: Final[Mapping[str, str]] = {"HOSTNAME": "ccu", "filename": "backup.sbk", "hostname": "ccu"}
_MODEL_FIELDS: Final = frozenset({"PARENT_TYPE", "TYPE", "parentType", "type"})
_NAME_FIELDS: Final = frozenset({"NAME", "deviceName", "device_name", "functions", "last_trigger", "name", "rooms"})
# Scripts separate several rooms or functions with a tab.
_NAME_SEPARATOR: Final = "\t"
_RF_ADDRESS_FIELDS: Final = frozenset({"RF_ADDRESS", "rfAddress", "rf_address"})
_SERIAL_FIELDS: Final = frozenset({"SERIAL", "serial", "serialNumber"})
_VALUE_LIST_FIELDS: Final = frozenset({"valueList", "valList"})
_VALUE_NAME_FIELDS: Final = frozenset({"valueName0", "valueName1"})
_TEXT_FIELDS: Final = _DESCRIPTION_FIELDS | _NAME_FIELDS | _VALUE_LIST_FIELDS | _VALUE_NAME_FIELDS
_VERSION_FIELDS: Final = frozenset(
    {"AVAILABLE_FIRMWARE", "FIRMWARE", "FIRMWARE_VERSION", "availableFirmware", "available_firmware"}
    | {"current_firmware", "firmware", "version"}
)

# The credentials the session player logs in with (aiohomematic_test_support.const).
_ANONYMOUS_CREDENTIALS: Final[Mapping[str, str]] = {"password": "pass", "username": "user"}  # nosec B105
_SESSION_ID_FIELD: Final = "_session_id_"

# "name" is part of the protocol here and not given by the user.
_METHODS_WITH_FIXED_NAMES: Final = frozenset(
    {
        "Interface.getParamsetDescription",
        "Interface.listInterfaces",
        "Interface.putParamset",
        "system.listMethods",
    }
)
_FIXED_NAMES_METHOD: Final = "system.listMethods"
_XML_INTERFACE_ID_METHODS: Final = frozenset({"clientServerInitialized", "ping"})
_XML_SYSVAR_METHODS: Final = frozenset({"deleteSystemVariable", "getSystemVariable", "setSystemVariable"})
_XML_LINK_NAME_METHODS: Final = frozenset({"addLink", "setLinkInfo"})
# The first parameter of these methods is always an address.
_XML_ADDRESS_METHODS: Final = frozenset(
    {
        "addLink",
        "deleteDevice",
        "determineParameter",
        "getAllMetadata",
        "getDeviceDescription",
        "getLinkInfo",
        "getLinkPeers",
        "getLinks",
        "getMetadata",
        "getParamset",
        "getParamsetDescription",
        "getParamsetId",
        "getValue",
        "installFirmware",
        "putParamset",
        "removeLink",
        "reportValueUsage",
        "setLinkInfo",
        "setMetadata",
        "setValue",
        "updateFirmware",
    }
)

# Parameters of the type STRING whose content is technical and needed as it is.
_TECHNICAL_PARAMETER_PATTERN: Final = re.compile(r"VERSION$|_WP_|^WEEK_PROGRAM_|^PARTY_MODE_SUBMIT$")
_PARTY_TIME_PARAMETERS: Final = frozenset({"PARTY_TIME_END", "PARTY_TIME_START"})
_PARTY_TIME: Final = "2000_01_01 00:00"

# System variables the library ignores because of a part of their name.
_INTERNAL_SYSVAR_MARKERS: Final = ("OldVal", "pcCCUID")

# Addresses that occur outside of the known fields: BidCos serial and the two lengths of an SGTIN.
_ADDRESS_IN_TEXT_PATTERN: Final = re.compile(
    r"(?<![0-9A-Za-z])(?:[A-Z]{3}[0-9]{7}|[0-9A-F]{24}|[0-9A-F]{14})(?![0-9A-Za-z])"
)
_CHANNEL_NAME_PATTERN: Final = re.compile(r"^(?P<base>.*):(?P<channel>[0-9]{1,3})$", re.DOTALL)
_DATA_POINT_NAME_PATTERN: Final = re.compile(
    r"^(?:AL-|(?:" + "|".join(re.escape(i) for i in Interface) + r")\.)?"
    r"(?P<address>\*?[0-9A-Za-z-]+)(?::[0-9]{1,3})?(?:\.[0-9A-Z_]+)?$"
)
_IPV4_PATTERN: Final = re.compile(r"(?<![0-9.])[0-9]{1,3}(?:\.[0-9]{1,3}){3}(?![0-9.])")
_NUMBER_PATTERN: Final = re.compile(r"^\s*[+-]?[0-9]*\.?[0-9]+(?:[eE][+-]?[0-9]+)?\s*$")
_PLACEHOLDER_PATTERN: Final = re.compile(r"^\$\{[0-9A-Za-z_]+\}$")
_SCRIPT_PARAM_PATTERN: Final = re.compile(rf'^{re.escape(_SCRIPT_PARAM_PREFIX)}(?P<space>\s*)"(?P<value>.*)"$')
_URL_HOST_PATTERN: Final = re.compile(
    r"(?P<scheme>[a-z][a-z_]*://)(?:[^/\s\"'<>@]*@)?(?:\[[^\]]*\]|[^/:\s\"'<>]+)", re.IGNORECASE
)

_MAX_RF_ADDRESS: Final = 0xFFFFFF
# Shorter addresses are only replaced in text if they stand alone.
_MIN_ADDRESS_LENGTH_IN_TEXT: Final = 7
_SERIAL_TAIL_LENGTH: Final = 10


def anonymize_session(
    *,
    data: Mapping[str, Mapping[str, Mapping[str, Mapping[Any, Any]]]],
    keep_addresses: bool = False,
    known_addresses: Iterable[str] = (),
) -> dict[str, dict[str, dict[str, dict[Any, Any]]]]:
    """
    Return an anonymized copy of a session recording.

    Args:
        data: The recording: rpc_type -> method -> frozen_params -> timestamp -> response.
        keep_addresses: Keep the addresses of devices and channels. Only for a recording whose
            addresses are random already, while something else refers to them.
        known_addresses: Further device addresses to look for. The ones in the recorded device
            descriptions, details and parameters are found without this.

    """
    return _SessionAnonymizer(data=data, keep_addresses=keep_addresses, known_addresses=known_addresses).anonymize()


class _SessionAnonymizer:
    """Rewrite one session recording."""

    __slots__ = (
        "_addresses",
        "_data",
        "_device_addresses",
        "_keep_addresses",
        "_models",
        "_names",
        "_random_texts",
        "_rf_addresses",
        "_serials",
        "_string_parameters",
        "_text_replacements",
        "_token_cache",
        "_token_pattern",
        "_value_names",
    )

    def __init__(
        self,
        *,
        data: Mapping[str, Mapping[str, Mapping[str, Mapping[Any, Any]]]],
        keep_addresses: bool,
        known_addresses: Iterable[str],
    ) -> None:
        """Initialize the anonymizer with the recording."""
        self._data: Final = data
        self._keep_addresses: Final = keep_addresses
        self._addresses: Final = AddressRandomizer()
        for address in known_addresses:
            self._addresses.register(address=address)
        self._device_addresses: Final[set[str]] = set()
        self._models: Final[set[str]] = set()
        self._names: Final[dict[str, str]] = {}
        self._random_texts: Final[dict[str, str]] = {}
        self._rf_addresses: Final[dict[int, int]] = {}
        self._serials: Final[set[str]] = set()
        self._string_parameters: Final[set[str]] = set()
        self._text_replacements: Final[dict[str, str]] = {}
        self._token_cache: Final[dict[str, str]] = {}
        self._token_pattern: tuple[re.Pattern[str], re.Pattern[str]] | None = None
        self._value_names: Final[dict[str, str]] = {}

    def anonymize(self) -> dict[str, dict[str, dict[str, dict[Any, Any]]]]:
        """Return the anonymized copy."""
        self._collect()
        self._prepare_text_replacements()

        result: dict[str, dict[str, dict[str, dict[Any, Any]]]] = {}
        for rpc_type, method, frozen_params, responses in self._entries():
            params = _thaw(frozen_params=frozen_params)
            if rpc_type == RPCType.JSON_RPC:
                new_params = self._rewrite_json_params(method=method, params=params)
                new_responses = {
                    ts: self._rewrite_json_response(method=method, params=params, response=response)
                    for ts, response in responses.items()
                }
            else:
                new_params = self._rewrite_xml_params(method=method, params=params)
                new_responses = {
                    ts: self._rewrite_xml_response(method=method, params=params, response=response)
                    for ts, response in responses.items()
                }
            # Calls that differed in a replaced value only (session id) share one entry.
            result.setdefault(rpc_type, {}).setdefault(method, {}).setdefault(
                freeze_params(params=new_params), {}
            ).update(new_responses)
        return result

    def _collect(self) -> None:
        """Collect addresses, serials, RF addresses, models and text parameters of the recording."""
        for _, method, frozen_params, responses in self._entries():
            params = _thaw(frozen_params=frozen_params)
            if isinstance(params, tuple):
                for index, param in enumerate(params):
                    if isinstance(param, str) and (
                        CHANNEL_ADDRESS_PATTERN.match(param)
                        or (index == 0 and method in _XML_ADDRESS_METHODS and DEVICE_ADDRESS_PATTERN.match(param))
                    ):
                        self._addresses.register(address=param)
            self._collect_from(value=params)
            for response in responses.values():
                if method.endswith("getParamsetDescription"):
                    self._collect_string_parameters(response=response)
                if method == "CCU.getSerial" and isinstance(response, dict):
                    self._collect_serial(serial=response.get("result"))
                if method == "listBidcosInterfaces" and isinstance(response, (list, tuple)):
                    # These are the gateways, whose address is their serial.
                    for gateway in response:
                        self._collect_serial(serial=gateway.get("ADDRESS") if isinstance(gateway, dict) else None)
                self._collect_from(value=response)

    def _collect_address(self, *, address: Any, is_device: bool) -> None:
        """Collect the value of an address field."""
        if not isinstance(address, str) or address in Interface:
            return
        self._addresses.register(address=address)
        if is_device:
            self._device_addresses.add(address.partition(ADDRESS_SEPARATOR)[0])

    def _collect_from(self, *, value: Any) -> None:
        """Collect from a nested structure."""
        if isinstance(value, dict):
            for key, item in value.items():
                self._collect_from_text(text=str(key))
                if key in _ADDRESS_FIELDS:
                    for address in item if isinstance(item, (list, tuple)) else (item,):
                        self._collect_address(address=address, is_device=key in {"ADDRESS", "address"})
                elif key in _RF_ADDRESS_FIELDS:
                    if (rf_address := _to_int(value=item)) is not None:
                        self._rf_addresses[rf_address] = 0
                elif key in _SERIAL_FIELDS:
                    self._collect_serial(serial=item)
                elif key in _MODEL_FIELDS and isinstance(item, str) and item:
                    self._models.add(item)
                self._collect_from(value=item)
        elif isinstance(value, (list, tuple)):
            for item in value:
                self._collect_from(value=item)
        elif isinstance(value, str):
            self._collect_from_text(text=value)

    def _collect_from_text(self, *, text: str) -> None:
        """Collect what has the form of an address."""
        if "%" in text:
            text = unquote(text, encoding=_SCRIPT_ENCODING)
        for match in _ADDRESS_IN_TEXT_PATTERN.finditer(text):
            self._addresses.register(address=match.group())

    def _collect_serial(self, *, serial: Any) -> None:
        """Collect the serial of the backend."""
        if isinstance(serial, str) and serial.strip():
            self._addresses.register(address=serial.strip())
            self._serials.add(serial.strip())

    def _collect_string_parameters(self, *, response: Any) -> None:
        """Collect the parameters that hold a text."""
        if isinstance(response, dict) and "result" in response:
            response = response["result"]
        if isinstance(response, dict):
            descriptions = list(response.items())
        elif isinstance(response, list):
            descriptions = [(d.get("ID") or d.get("NAME"), d) for d in response if isinstance(d, dict)]
        else:
            return
        self._string_parameters.update(
            parameter
            for parameter, description in descriptions
            if isinstance(parameter, str) and isinstance(description, dict) and description.get("TYPE") == "STRING"
        )

    def _entries(self) -> Iterator[tuple[str, str, str, Mapping[Any, Any]]]:
        """Yield the entries of the recording."""
        for rpc_type, methods in self._data.items():
            for method, calls in methods.items():
                for frozen_params, responses in calls.items():
                    yield rpc_type, method, frozen_params, responses

    def _is_kept(self, *, address: str) -> bool:
        """Return whether the address belongs to a device whose address is kept."""
        device_address = address.partition(ADDRESS_SEPARATOR)[0]
        return self._keep_addresses and device_address in self._device_addresses and device_address not in self._serials

    def _is_known_address(self, *, address: str) -> bool:
        """Return whether the address belongs to a device of the recording or to a virtual remote."""
        return (
            self._addresses.is_known(address=address)
            or address.partition(ADDRESS_SEPARATOR)[0] in VIRTUAL_REMOTE_ADDRESSES
        )

    def _prepare_text_replacements(self) -> None:
        """Create the replacements that are also looked for inside of texts."""
        replacements = self._text_replacements
        for original, replacement in self._addresses.mapping.items():
            if self._is_kept(address=original):
                continue
            replacements[original] = replacement
            # The library identifies the backend by the end of the serial. This can be the address
            # of a recorded device as well (the radio module), which has its own replacement then.
            if (
                original in self._serials
                and len(original) > _SERIAL_TAIL_LENGTH
                and not self._addresses.is_known(address=(serial_tail := original[-_SERIAL_TAIL_LENGTH:]))
            ):
                replacements[serial_tail] = replacement[-_SERIAL_TAIL_LENGTH:]

        replacements |= {
            _uri_encode(text=original): _uri_encode(text=replacement)
            for original, replacement in replacements.items()
            if not original.isalnum()
        }
        if replacements:
            alternatives = [
                re.escape(original)
                if len(original) >= _MIN_ADDRESS_LENGTH_IN_TEXT
                else rf"(?<![0-9A-Za-z]){re.escape(original)}(?![0-9A-Za-z])"
                for original in sorted(replacements, key=len, reverse=True)
            ]
            # First find a run of characters long enough to hold an address, then look into it.
            characters = "".join(re.escape(c) for c in sorted(set("".join(replacements)) | {"0", "A", "a"}))
            self._token_pattern = (
                re.compile(f"[0-9A-Za-z{characters}]{{{min(map(len, replacements))},}}"),
                re.compile("|".join(alternatives)),
            )

        used: set[int] = set()
        for rf_address in self._rf_addresses:
            if rf_address <= 0:
                self._rf_addresses[rf_address] = rf_address
                continue
            while (candidate := secrets.randbelow(_MAX_RF_ADDRESS) + 1) in used or candidate in self._rf_addresses:
                pass
            used.add(candidate)
            self._rf_addresses[rf_address] = candidate

    def _replace_address(self, *, address: str) -> str:
        """Return the replacement of the value of an address field."""
        if address in Interface or self._is_kept(address=address):
            return address
        # A serial can also be given by its end only.
        return self._text_replacements.get(address) or self._addresses.replace(address=address)

    def _replace_description(self, *, description: str) -> str:
        """Return a neutral description with the markers that select programs and system variables."""
        if not description.strip() or _PLACEHOLDER_PATTERN.match(description):
            return description
        return " ".join(["Description", *(m.value for m in DescriptionMarker if m.value in description)])

    def _replace_interface_id(self, *, interface_id: str) -> str:
        """Return the interface id without the name of the central."""
        for interface in sorted(Interface, key=len, reverse=True):
            if interface_id.endswith(f"-{interface}"):
                return f"Central-{interface}"
        return "Central"

    def _replace_metadata(self, *, value: str) -> str:
        """Return a metadata value. Metadata holds the name of a device or channel, among others."""
        return value if _is_number_or_bool(value=value) else self._replace_name(name=value)

    def _replace_name(self, *, name: str) -> str:
        """Return a neutral name. The same name always gets the same replacement."""
        if not name.strip() or _PLACEHOLDER_PATTERN.match(name):
            return name
        # Names the backend derived from an address or from model and address.
        if (match := _DATA_POINT_NAME_PATTERN.match(name)) and self._is_known_address(address=match["address"]):
            return self._replace_text(text=name)
        model, _, address = name.rpartition(" ")
        if model in self._models and self._is_known_address(address=address):
            return f"{model} {self._replace_address(address=address)}"

        base, suffix = name, ""
        if match := _CHANNEL_NAME_PATTERN.match(name):
            base, suffix = match["base"], f":{match['channel']}"
        if (replacement := self._names.get(base)) is None:
            marker = next((m for m in _INTERNAL_SYSVAR_MARKERS if m in base), "Name")
            replacement = self._names[base] = f"{marker} {len(self._names) + 1}"
        return f"{replacement}{suffix}"

    def _replace_parameter_value(self, *, parameter: str, value: Any, is_typed: bool) -> Any:
        """
        Return the value of a device parameter, with its text replaced if it holds one.

        Without types (JSON-RPC) numbers and switching states are strings as well.
        """
        if not isinstance(value, str) or not value or _TECHNICAL_PARAMETER_PATTERN.search(parameter):
            return value
        if parameter in _PARTY_TIME_PARAMETERS:
            return _PARTY_TIME
        if parameter not in self._string_parameters and not is_typed and _is_number_or_bool(value=value):
            return value
        return self._replace_random_text(text=value)

    def _replace_random_text(self, *, text: str) -> str:
        """Return a random text of the same form. The same text always gets the same replacement."""
        if not any(c.isalnum() for c in text) or _PLACEHOLDER_PATTERN.match(text):
            return text
        if (existing := self._random_texts.get(text)) is not None:
            return existing
        while (replacement := randomize_characters(text=text)) == text:
            pass
        self._random_texts[text] = replacement
        return replacement

    def _replace_text(self, *, text: str) -> str:
        """Return the text with addresses, serials, hosts and IP addresses replaced."""
        if "://" in text:
            text = _URL_HOST_PATTERN.sub(rf"\g<scheme>{_ANONYMOUS_HOST}", text)
        if "." in text:
            text = _IPV4_PATTERN.sub(_replace_ip_address, text)
        if self._token_pattern is None:
            return text
        tokens, addresses = self._token_pattern
        return tokens.sub(lambda match: self._replace_token(token=match.group(), addresses=addresses), text)

    def _replace_token(self, *, token: str, addresses: re.Pattern[str]) -> str:
        """Return the token with all known addresses replaced."""
        if (replacement := self._token_cache.get(token)) is None:
            replacement = addresses.sub(lambda match: self._text_replacements[match.group()], token)
            self._token_cache[token] = replacement
        return replacement

    def _replace_value(self, *, value: Any) -> Any:
        """Return the value of a system variable, with its text replaced if it holds one."""
        if not isinstance(value, str) or _is_number_or_bool(value=value):
            return value
        return self._replace_random_text(text=value)

    def _replace_value_name(self, *, name: str) -> str:
        """Return a neutral name for a value of a system variable."""
        if not name.strip() or _PLACEHOLDER_PATTERN.match(name):
            return name
        return self._value_names.setdefault(name, f"Value {len(self._value_names) + 1}")

    def _rewrite(self, *, value: Any, method: str, is_script: bool = False) -> Any:
        """Return a nested structure with every field replaced according to its name."""
        if isinstance(value, dict):
            result = {
                self._replace_text(text=key) if isinstance(key, str) else key: self._rewrite_field(
                    key=key, value=item, method=method, is_script=is_script
                )
                for key, item in value.items()
            }
            if method.startswith("SysVar.") and isinstance(sysvar_value := value.get("value"), str):
                result["value"] = (
                    self._replace_random_text(text=sysvar_value)
                    if value.get("type") == "STRING"
                    else self._replace_value(value=sysvar_value)
                )
            return result
        if isinstance(value, (list, tuple)):
            return type(value)(self._rewrite(value=item, method=method, is_script=is_script) for item in value)
        if isinstance(value, str):
            return self._replace_text(text=value)
        return value if value is None or isinstance(value, (bool, int, float)) else self._replace_text(text=str(value))

    def _rewrite_field(self, *, key: Any, value: Any, method: str, is_script: bool) -> Any:
        """Return the value of a field."""
        if key in _RF_ADDRESS_FIELDS and (rf_address := _to_int(value=value)) is not None:
            return type(value)(self._rf_addresses[rf_address])
        if key in _ADDRESS_FIELDS and isinstance(value, (list, tuple)):
            return type(value)(self._replace_address(address=v) if isinstance(v, str) else v for v in value)
        if not isinstance(value, str):
            return self._rewrite(value=value, method=method, is_script=is_script)
        if not value or key in _VERSION_FIELDS:
            return value
        if key in _ADDRESS_FIELDS:
            return self._replace_address(address=value)
        if key in _FIXED_FIELDS:
            return _FIXED_FIELDS[key]
        if method in _METHODS_WITH_FIXED_NAMES or key not in _TEXT_FIELDS:
            return self._replace_text(text=value)
        # Scripts return names and descriptions percent-encoded.
        if is_script:
            return _NAME_SEPARATOR.join(
                _uri_encode(text=self._rewrite_text_field(key=key, value=unquote(part, encoding=_SCRIPT_ENCODING)))
                for part in value.split(_NAME_SEPARATOR)
            )
        return self._rewrite_text_field(key=key, value=value)

    def _rewrite_json_params(self, *, method: str, params: Any) -> Any:
        """Return the parameters of a JSON-RPC call."""
        if not isinstance(params, dict):
            return self._rewrite(value=params, method=method)
        # Clean the new session id as well: the lookup does the same with the one it is called with.
        cleaned = cleanup_params_for_session(
            params={k: _ANONYMOUS_SESSION_ID if k == _SESSION_ID_FIELD else v for k, v in params.items()}
        )
        result: dict[Any, Any] = {}
        for key, value in cleaned.items():
            if key == _SESSION_ID_FIELD:
                result[key] = value
            elif key in _ANONYMOUS_CREDENTIALS:
                result[key] = _ANONYMOUS_CREDENTIALS[key] if value else value
            elif key == "script" and isinstance(value, str):
                result[key] = self._rewrite_script(script=value)
            elif key == "set":
                result[key] = self._rewrite_paramset(paramset=value, method=method, is_typed=False)
            elif key in {"value", "init_val"} and method.startswith("SysVar."):
                result[key] = self._replace_value(value=value)
            elif key == "value" and method.startswith("Interface."):
                result[key] = self._replace_parameter_value(
                    parameter=str(params.get("valueKey", "")), value=value, is_typed=params.get("type") == "string"
                )
            else:
                result[key] = self._rewrite_field(key=key, value=value, method=method, is_script=False)
        return result

    def _rewrite_json_response(self, *, method: str, params: Any, response: Any) -> Any:
        """Return the answer to a JSON-RPC call."""
        if not isinstance(response, dict):
            # The recorder stores the arguments of an exception. They can name the host in any form.
            return None if response is None else _RECORDED_ERROR
        return {
            key: self._rewrite_json_result(method=method, params=params, result=value)
            if key == "result"
            else self._rewrite(value=value, method=_FIXED_NAMES_METHOD)
            if key == "error"
            else value
            for key, value in response.items()
        }

    def _rewrite_json_result(self, *, method: str, params: Any, result: Any) -> Any:
        """Return the result part of the answer to a JSON-RPC call."""
        params = params if isinstance(params, dict) else {}
        if method == "Session.login":
            return _ANONYMOUS_SESSION_ID if isinstance(result, str) else result
        if method == "Interface.getParamset":
            return self._rewrite_paramset(paramset=result, method=method, is_typed=False)
        if method in {"Interface.getMasterValue", "Interface.getValue"}:
            return self._replace_parameter_value(
                parameter=str(params.get("valueKey", "")), value=result, is_typed=False
            )
        if method == "SysVar.getValueByName":
            return self._replace_value(value=result)
        if method != "ReGa.runScript":
            return self._rewrite(value=result, method=method)
        if isinstance(result, str):
            return self._replace_value(value=result)
        if isinstance(result, dict) and "fetch_all_device_data" in str(params.get("script", "")):
            return {
                self._replace_text(text=name): self._rewrite_script_value(name=name, value=value)
                for name, value in result.items()
            }
        return self._rewrite(value=result, method=method, is_script=True)

    def _rewrite_paramset(self, *, paramset: Any, method: str, is_typed: bool) -> Any:
        """Return the values of a paramset, given as mapping or as list of name and value."""
        if isinstance(paramset, dict):
            return {
                parameter: self._replace_parameter_value(parameter=str(parameter), value=value, is_typed=is_typed)
                for parameter, value in paramset.items()
            }
        if isinstance(paramset, (list, tuple)):
            return type(paramset)(
                {
                    key: self._replace_parameter_value(
                        parameter=str(item.get("name", "")), value=value, is_typed=item.get("type") == "string"
                    )
                    if key == "value"
                    else value
                    for key, value in item.items()
                }
                if isinstance(item, dict)
                else self._rewrite(value=item, method=method)
                for item in paramset
            )
        return self._rewrite(value=paramset, method=method)

    def _rewrite_script(self, *, script: str) -> str:
        """Return the recorded lines of a script: its name and its parameters."""
        lines = script.splitlines()
        is_sysvar_script = bool(lines) and "set_system_variable" in lines[0]
        param_no = 0
        for index, line in enumerate(lines):
            if not (match := _SCRIPT_PARAM_PATTERN.match(line)):
                lines[index] = self._replace_text(text=line)
                continue
            value = match["value"]
            if is_sysvar_script:
                value = self._replace_name(name=value) if param_no == 0 else self._replace_value(value=value)
            else:
                value = self._replace_text(text=value)
            param_no += 1
            lines[index] = f'{_SCRIPT_PARAM_PREFIX}{match["space"]}"{value}"'
        return "\n".join(lines)

    def _rewrite_script_value(self, *, name: str, value: Any) -> Any:
        """Return a value of the script that fetches all device data. Name and text are percent-encoded."""
        if not isinstance(value, str):
            return value
        return _uri_encode(
            text=self._replace_parameter_value(
                parameter=unquote(name, encoding=_SCRIPT_ENCODING).rpartition(".")[2],
                value=unquote(value, encoding=_SCRIPT_ENCODING),
                is_typed=True,
            )
        )

    def _rewrite_text_field(self, *, key: str, value: str) -> str:
        """Return the value of a field that holds a text of the user."""
        if key in _DESCRIPTION_FIELDS:
            return self._replace_description(description=value)
        if key in _VALUE_NAME_FIELDS:
            return self._replace_value_name(name=value)
        if key in _VALUE_LIST_FIELDS:
            return ";".join(self._replace_value_name(name=name) for name in value.split(";"))
        return self._replace_name(name=value)

    def _rewrite_xml_params(self, *, method: str, params: Any) -> Any:
        """Return the parameters of an XML-RPC call."""
        if not isinstance(params, tuple):
            return self._rewrite(value=params, method=method)
        result: list[Any] = []
        for index, param in enumerate(params):
            if not isinstance(param, str):
                result.append(
                    self._rewrite_paramset(paramset=param, method=method, is_typed=False)
                    if method == "putParamset"
                    else self._rewrite(value=param, method=method)
                )
            elif method in _XML_INTERFACE_ID_METHODS or (method == "init" and index == 1):
                result.append(self._replace_interface_id(interface_id=param) if param else param)
            elif method in _XML_SYSVAR_METHODS:
                result.append(self._replace_name(name=param) if index == 0 else self._replace_value(value=param))
            elif method == "setMetadata" and index == 2:
                result.append(self._replace_metadata(value=param))
            elif method in _XML_LINK_NAME_METHODS and index >= 2:
                result.append(
                    self._replace_name(name=param) if index == 2 else self._replace_description(description=param)
                )
            elif method == "setValue" and index == 2:
                result.append(self._replace_parameter_value(parameter=str(params[1]), value=param, is_typed=False))
            else:
                result.append(self._replace_text(text=param))
        return tuple(result)

    def _rewrite_xml_response(self, *, method: str, params: Any, response: Any) -> Any:
        """Return the answer to an XML-RPC call."""
        if method == "getVersion":
            return response
        if method == "getParamset" and isinstance(response, dict):
            return self._rewrite_paramset(paramset=response, method=method, is_typed=True)
        if method == "getValue" and isinstance(response, str) and isinstance(params, tuple) and len(params) > 1:
            return self._replace_parameter_value(parameter=str(params[1]), value=response, is_typed=True)
        if method == "getMetadata" and isinstance(response, str):
            return self._replace_metadata(value=response)
        if method == "getAllMetadata" and isinstance(response, dict):
            return {
                key: self._replace_metadata(value=value)
                if isinstance(value, str)
                else self._rewrite(value=value, method=method)
                for key, value in response.items()
            }
        if method == "getSystemVariable":
            return self._replace_value(value=response)
        if method == "getAllSystemVariables" and isinstance(response, dict):
            return {
                self._replace_name(name=str(name)): self._replace_value(value=value) for name, value in response.items()
            }
        return self._rewrite(
            value=response, method=_FIXED_NAMES_METHOD if method == "getParamsetDescription" else method
        )


def _is_number_or_bool(*, value: str) -> bool:
    """Return whether the text is a number or a switching state."""
    return value.lower() in {"true", "false"} or _NUMBER_PATTERN.match(value) is not None


def _replace_ip_address(match: re.Match[str]) -> str:  # kwonly: disable
    """Return the anonymous host for an IP address that belongs to a host."""
    try:
        address = ipaddress.ip_address(match.group())
    except ValueError:
        return match.group()
    if address.is_loopback or address.is_multicast or address.is_unspecified:
        return match.group()
    return _ANONYMOUS_HOST


def _thaw(*, frozen_params: str) -> Any:
    """
    Return frozen parameters as nested structure, with every leaf as string.

    freeze_params() turns every level into a string. In contrast to unfreeze_params() all
    levels are resolved, and freezing the result gives exactly the same string again.
    """
    if not frozen_params.startswith(("(", "{")):
        return frozen_params
    try:
        value = ast.literal_eval(frozen_params)
    except ValueError, SyntaxError, MemoryError, TypeError, RecursionError:
        return frozen_params

    thawed: Any
    if isinstance(value, dict):
        thawed = {k: _thaw(frozen_params=v) if isinstance(v, str) else v for k, v in value.items()}
    elif isinstance(value, tuple):
        thawed = tuple(_thaw(frozen_params=v) if isinstance(v, str) else v for v in value)
    else:
        return frozen_params
    return thawed if freeze_params(params=thawed) == frozen_params else frozen_params


def _to_int(*, value: Any) -> int | None:
    """Return an integer given as number or string, else None."""
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        return None
    try:
        return int(value)
    except ValueError:
        return None


def _uri_encode(*, text: str) -> str:
    """Return the text percent-encoded in the way of the scripts: everything but letters and digits."""
    return "".join(
        c if c.isascii() and c.isalnum() else "".join(f"%{b:02X}" for b in c.encode(_SCRIPT_ENCODING, "replace"))
        for c in text
    )
