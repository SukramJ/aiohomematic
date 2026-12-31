# SPDX-License-Identifier: MIT
# Copyright (c) 2021-2026
"""Tests for the anonymizer of session recordings."""

from collections import Counter
from copy import deepcopy
import json
from pathlib import Path
import re
from typing import Any
from urllib.parse import unquote
import zipfile

import pytest

from aiohomematic.const import RPCType
from aiohomematic.store import freeze_params, unfreeze_params
from aiohomematic.store.session_anonymizer import anonymize_session
from aiohomematic.support.address import AddressRandomizer
from aiohomematic_test_support import const
from aiohomematic_test_support.factory import FactoryWithClient
from aiohomematic_test_support.mock import SessionPlayer

_DEVICE = "0001D3C99C6AB3"
_BIDCOS = "MEQ1234567"
_FOREIGN = "OEQ7654321"
_INBOX = "00201A498A1B2C"
_SERIAL = "3014F711A00001D3C99C6AB4"
_SESSION_ID = "AbCdEf0123"
_DEVICE_NAME = "Küche Licht"
_SYSVAR_NAME = "Anna zuhause"

_SECRETS = (
    _DEVICE,
    _BIDCOS,
    _FOREIGN,
    _INBOX,
    _SERIAL,
    _SERIAL[-10:],
    _SESSION_ID,
    "192.168.4.17",
    "ccu.example.org",
    "Zuhause",
    "Küche",
    "Anna",
    "Geheim",
    "4711",
    "8154711",
    "myhost",
    "Putzplan",
    "Beleuchtung",
    "Fernseher",
)


def _json(*, result: Any) -> dict[str, Any]:
    return {"id": 0, "version": "1.1", "result": result, "error": None}


def _frozen(*, params: Any) -> str:
    return freeze_params(params=params)


