# SPDX-License-Identifier: MIT
# Copyright (c) 2021-2026
"""
Callback id store for the registration with the backend.

The backend sends back the id given to ``init()`` with every callback, and this id
is the only thing that tells the callbacks of a registration apart from any other
request. It is therefore not derived from the configuration alone: it carries a
random suffix that belongs to the central.

- Interface id (``<central name>-<interface>``): used everywhere inside the library
  and in its public API.
- Callback id (``<interface id>-<suffix>``): used only between the library and the
  backend, i.e. in ``init()`` and ``ping()`` and in the callbacks.

The suffix is kept in the storage, so that a registration that outlives this process
is replaced by the next one. Without caches, or when the storage cannot be used, the
suffix is valid for the lifetime of the store.

Public API
----------
- CallbackIdStore: Translate between interface ids and callback ids
"""

import hmac
import re
import secrets
from typing import TYPE_CHECKING, Any, Final

from aiohomematic.store.persistent.base import BasePersistentCache

if TYPE_CHECKING:
    from aiohomematic.interfaces import ConfigProviderProtocol
    from aiohomematic.store.storage import StorageProtocol

_KEY_SUFFIX: Final = "suffix"
_SUFFIX_BYTES: Final = 8
_SUFFIX_PATTERN: Final = re.compile(rf"[0-9a-f]{{{_SUFFIX_BYTES * 2}}}")


class CallbackIdStore(BasePersistentCache):
    """Translate between interface ids and the ids used towards the backend."""

    __slots__ = ("_ready", "_suffix")

    def __init__(
        self,
        *,
        storage: StorageProtocol,
        config_provider: ConfigProviderProtocol,
    ) -> None:
        """Initialize the store with a suffix for this process."""
        super().__init__(storage=storage, config_provider=config_provider)
        self._suffix: str = secrets.token_hex(_SUFFIX_BYTES)
        self._ready: bool = False

    async def ensure_ready(self) -> None:
        """
        Take the stored suffix, or store the one of this process.

        Must run before the first registration. The suffix does not change afterwards.
        """
        if self._ready:
            return
        self._ready = True
        if not self._config_provider.config.use_caches:
            return
        await self.load()
        if self._content.get(_KEY_SUFFIX) != self._suffix:
            self._content[_KEY_SUFFIX] = self._suffix
            await self.save()

    def get_callback_id(self, *, interface_id: str) -> str:
        """Return the id to register the interface with at the backend."""
        return f"{interface_id}-{self._suffix}"

    def get_interface_id(self, *, callback_id: str) -> str | None:
        """Return the interface id a callback belongs to, None if the id is not one of this central."""
        interface_id, _, suffix = callback_id.rpartition("-")
        if interface_id and hmac.compare_digest(
            suffix.encode(encoding="utf-8", errors="replace"), self._suffix.encode(encoding="utf-8")
        ):
            return interface_id
        return None

    def _create_empty_content(self) -> dict[str, Any]:
        """Create empty content structure."""
        return {}

    def _process_loaded_content(self, *, data: dict[str, Any]) -> None:
        """Take the stored suffix, if it is a valid one."""
        if isinstance(suffix := data.get(_KEY_SUFFIX), str) and _SUFFIX_PATTERN.fullmatch(suffix):
            self._suffix = suffix
