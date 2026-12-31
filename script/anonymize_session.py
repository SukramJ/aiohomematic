#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
# Copyright (c) 2021-2026
"""
Anonymize a session recording that was saved without it.

Usage::

    PYTHONPATH=. python script/anonymize_session.py SOURCE.zip TARGET.zip [--keep-addresses]

SOURCE is a ZIP archive written by the session recorder. What is replaced is described in
aiohomematic/store/session_anonymizer.py. With --keep-addresses the addresses of the
recorded devices stay, for a recording whose addresses are random already and which tests
reference by address.
"""

import argparse
import json
from pathlib import Path
import sys
import zipfile

from aiohomematic.store.session_anonymizer import anonymize_session


def main() -> int:
    """Read the source, anonymize it and write the target."""
    parser = argparse.ArgumentParser(description="Anonymize a session recording.")
    parser.add_argument("source", type=Path)
    parser.add_argument("target", type=Path)
    parser.add_argument("--keep-addresses", action="store_true")
    args = parser.parse_args()

    if args.target.exists():
        sys.exit(f"{args.target} exists")
    with zipfile.ZipFile(args.source) as zf:
        if len(names := [name for name in zf.namelist() if name.lower().endswith(".json")]) != 1:
            sys.exit(f"expected one JSON file in {args.source}, found {len(names)}")
        data = json.loads(zf.read(names[0]))

    anonymized = anonymize_session(data=data, keep_addresses=args.keep_addresses)
    with zipfile.ZipFile(args.target, mode="x", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(f"{args.target.stem}.json", json.dumps(anonymized, ensure_ascii=False, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    sys.exit(main())