def _recording() -> dict[str, Any]:
    """Return a recording with a value to replace in every kind of field."""
    session = {"_session_id_": _SESSION_ID}
    encoded_name = "K%FCche%20Licht"
    return {
        str(RPCType.XML_RPC): {
            "init": {
                _frozen(params=("http://192.168.4.17:43439", "Zuhause-HmIP-RF")): {1: ""},
            },
            "getVersion": {_frozen(params=()): {1: "3.83.6.20251025"}},
            "listDevices": {
                _frozen(params=()): {
                    1: [
                        {
                            "TYPE": "HmIP-BSM",
                            "ADDRESS": _DEVICE,
                            "CHILDREN": [f"{_DEVICE}:0", f"{_DEVICE}:1"],
                            "PARENT": "",
                            "RF_ADDRESS": 8154711,
                            "FIRMWARE": "1.18.6",
                            "INTERFACE": _SERIAL,
                        },
                        {"TYPE": "SWITCH", "ADDRESS": f"{_DEVICE}:1", "PARENT": _DEVICE, "RF_ADDRESS": 0},
                        {
                            "TYPE": "HM-Sec-SD",
                            "ADDRESS": _BIDCOS,
                            "CHILDREN": [],
                            "GROUP": f"{_FOREIGN}:1",
                            "TEAM": f"*{_BIDCOS}:1",
                            "TEAM_CHANNELS": [f"{_FOREIGN}:1", f"{_BIDCOS}:1"],
                        },
                        {"TYPE": "HmIP-RCV-50", "ADDRESS": "HmIP-RCV-1", "CHILDREN": ["HmIP-RCV-1:1"]},
                    ]
                }
            },
            "getParamsetDescription": {
                _frozen(params=(f"{_DEVICE}:1", "MASTER")): {
                    1: {"NUMERIC_PIN_CODE": {"TYPE": "STRING"}, "TEXT": {"TYPE": "STRING"}, "ON": {"TYPE": "FLOAT"}}
                }
            },
            "getParamset": {
                _frozen(params=(f"{_DEVICE}:1", "MASTER")): {
                    1: {"NUMERIC_PIN_CODE": "4711", "TEXT": "Geheim", "ON": 1.5, "APPLICATION_VERSION": "1.2.3"}
                }
            },
            "putParamset": {
                _frozen(params=(f"{_DEVICE}:1", "MASTER", {"NUMERIC_PIN_CODE": "4711", "ON": 1.5})): {1: ""},
            },
            "addLink": {
                _frozen(params=(f"{_BIDCOS}:1", f"{_FOREIGN}:1", "Fernseher", "Geheim im Text")): {1: ""},
            },
            "setSystemVariable": {_frozen(params=(_SYSVAR_NAME, "Geheim")): {1: True}},
            "getValue": {
                _frozen(params=(f"{_DEVICE}:1", "STATE")): {1: "Cannot connect to http://ccu.example.org:2010/x"}
            },
        },
        str(RPCType.JSON_RPC): {
            "Session.login": {
                _frozen(params={"username": "Anna", "password": "Geheim"}): {1: _json(result=_SESSION_ID)},
            },
            "Interface.listInterfaces": {
                _frozen(params=session): {1: _json(result=[{"name": "HmIP-RF", "port": 32010, "info": "HmIP-RF"}])}
            },
            "Device.listAllDetail": {
                _frozen(params=session): {
                    1: _json(
                        result=[
                            {
                                "id": "1412",
                                "name": _DEVICE_NAME,
                                "address": _DEVICE,
                                "interface": "HmIP-RF",
                                "type": "HmIP-BSM",
                                "channels": [
                                    {"id": "1413", "name": f"{_DEVICE_NAME}:1", "address": f"{_DEVICE}:1"},
                                    {"id": "1414", "name": f"HmIP-BSM {_DEVICE}:0", "address": f"{_DEVICE}:0"},
                                ],
                            }
                        ]
                    )
                }
            },
            "Room.getAll": {
                _frozen(params=session): {
                    1: _json(result=[{"id": "1", "name": "Küche", "description": "Annas", "channelIds": ["1413"]}])
                }
            },
            "Subsection.getAll": {
                _frozen(params=session): {1: _json(result=[{"id": "2", "name": "Beleuchtung", "description": ""}])}
            },
            "Program.getAll": {_frozen(params=session): {1: _json(result=[{"id": "3", "name": "Putzplan"}])}},
            "SysVar.getAll": {
                _frozen(params=session): {
                    1: _json(
                        result=[
                            {"id": "4", "name": _SYSVAR_NAME, "type": "STRING", "value": "4711"},
                            {"id": "5", "name": "${sysVarPresence}", "type": "LOGIC", "value": "true"},
                            {"id": "6", "name": "Zähler", "type": "NUMBER", "value": "17.5"},
                            {"id": "7", "name": "Wer", "type": "LIST", "value": "1", "valueList": "Anna;Geheim"},
                        ]
                    )
                }
            },
            "SysVar.getValueByName": {
                _frozen(params={**session, "name": _SYSVAR_NAME}): {1: _json(result="Geheim")},
            },
            "Channel.hasProgramIds": {_frozen(params=session): {1: ("Cannot connect to host ccu.example.org:80",)}},
            "ReGa.runScript": {
                _frozen(params={**session, "script": "!# name: get_serial.fn"}): {
                    1: _json(result={"serial": _SERIAL}),
                },
                _frozen(params={**session, "script": "!# name: get_backend_info.fn"}): {
                    1: _json(result={"version": "3.83.6", "product": "CCU3", "hostname": "myhost"}),
                },
                _frozen(params={**session, "script": "!# name: get_inbox_devices.fn"}): {
                    1: _json(result=[{"id": "9", "address": _INBOX, "name": f"HmIP%2DBSM%20{_INBOX}"}]),
                },
                _frozen(params={**session, "script": "!# name: get_service_messages.fn"}): {
                    1: _json(
                        result=[
                            {
                                "name": f"AL%2D{_DEVICE}%3A0%2EUNREACH",
                                "address": _DEVICE,
                                "device_name": encoded_name,
                                "rooms": "K%FCche\tFlur",
                                "functions": "Beleuchtung",
                            }
                        ]
                    ),
                },
                _frozen(params={**session, "script": "!# name: get_program_descriptions.fn"}): {
                    1: _json(result=[{"id": "3", "description": "Geheim%20HAHM"}]),
                },
                _frozen(
                    params={**session, "script": '!# name: fetch_all_device_data.fn\n!# param: "HmIP-RF"'},
                ): {
                    1: _json(
                        result={
                            f"HmIP%2DRF%2E{_DEVICE}%3A1%2ESTATE": True,
                            f"HmIP%2DRF%2E{_DEVICE}%3A1%2ETEXT": "Geheim%21",
                        }
                    ),
                },
                _frozen(
                    params={
                        **session,
                        "script": f'!# name: set_system_variable.fn\n!# param: "{_SYSVAR_NAME}"\n!# param: "Geheim"',
                    }
                ): {1: _json(result="Geheim")},
                _frozen(
                    params={
                        **session,
                        "script": f'!# name: accept_device_in_inbox.fn\n!# param: "{_INBOX}"',
                    }
                ): {1: _json(result={"success": True, "error": ""})},
            },
        },
    }


