#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
# Copyright (c) 2021-2026
"""
Anonymize a session recording that was saved without it.

Usage::

    PYTHONPATH=. python script/anonymize_session.py SOURCE.zip TARGET.zip [--keep-addresses] [--neutral-values]

SOURCE is a ZIP archive written by the session recorder. What is replaced is described in
aiohomematic/store/session_anonymizer.py. With --keep-addresses the addresses of the
recorded devices stay, for a recording whose addresses are random already and which tests
reference by address. With --neutral-values the reported values and settings are replaced by the
defaults of their parameters, and the times at which programs ran by a fixed one, so that the
recording does not show how the installation is used.
"""

import argparse
import ast
from collections.abc import Iterator
import json
from pathlib import Path
import sys
from typing import Any, Final
from urllib.parse import unquote
import zipfile

from aiohomematic.store.session_anonymizer import anonymize_session

_NEUTRAL_TIME: Final = "2000-01-01 00:00:00"
# Settings that decide which data points a channel has.
_STRUCTURAL_PARAMETERS: Final = frozenset({"CHANNEL_OPERATION_MODE"})


def neutralize_values(*, data: dict[str, Any]) -> None:
    """Replace the reported values and settings of a loaded recording in place."""
    xml_rpc, json_rpc = data.get("xmlrpc", {}), data.get("jsonrpc", {})
    descriptions: dict[tuple[str, str], dict[str, Any]] = {}
    for params, responses in xml_rpc.get("getParamsetDescription", {}).items():
        address, paramset_key = ast.literal_eval(params)
        for response in _results(responses=responses):
            descriptions[(address, paramset_key)] = response

    for params, responses in xml_rpc.get("getParamset", {}).items():
        address, paramset_key = ast.literal_eval(params)
        for response in _results(responses=responses):
            for parameter, value in response.items():
                response[parameter] = _get_neutral_value(
                    parameter=parameter,
                    value=value,
                    description=descriptions.get((address, paramset_key), {}).get(parameter),
                )
    for params, responses in json_rpc.get("ReGa.runScript", {}).items():
        if "fetch_all_device_data" not in params:
            continue
        for response in _results(responses=responses):
            for name, value in response["result"].items():
                # Name of a data point: interface.address:channel.parameter
                _, address, parameter = unquote(name).split(".", 2)
                response["result"][name] = _get_neutral_value(
                    parameter=parameter,
                    value=value,
                    description=descriptions.get((address, "VALUES"), {}).get(parameter),
                )
    for responses in json_rpc.get("SysVar.getAll", {}).values():
        for response in _results(responses=responses):
            for sysvar in response["result"]:
                if sysvar["type"] == "NUMBER":
                    sysvar["value"] = sysvar["minValue"]
                elif sysvar["type"] == "LIST":
                    sysvar["value"] = "0"
                elif sysvar["type"] in {"ALARM", "LOGIC"} and sysvar["value"]:
                    sysvar["value"] = "false"
    for responses in json_rpc.get("Program.getAll", {}).values():
        for response in _results(responses=responses):
            for program in response["result"]:
                program["lastExecuteTime"] = _NEUTRAL_TIME


def _get_neutral_value(*, parameter: str, value: Any, description: dict[str, Any] | None) -> Any:
    """Return the default of the parameter in the type of the value, or the zero of that type without a default."""
    if parameter in _STRUCTURAL_PARAMETERS or value is None:
        return value
    if description is None or (default := description.get("DEFAULT")) is None:
        return type(value)()
    if isinstance(value, int) and isinstance(default, str):
        # An index into the value list
        return description["VALUE_LIST"].index(default) if default in description.get("VALUE_LIST", ()) else 0
    return type(value)(default)


def _results(*, responses: dict[str, Any]) -> Iterator[dict[str, Any]]:
    """Yield the responses that are no recorded error."""
    yield from (response for response in responses.values() if isinstance(response, dict))


def main() -> int:
    """Read the source, anonymize it and write the target."""
    parser = argparse.ArgumentParser(description="Anonymize a session recording.")
    parser.add_argument("source", type=Path)
    parser.add_argument("target", type=Path)
    parser.add_argument("--keep-addresses", action="store_true")
    parser.add_argument("--neutral-values", action="store_true")
    args = parser.parse_args()

    if args.target.exists():
        sys.exit(f"{args.target} exists")
    with zipfile.ZipFile(args.source) as zf:
        if len(names := [name for name in zf.namelist() if name.lower().endswith(".json")]) != 1:
            sys.exit(f"expected one JSON file in {args.source}, found {len(names)}")
        data = json.loads(zf.read(names[0]))

    anonymized = anonymize_session(data=data, keep_addresses=args.keep_addresses)
    if args.neutral_values:
        neutralize_values(data=anonymized)
    with zipfile.ZipFile(args.target, mode="x", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(f"{args.target.stem}.json", json.dumps(anonymized, ensure_ascii=False, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    sys.exit(main())
