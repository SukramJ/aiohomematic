# SPDX-License-Identifier: MIT
# Copyright (c) 2021-2026
"""Change the devices a backend lists."""

from collections.abc import Generator, Iterable
from contextlib import contextmanager
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

from aiohomematic.support.address import get_device_address


@contextmanager
def deleted_at_backend(*, central: Any, interface_id: str, addresses: Iterable[str]) -> Generator[AsyncMock]:
    """Let the backend list all cached devices except the given ones."""
    deleted = frozenset(addresses)
    listed = tuple(
        dev_desc
        for address, dev_desc in central.cache_coordinator.device_descriptions.get_device_descriptions(
            interface_id=interface_id
        ).items()
        if get_device_address(address=address) not in deleted
    )
    client = central.client_coordinator.get_client(interface_id=interface_id)
    with patch.object(
        client if isinstance(client, Mock) else type(client), "list_devices", new=AsyncMock(return_value=listed)
    ) as mock:
        yield mock