def _calls(*, data: dict[str, Any], rpc_type: RPCType, method: str) -> list[tuple[Any, Any]]:
    """Return params and latest response of all calls of a method."""
    return [
        (unfreeze_params(frozen_params=params), responses[max(responses)])
        for params, responses in data[str(rpc_type)][method].items()
    ]


def _script_result(*, data: dict[str, Any], script: str) -> Any:
    """Return the result of a script."""
    return next(
        response["result"]
        for params, response in _calls(data=data, rpc_type=RPCType.JSON_RPC, method="ReGa.runScript")
        if script in params["script"]
    )


class TestAnonymizeSession:
    """Test what is replaced and what is kept."""

    def test_addresses_are_consistent_and_one_to_one(self) -> None:
        """An address has the same replacement everywhere, two addresses never share one."""
        data = anonymize_session(data=_recording())
        device, channel, bidcos, remote = _calls(data=data, rpc_type=RPCType.XML_RPC, method="listDevices")[0][1]

        address = device["ADDRESS"]
        assert re.fullmatch(r"[0-9A-F]{14}", address)
        assert device["CHILDREN"] == [f"{address}:0", f"{address}:1"]
        assert (channel["ADDRESS"], channel["PARENT"]) == (f"{address}:1", address)

        assert re.fullmatch(r"MEQ[0-9]{7}", bidcos["ADDRESS"])
        assert bidcos["TEAM"] == f"*{bidcos['ADDRESS']}:1"
        assert bidcos["TEAM_CHANNELS"] == [bidcos["GROUP"], f"{bidcos['ADDRESS']}:1"]
        assert re.fullmatch(r"OEQ[0-9]{7}:1", bidcos["GROUP"])
        assert remote["ADDRESS"] == "HmIP-RCV-1"

        assert _calls(data=data, rpc_type=RPCType.XML_RPC, method="getParamset")[0][0] == (f"{address}:1", "MASTER")
        detail = _calls(data=data, rpc_type=RPCType.JSON_RPC, method="Device.listAllDetail")[0][1]["result"][0]
        assert detail["address"] == address
        assert set(_script_result(data=data, script="fetch_all_device_data")) == {
            f"HmIP%2DRF%2E{address}%3A1%2ESTATE",
            f"HmIP%2DRF%2E{address}%3A1%2ETEXT",
        }
        serial = _script_result(data=data, script="get_serial")["serial"]
        assert device["INTERFACE"] == serial
        assert len({address, bidcos["ADDRESS"], bidcos["GROUP"][:-2], serial}) == 4

    def test_calls_stay_addressable(self) -> None:
        """The session id is the same in the login answer and in the later calls."""
        data = anonymize_session(data=_recording())
        session_id = _calls(data=data, rpc_type=RPCType.JSON_RPC, method="Session.login")[0][1]["result"]
        for method in ("Room.getAll", "SysVar.getAll", "Device.listAllDetail"):
            assert freeze_params(params={"_session_id_": session_id}) in data[str(RPCType.JSON_RPC)][method]

    def test_keep_addresses(self) -> None:
        """The addresses of the recorded devices can be kept, everything else is replaced."""
        text = unquote(json.dumps(anonymize_session(data=_recording(), keep_addresses=True)), encoding="iso-8859-1")
        assert _DEVICE in text
        assert _BIDCOS in text
        assert [s for s in _SECRETS if s in text and s not in {_DEVICE, _BIDCOS, _INBOX}] == []

    def test_known_addresses(self) -> None:
        """Further addresses can be given, also if they do not look like one."""
        data = {"xmlrpc": {"m": {"()": {1: "device my-lamp-01 is gone"}}}}
        assert anonymize_session(data=data) == data
        assert "my-lamp-01" not in str(anonymize_session(data=data, known_addresses=("my-lamp-01",)))

    def test_names_are_consistent(self) -> None:
        """Equal names stay equal, across JSON-RPC and the encoded script output."""
        data = anonymize_session(data=_recording())
        device = _calls(data=data, rpc_type=RPCType.JSON_RPC, method="Device.listAllDetail")[0][1]["result"][0]
        assert device["channels"][0]["name"] == f"{device['name']}:1"
        # A name made of model and address keeps this form.
        assert device["channels"][1]["name"] == f"HmIP-BSM {device['address']}:0"

        message = _script_result(data=data, script="get_service_messages")[0]
        assert unquote(message["device_name"]) == device["name"]
        assert unquote(message["name"]) == f"AL-{device['address']}:0.UNREACH"
        room = _calls(data=data, rpc_type=RPCType.JSON_RPC, method="Room.getAll")[0][1]["result"][0]
        assert [unquote(r) for r in message["rooms"].split("\t")][0] == room["name"]
        assert room["channelIds"] == ["1413"]

        sysvar = _calls(data=data, rpc_type=RPCType.JSON_RPC, method="SysVar.getAll")[0][1]["result"][0]
        assert (
            _calls(data=data, rpc_type=RPCType.JSON_RPC, method="SysVar.getValueByName")[0][0]["name"]
            == (sysvar["name"])
        )
        assert _calls(data=data, rpc_type=RPCType.XML_RPC, method="setSystemVariable")[0][0][0] == sysvar["name"]
        assert f'"{sysvar["name"]}"' in str(data[str(RPCType.JSON_RPC)]["ReGa.runScript"])

    def test_nothing_personal_is_left(self) -> None:
        """None of the seeded values occurs in the result, encoded or not."""
        recording = _recording()
        original = deepcopy(recording)
        text = json.dumps(anonymize_session(data=recording), ensure_ascii=False)
        decoded = unquote(text, encoding="iso-8859-1")
        assert [s for s in _SECRETS if s in text or s in decoded] == []
        assert recording == original

    @pytest.mark.parametrize("keep_addresses", [False, True])
    def test_serial_ends_with_a_device_address(self, *, keep_addresses: bool) -> None:
        """The radio module of the backend can have the end of the serial as address."""
        serial = f"3014F711A0{_BIDCOS}"
        data: dict[str, Any] = {
            "xmlrpc": {
                "listDevices": {"()": {1: [{"TYPE": "RPI-RF-MOD", "ADDRESS": _BIDCOS}]}},
                "getParamset": {_frozen(params=(f"{_BIDCOS}:0", "MASTER")): {1: {}}},
            },
            "jsonrpc": {"CCU.getSerial": {"{}": {1: _json(result=serial)}}},
        }
        result = anonymize_session(data=data, keep_addresses=keep_addresses)
        address = result["xmlrpc"]["listDevices"]["()"][1][0]["ADDRESS"]
        assert (address == _BIDCOS) is keep_addresses
        assert list(result["xmlrpc"]["getParamset"]) == [_frozen(params=(f"{address}:0", "MASTER"))]
        assert serial not in str(result)

    def test_technical_values_are_kept(self) -> None:
        """Models, versions, numbers, states, interfaces and markers stay as they are."""
        data = anonymize_session(data=_recording())
        assert _calls(data=data, rpc_type=RPCType.XML_RPC, method="getVersion") == [((), "3.83.6.20251025")]
        device, channel, *_ = _calls(data=data, rpc_type=RPCType.XML_RPC, method="listDevices")[0][1]
        assert (device["TYPE"], device["FIRMWARE"], channel["RF_ADDRESS"]) == ("HmIP-BSM", "1.18.6", 0)
        paramset = _calls(data=data, rpc_type=RPCType.XML_RPC, method="getParamset")[0][1]
        assert (paramset["ON"], paramset["APPLICATION_VERSION"]) == (1.5, "1.2.3")
        assert re.fullmatch(r"[0-9]{4}", paramset["NUMERIC_PIN_CODE"])
        interfaces = _calls(data=data, rpc_type=RPCType.JSON_RPC, method="Interface.listInterfaces")[0][1]["result"]
        assert interfaces[0]["name"] == "HmIP-RF"
        assert _script_result(data=data, script="get_program_descriptions")[0]["description"].endswith("HAHM")
        sysvars = _calls(data=data, rpc_type=RPCType.JSON_RPC, method="SysVar.getAll")[0][1]["result"]
        assert sysvars[1]["name"] == "${sysVarPresence}"
        assert [s["value"] for s in sysvars[1:]] == ["true", "17.5", "1"]

    def test_untouched_parameters_keep_their_key(self) -> None:
        """Parameters without anything to replace give the same key again."""
        params = [
            (),
            ("a", {"b": [1, 2, {"c": None}]}),
            {"text": "{not a dict", "other": "(1"},
            ("()", "(1,)", {"x": {1, 2}}),
        ]
        data = {"xmlrpc": {"m": {_frozen(params=p): {1: i} for i, p in enumerate(params)}}}
        assert anonymize_session(data=data) == data


