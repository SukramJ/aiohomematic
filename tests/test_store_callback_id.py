# SPDX-License-Identifier: MIT
# Copyright (c) 2021-2026
"""Tests for the callback id store."""

from pathlib import Path
import re
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from aiohomematic.async_support import Looper
from aiohomematic.const import FILE_CALLBACK_ID, FILE_SESSION_RECORDER
from aiohomematic.store import LocalStorageFactory
from aiohomematic.store.persistent import CallbackIdStore

INTERFACE_ID = "my-central-HmIP-RF"


def _store(*, storage: Any, use_caches: bool = True) -> CallbackIdStore:
    return CallbackIdStore(
        storage=storage, config_provider=SimpleNamespace(config=SimpleNamespace(use_caches=use_caches))
    )


def _storage(*, path: Path, central_name: str = "my-central") -> Any:
    return LocalStorageFactory(
        base_directory=str(path), central_name=central_name, task_scheduler=Looper()
    ).create_storage(key=FILE_CALLBACK_ID, sub_directory="cache")


async def test_id_is_kept_across_restarts(tmp_path: Path) -> None:
    """A new process registers with the id of the previous one."""
    first = _store(storage=_storage(path=tmp_path))
    await first.ensure_ready()
    second = _store(storage=_storage(path=tmp_path))
    await second.ensure_ready()
    assert first.get_callback_id(interface_id=INTERFACE_ID) == second.get_callback_id(interface_id=INTERFACE_ID)


async def test_centrals_have_different_ids(tmp_path: Path) -> None:
    """The ids of one central do not reveal those of another one."""
    first = _store(storage=_storage(path=tmp_path, central_name="one"))
    second = _store(storage=_storage(path=tmp_path, central_name="two"))
    await first.ensure_ready()
    await second.ensure_ready()
    callback_id = first.get_callback_id(interface_id=INTERFACE_ID)
    assert first.get_interface_id(callback_id=callback_id) == INTERFACE_ID
    assert second.get_interface_id(callback_id=callback_id) is None


def test_form_of_the_id() -> None:
    """Rfd keeps "<url><tab><id>" in a line of at most 255 characters."""
    callback_id = _store(storage=MagicMock()).get_callback_id(interface_id=INTERFACE_ID)
    assert re.fullmatch(rf"{INTERFACE_ID}-[0-9a-f]{{16}}", callback_id)


@pytest.mark.parametrize("callback_id", [INTERFACE_ID, "", "-", f"{INTERFACE_ID}-", f"{INTERFACE_ID}-ü\ud800"])
def test_other_ids(callback_id: str) -> None:
    """Anything without the suffix is not an id of this central."""
    assert _store(storage=MagicMock()).get_interface_id(callback_id=callback_id) is None


async def test_unusable_content_is_replaced() -> None:
    """A damaged file does not lead to a predictable id."""
    storage = MagicMock(load=AsyncMock(return_value={"suffix": ""}), save=AsyncMock())
    store = _store(storage=storage)
    await store.ensure_ready()
    assert re.fullmatch(r".*-[0-9a-f]{16}", store.get_callback_id(interface_id=INTERFACE_ID))
    storage.save.assert_awaited_once()


async def test_unavailable_storage() -> None:
    """Without a usable storage the id of the process is used."""
    storage = MagicMock(load=AsyncMock(side_effect=OSError), save=AsyncMock(side_effect=OSError))
    store = _store(storage=storage)
    callback_id = store.get_callback_id(interface_id=INTERFACE_ID)
    await store.ensure_ready()
    assert store.get_callback_id(interface_id=INTERFACE_ID) == callback_id


async def test_without_caches() -> None:
    """Without caches nothing is read or written."""
    storage = MagicMock(load=AsyncMock(), save=AsyncMock())
    store = _store(storage=storage, use_caches=False)
    await store.ensure_ready()
    storage.load.assert_not_called()
    storage.save.assert_not_called()


def test_file_name() -> None:
    """The id has its own file."""
    assert FILE_CALLBACK_ID != FILE_SESSION_RECORDER
