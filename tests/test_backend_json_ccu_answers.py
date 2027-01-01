# SPDX-License-Identifier: MIT
# Copyright (c) 2021-2026
"""The JSON-RPC backend tells a refusal from a missing answer: only a refusal leaves a paramset out."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

from aiohttp import ClientError
import pytest

from aiohomematic.client.backends import JsonCcuBackend
from aiohomematic.const import Interface, ParamsetKey
from aiohomematic.exceptions import BaseHomematicException, ClientException, NoConnectionException


@pytest.mark.parametrize(
    ("cause", "is_present", "expected"),
    [
        (None, AsyncMock(return_value=True), None),
        (None, AsyncMock(return_value=False), NoConnectionException),
        (None, AsyncMock(side_effect=ClientException("no answer")), NoConnectionException),
        (ClientError("refused"), AsyncMock(return_value=True), NoConnectionException),
    ],
    ids=["refusal", "interface process down", "nothing answers", "connection failed"],
)
async def test_paramset_description(
    cause: Exception | None, is_present: AsyncMock, expected: type[BaseHomematicException] | None
) -> None:
    """The caller asks again later if nobody answered."""
    error = ClientException("error")
    error.__cause__ = cause
    backend = JsonCcuBackend(
        interface=Interface.CUXD,
        interface_id="ccu-CUxD",
        json_rpc=MagicMock(get_paramset_description=AsyncMock(side_effect=error), is_present=is_present),
        paramset_provider=MagicMock(),
        has_push_updates=False,
    )
    request = backend.get_paramset_description(channel_address="CUX2801001:1", paramset_key=ParamsetKey.VALUES)
    if expected is None:
        assert await request is None
        return
    with pytest.raises(expected):
        await request