class TestPlayback:
    """Test that an anonymized recording can still be played."""

    @pytest.mark.asyncio
    async def test_recording_is_playable(self, tmp_path: Path, session_player_ccu: SessionPlayer) -> None:
        """A central started from the anonymized recording has the same devices as one from the original."""
        source = Path(const.__file__).parent / "data" / const.FULL_SESSION_RANDOMIZED_CCU
        with zipfile.ZipFile(source) as zf:
            original = json.loads(zf.read(zf.namelist()[0]))
        anonymized = tmp_path / "anonymized.zip"
        with zipfile.ZipFile(anonymized, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("anonymized.json", json.dumps(anonymize_session(data=original)))

        file_id = "anonymized"
        player = SessionPlayer(file_id=file_id)
        await player.load(file_path=str(anonymized), file_id=file_id)

        results = []
        for used_player in (session_player_ccu, player):
            factory = FactoryWithClient(player=used_player)
            central = await factory.get_default_central()
            try:
                results.append(
                    (
                        {d.address for d in central.device_registry.devices},
                        Counter((d.model, len(d.generic_data_points)) for d in central.device_registry.devices),
                        central.system_information.serial,
                    )
                )
            finally:
                await central.stop()
                factory.cleanup()

        (addresses, models, serial), (new_addresses, new_models, new_serial) = results
        assert len(addresses) > 100
        assert models == new_models
        assert len(new_addresses) == len(addresses)
        assert not addresses & new_addresses
        assert serial != new_serial


class TestAddressRandomizer:
    """Test the mapping of addresses."""

    @pytest.mark.parametrize(
        ("address", "pattern"),
        [
            ("MEQ1234567", r"MEQ[0-9]{7}"),
            ("*MEQ1234567:2", r"\*MEQ[0-9]{7}:2"),
            ("INT0001234:1", r"INT000[0-9]{4}:1"),
            ("0001D3C99C6AB3:12", r"[0-9A-F]{14}:12"),
            ("my-Lamp_1", r"[a-z]{2}-[A-Z][a-z]{3}_[0-9]"),
        ],
    )
    def test_form_is_kept(self, address: str, pattern: str) -> None:
        """The replacement has the form of the original and is stable."""
        randomizer = AddressRandomizer()
        replacement = randomizer.replace(address=address)
        assert re.fullmatch(pattern, replacement)
        assert replacement != address
        assert randomizer.replace(address=address) == replacement

    def test_one_to_one_without_free_values(self) -> None:
        """Every address has its own replacement, even if its form has no value left."""
        randomizer = AddressRandomizer()
        addresses = [str(i) for i in range(10)]
        for address in addresses:
            randomizer.register(address=address)
        replacements = {randomizer.replace(address=address) for address in addresses}
        assert len(replacements) == 10
        assert not replacements & set(addresses)

    def test_prefix(self) -> None:
        """With a prefix all replacements have the same form."""
        randomizer = AddressRandomizer(prefix="VCU")
        assert re.fullmatch(r"VCU[0-9]{7}:3", randomizer.replace(address="0001D3C99C6AB3:3"))

    @pytest.mark.parametrize("address", ["", "HmIP-RCV-1", "BidCoS-RF:3"])
    def test_unchanged(self, address: str) -> None:
        """Empty addresses and virtual remotes are the same everywhere."""
        assert AddressRandomizer().replace(address=address) == address
