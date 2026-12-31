# SPDX-License-Identifier: MIT
# Copyright (c) 2021-2026
"""Tests for the installer of the godevccu simulator binary."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
import shutil
import subprocess

import pytest

REPO_ROOT = Path(__file__).parent.parent
VERSION = "v9.9.9"
BINARY = b"the simulator"
ASSETS = [f"godevccu-{VERSION}-{target}" for target in ("linux-amd64", "linux-arm64", "darwin-amd64", "darwin-arm64")]

# Stands in for curl: writes the served binary, or for a ".sha256" URL the checksum of that binary, as a
# release would carry it.
FAKE_CURL = """\
#!/usr/bin/env bash
while [ $# -gt 0 ]; do
  case "$1" in
    -o) out="$2"; shift ;;
    https://*) url="$1" ;;
  esac
  shift
done
case "$url" in
  *.sha256) echo "${SERVED_SHA256}  $(basename "${url%.sha256}")" > "$out" ;;
  *) printf '%s' "$SERVED_BINARY" > "$out" ;;
esac
"""


def _install(*, root: Path, checksums: str, served: bytes = BINARY) -> subprocess.CompletedProcess[str]:
    """Run the installer in a copy of the files it needs, with curl replaced."""
    (root / "script").mkdir()
    shutil.copy(REPO_ROOT / "script" / "install_godevccu.sh", root / "script")
    (root / ".godevccu-version").write_text(f"{VERSION}\n", encoding="utf-8")
    (root / ".godevccu-checksums").write_text(checksums, encoding="utf-8")
    fake_bin = root / "bin"
    fake_bin.mkdir()
    curl = fake_bin / "curl"
    curl.write_text(FAKE_CURL, encoding="utf-8")
    curl.chmod(0o755)
    return subprocess.run(  # noqa: S603
        [str(root / "script" / "install_godevccu.sh")],
        capture_output=True,
        text=True,
        check=False,
        env={
            **os.environ,
            "PATH": f"{fake_bin}{os.pathsep}{os.environ['PATH']}",
            "SERVED_BINARY": served.decode(),
            "SERVED_SHA256": hashlib.sha256(served).hexdigest(),
        },
    )


def _checksums(*, assets: list[str]) -> str:
    digest = hashlib.sha256(BINARY).hexdigest()
    return "".join(f"{digest}  {asset}\n" for asset in assets)


class TestInstallGodevccu:
    """The binary is accepted by the checksum in this repository only."""

    def test_binary_with_pinned_checksum_is_installed(self, tmp_path: Path) -> None:
        """A binary that matches the pinned checksum is installed and executable."""
        result = _install(root=tmp_path, checksums=_checksums(assets=ASSETS))

        assert result.returncode == 0, result.stderr
        binary = tmp_path / ".godevccu" / "godevccu"
        assert binary.read_bytes() == BINARY
        assert os.access(binary, os.X_OK)

    def test_other_binary_is_refused(self, tmp_path: Path) -> None:
        """A changed binary is refused, even if the release carries a matching checksum for it."""
        result = _install(root=tmp_path, checksums=_checksums(assets=ASSETS), served=b"something else")

        assert result.returncode != 0
        assert not (tmp_path / ".godevccu" / "godevccu").exists()

    def test_repository_pins_every_platform_of_the_pinned_version(self) -> None:
        """The two pin files belong together."""
        version = (REPO_ROOT / ".godevccu-version").read_text(encoding="utf-8").strip()
        lines = (REPO_ROOT / ".godevccu-checksums").read_text(encoding="utf-8").splitlines()

        assert [line.split()[1] for line in lines] == [asset.replace(VERSION, version) for asset in ASSETS]
        assert all(len(line.split()[0]) == 64 for line in lines)

    @pytest.mark.parametrize("checksums", ["", _checksums(assets=["godevccu-v9.9.8-linux-amd64"])])
    def test_version_without_pinned_checksum_is_refused(self, tmp_path: Path, checksums: str) -> None:
        """A version whose checksums are not in the repository is not installed."""
        result = _install(root=tmp_path, checksums=checksums)

        assert result.returncode != 0
        assert ".godevccu-checksums" in result.stderr
        assert not (tmp_path / ".godevccu" / "godevccu").exists()
