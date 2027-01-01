# SPDX-License-Identifier: MIT
# Copyright (c) 2021-2026
"""
File system operations for aiohomematic.

Public API of this module is defined by __all__.
"""

import asyncio
from collections.abc import Callable
import contextlib
import os
from pathlib import Path
import re
import secrets
from typing import BinaryIO, Final

from aiohomematic import i18n
from aiohomematic.exceptions import AioHomematicException

__all__ = [
    "check_or_create_directory",
    "cleanup_script_for_session_recorder",
    "create_safe_file_name",
    "delete_file",
    "write_file_atomic",
]

_FILE_MODE: Final = 0o600
_MAX_FILE_NAME_LENGTH: Final = 100
_UNSAFE_FILE_NAME_CHARACTERS: Final = re.compile(r"[^A-Za-z0-9._ -]")


def create_safe_file_name(*, name: str) -> str:
    """
    Return the name reduced to characters that are safe in a file name.

    Letters, digits, dot, underscore, space and hyphen are kept, everything else
    (also path separators) becomes an underscore. The result needs a file extension.
    """
    return _UNSAFE_FILE_NAME_CHARACTERS.sub("_", name)[:_MAX_FILE_NAME_LENGTH] or "_"


def write_file_atomic(*, path: Path, write_func: Callable[[BinaryIO], None]) -> None:
    """
    Write a file that only its owner can read, and replace an existing one.

    The content goes to a new temporary file with a random name next to the target,
    which then takes the place of the target. After a failure the temporary file is
    removed and an existing target is unchanged. The content is on the disk before the
    name changes, so a power cut leaves the old file or the new one.
    """
    temp_path = path.with_name(f"{path.name}.{secrets.token_hex(8)}.tmp")
    # O_NOFOLLOW and O_BINARY do not exist on every platform.
    flags = (
        os.O_CREAT
        | os.O_EXCL
        | os.O_RDWR
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_BINARY", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    file_descriptor = os.open(temp_path, flags, _FILE_MODE)
    try:
        with os.fdopen(file_descriptor, "w+b") as file:
            write_func(file)
            file.flush()
            os.fsync(file.fileno())
        temp_path.replace(path)
    except BaseException:
        temp_path.unlink(missing_ok=True)
        raise
    _sync_directory(path=path.parent)


def _sync_directory(*, path: Path) -> None:
    """Write the directory entry of a replaced file to the disk, where the platform can do that."""
    # A directory cannot be opened on Windows, and some network file systems cannot sync one.
    with contextlib.suppress(OSError):
        directory = os.open(path, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)


def delete_file(directory: str, file_name: str) -> None:  # kwonly: disable
    """Delete the file. File can contain a wildcard."""
    dir_path = Path(directory)
    if dir_path.exists():
        real_directory = dir_path.resolve()
        for file_path in dir_path.glob(file_name):
            resolved = file_path.resolve()
            if resolved.is_relative_to(real_directory) and resolved.is_file():
                resolved.unlink()


def cleanup_script_for_session_recorder(*, script: str) -> str:
    """
    Cleanup the script for session recording.

    Keep only the first line (script name) and lines starting with '!# param:'.
    The first line contains the script identifier (e.g., '!# name: script.fn' or '!# script.fn').
    """

    if not (lines := script.splitlines()):
        return ""
    # Keep the first line (script name) and all param lines
    result = [lines[0]]
    result.extend(line for line in lines[1:] if line.startswith("!# param:"))
    return "\n".join(result)


def _check_or_create_directory_sync(*, directory: str) -> bool:
    """Check / create directory (internal sync implementation)."""
    if not directory:
        return False
    dir_path = Path(directory)
    if not dir_path.exists():
        try:
            dir_path.mkdir(mode=0o700, parents=True)
        except OSError as oserr:
            raise AioHomematicException(
                i18n.tr(
                    key="exception.support.check_or_create_directory.failed",
                    directory=directory,
                    reason=oserr.strerror,
                )
            ) from oserr
    return True


async def check_or_create_directory(*, directory: str) -> bool:
    """Check / create directory asynchronously."""
    return await asyncio.to_thread(_check_or_create_directory_sync, directory=directory)
