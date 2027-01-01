# SPDX-License-Identifier: MIT
# Copyright (c) 2021-2026
"""A damaged archive of openccu-data costs its texts, not the devices."""

import gzip
from pathlib import Path

import pytest

from aiohomematic import ccu_translations, easymode_data

_ARCHIVE = gzip.compress(b'{"channel_metadata": {}, "parameters_en": {"level": "Level"}}' * 50)


@pytest.mark.parametrize(
    "content",
    [
        pytest.param(_ARCHIVE[: len(_ARCHIVE) // 2], id="cut"),
        pytest.param(_ARCHIVE[:12] + b"\xff" * 20 + _ARCHIVE[32:], id="overwritten"),
        pytest.param(b"", id="empty"),
        pytest.param(gzip.compress(b"\xff\xfe{"), id="no-text"),
        pytest.param(None, id="missing"),
    ],
)
def test_damaged_archive(
    content: bytes | None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Each lookup answers without a text, and the log names the file."""
    for module, name in (
        (ccu_translations, ccu_translations._EXTRACT_ARCHIVE_FILENAME),
        (easymode_data, easymode_data._ARCHIVE_FILENAME),
    ):
        if content is not None:
            (tmp_path / name).write_bytes(content)
        monkeypatch.setattr(module, "files", lambda _package: tmp_path)

    translations = ccu_translations._TranslationStore()
    assert translations.get(category="parameters", locale="en") == {}
    easymodes = type(easymode_data._store)()
    easymodes.ensure_loaded()
    assert easymodes.get_channel_metadata(channel_type="SWITCH") is None
    warnings = [record.getMessage() for record in caplog.records if record.levelname == "WARNING"]
    assert len(warnings) == 2
