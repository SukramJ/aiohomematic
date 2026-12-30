# SPDX-License-Identifier: MIT
# Copyright (c) 2021-2026
"""
Feature overview of a central: which backend it talks to, what that backend offers, and how.

The curated feature catalog of openccu-data states what each system variant *can* offer on
each access path. This module derives what *this* central offers right now on the direct
path (aiohomematic): from the clients' backend model and interfaces, the per-interface
BackendCapabilities, the system information (``ccu_type``, ``is_ha_app``), the push/poll
configuration and the stored ValueChange probe result. A feature aiohomematic does not know
yet (a catalog newer than this code) falls back to the catalog cell of the own variant.

Public API
----------
- FeatureOverview: backend identification, runtime state per feature, the catalog
- FeatureState: runtime state of one feature
- FeatureUnlock: one hint what would make an unavailable feature available
- build_feature_overview: derive the overview from a central's runtime state
- detect_backend_variant: derive the catalog variant from the clients
"""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Final, Protocol

from openccu_data.feature_catalog import Feature, FeatureCatalog, feature_catalog, raw_feature_catalog

from aiohomematic.const import (
    PRIMARY_CLIENT_CANDIDATE_INTERFACES,
    Backend,
    BackendVariant,
    CCUType,
    FeatureDelivery,
    FeatureReason,
    FeatureUnlockKind,
    Interface,
    OptionalSettings,
    SystemInformation,
)

if TYPE_CHECKING:
    from aiohomematic.client.backends.capabilities import BackendCapabilities
    from aiohomematic.interfaces import ClientProtocol
    from aiohomematic.interfaces.central import CentralConfigProtocol

__all__ = [
    "DIRECT_PATH",
    "FeatureOverview",
    "FeatureState",
    "FeatureUnlock",
    "build_feature_overview",
    "detect_backend_variant",
]

# The catalog's access path of aiohomematic.
DIRECT_PATH: Final = "direct"
_LOOM_PATH: Final = "loom"
# Configuration names an unlock hint points at.
_CONFIG_PERIODIC_REFRESH: Final = "interfaces_requiring_periodic_refresh"
_CONFIG_PROGRAM_SCAN: Final = "enable_program_scan"
_CONFIG_SYSVAR_SCAN: Final = "enable_sysvar_scan"
_CAPABILITY_VALUE_CHANGE: Final = "valuechange"
_HOMEGEAR_MODELS: Final[frozenset[str]] = frozenset({Backend.HOMEGEAR, Backend.GODEVCCU})


@dataclass(frozen=True, kw_only=True, slots=True)
class FeatureUnlock:
    """Represent one hint what would make an unavailable feature available."""

    kind: FeatureUnlockKind
    value: str
    note: Mapping[str, str] | None = None

    def as_dict(self) -> dict[str, Any]:
        """Return the hint as a JSON-serialisable dict."""
        result: dict[str, Any] = {"kind": str(self.kind), "value": self.value}
        if self.note is not None:
            result["note"] = dict(self.note)
        return result


@dataclass(frozen=True, kw_only=True, slots=True)
class FeatureState:
    """Represent the runtime state of one catalog feature on this central."""

    key: str
    available: bool
    reason: FeatureReason | None
    delivery: FeatureDelivery
    poll_interval_s: int | None = None
    unlock: tuple[FeatureUnlock, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        """Return the state as a JSON-serialisable dict; ``poll_interval_s`` only when known."""
        result: dict[str, Any] = {
            "key": self.key,
            "available": self.available,
            "reason": None if self.reason is None else str(self.reason),
            "delivery": str(self.delivery),
            "unlock": [hint.as_dict() for hint in self.unlock],
        }
        if self.poll_interval_s is not None:
            result["poll_interval_s"] = self.poll_interval_s
        return result


@dataclass(frozen=True, kw_only=True, slots=True)
class FeatureOverview:
    """
    Represent what the connected backend is and what it offers, with the catalog to compare.

    ``variant`` is the catalog column of the own system, ``path`` the catalog access path
    (always ``direct``); the catalog carries the other columns and their requirements so a
    surface can show the own column next to the other variants.
    """

    backend: str | None
    variant: BackendVariant
    path: str
    ccu_type: CCUType
    is_ha_app: bool
    version: str
    interfaces: tuple[Interface, ...]
    polled_interfaces: tuple[Interface, ...]
    value_change_supported: bool | None
    features: tuple[FeatureState, ...]
    catalog: FeatureCatalog = field(repr=False)

    def as_dict(self) -> dict[str, Any]:
        """Return the overview as a JSON-serialisable dict, the catalog document included."""
        return {
            "backend": self.backend,
            "variant": str(self.variant),
            "path": self.path,
            "ccu_type": str(self.ccu_type),
            "is_ha_app": self.is_ha_app,
            "version": self.version,
            "interfaces": [str(interface) for interface in self.interfaces],
            "polled_interfaces": [str(interface) for interface in self.polled_interfaces],
            "value_change_supported": self.value_change_supported,
            "features": [state.as_dict() for state in self.features],
            "catalog": raw_feature_catalog(),
        }

    def get(self, *, key: str) -> FeatureState | None:
        """Return the state of the feature with ``key``, or None."""
        return next((state for state in self.features if state.key == key), None)


@dataclass(frozen=True, kw_only=True, slots=True)
class _Verdict:
    """Result of one runtime check."""

    available: bool
    reason: FeatureReason | None = None
    delivery: FeatureDelivery | None = None
    poll_interval_s: int | None = None
    unlock: tuple[FeatureUnlock, ...] = ()


class _Check(Protocol):
    """A runtime check of one catalog feature."""

    def __call__(self, *, ctx: _Context) -> _Verdict:
        """Return the verdict for the context."""


_AVAILABLE: Final = _Verdict(available=True)
_NOT_READY: Final = _Verdict(available=False, reason=FeatureReason.NOT_READY)
_NOT_SUPPORTED: Final = _Verdict(available=False, reason=FeatureReason.NOT_SUPPORTED_BY_SYSTEM)


@dataclass(frozen=True, kw_only=True, slots=True)
class _Context:
    """What the runtime checks read."""

    clients: tuple[ClientProtocol, ...]
    primary_client: ClientProtocol | None
    config: CentralConfigProtocol
    value_change_supported: bool | None

    def any_capability(self, *, check: Callable[[BackendCapabilities], bool]) -> bool:
        """Return if any client's capabilities pass ``check``."""
        return any(check(client.capabilities) for client in self.clients)

    def primary_capability(self, *, check: Callable[[BackendCapabilities], bool]) -> _Verdict:
        """Return the verdict for a capability of the primary client."""
        if self.primary_client is None:
            return _NOT_SUPPORTED
        return _AVAILABLE if check(self.primary_client.capabilities) else _NOT_SUPPORTED


def _sys_scan_interval(*, ctx: _Context) -> int:
    return ctx.config.schedule_timer_config.sys_scan_interval


def _check_sysvars(*, ctx: _Context) -> _Verdict:
    if ctx.primary_client is None:
        return _NOT_SUPPORTED
    if not ctx.config.enable_sysvar_scan:
        return _not_configured(name=_CONFIG_SYSVAR_SCAN)
    pushed = ctx.config.sysvar_value_change_enabled and ctx.value_change_supported is True
    return _Verdict(
        available=True,
        delivery=FeatureDelivery.HYBRID if pushed else FeatureDelivery.POLL,
        poll_interval_s=_sys_scan_interval(ctx=ctx),
    )


def _check_sysvars_push(*, ctx: _Context) -> _Verdict:
    if ctx.primary_client is None:
        return _NOT_SUPPORTED
    if not ctx.config.sysvar_value_change_enabled:
        # the setting only takes effect together with the system variable scan
        names = (
            (OptionalSettings.SYSVAR_VALUE_CHANGE,)
            if ctx.config.enable_sysvar_scan
            else (OptionalSettings.SYSVAR_VALUE_CHANGE, _CONFIG_SYSVAR_SCAN)
        )
        return _Verdict(
            available=False,
            reason=FeatureReason.NOT_CONFIGURED,
            unlock=tuple(FeatureUnlock(kind=FeatureUnlockKind.CONFIG, value=str(name)) for name in names),
        )
    if ctx.value_change_supported is None:
        return _NOT_READY
    if not ctx.value_change_supported:
        return _Verdict(
            available=False,
            reason=FeatureReason.PROBE_FAILED,
            unlock=(FeatureUnlock(kind=FeatureUnlockKind.CAPABILITY, value=_CAPABILITY_VALUE_CHANGE),),
        )
    return _AVAILABLE


def _check_programs(*, ctx: _Context) -> _Verdict:
    if (verdict := ctx.primary_capability(check=lambda c: c.programs)) is not _AVAILABLE:
        return verdict
    if not ctx.config.enable_program_scan:
        return _not_configured(name=_CONFIG_PROGRAM_SCAN)
    return _Verdict(available=True, poll_interval_s=_sys_scan_interval(ctx=ctx))


def _check_hub_polled(*, check: Callable[[BackendCapabilities], bool]) -> _Check:
    def _check(*, ctx: _Context) -> _Verdict:
        if (verdict := ctx.primary_capability(check=check)) is not _AVAILABLE:
            return verdict
        return _Verdict(available=True, poll_interval_s=_sys_scan_interval(ctx=ctx))

    return _check


def _check_system_update(*, ctx: _Context) -> _Verdict:
    # the hub reads the update info only where the system information says so (model/hub/hub.py)
    if ctx.primary_client is None or not ctx.primary_client.system_information.has_system_update:
        return _NOT_SUPPORTED
    if not ctx.primary_client.capabilities.system_update_info:
        return _NOT_SUPPORTED
    return _Verdict(available=True, poll_interval_s=ctx.config.schedule_timer_config.system_update_check_interval)


def _check_any(*, check: Callable[[BackendCapabilities], bool]) -> _Check:
    def _check(*, ctx: _Context) -> _Verdict:
        return _AVAILABLE if ctx.any_capability(check=check) else _NOT_SUPPORTED

    return _check


def _check_primary(*, check: Callable[[BackendCapabilities], bool]) -> _Check:
    def _check(*, ctx: _Context) -> _Verdict:
        return ctx.primary_capability(check=check)

    return _check


def _check_device_values_push(*, ctx: _Context) -> _Verdict:
    pushed = [client for client in ctx.clients if client.capabilities.push_updates]
    interval = ctx.config.schedule_timer_config.periodic_refresh_interval
    if not pushed:
        return _Verdict(
            available=False,
            reason=FeatureReason.NOT_CONFIGURED,
            delivery=FeatureDelivery.POLL,
            poll_interval_s=interval,
            unlock=(FeatureUnlock(kind=FeatureUnlockKind.CONFIG, value=_CONFIG_PERIODIC_REFRESH),),
        )
    if len(pushed) < len(ctx.clients):
        return _Verdict(available=True, delivery=FeatureDelivery.HYBRID, poll_interval_s=interval)
    return _AVAILABLE


def _check_connectivity(*, ctx: _Context) -> _Verdict:
    return _Verdict(available=True, poll_interval_s=ctx.config.schedule_timer_config.metrics_refresh_interval)


def _not_configured(*, name: str) -> _Verdict:
    return _Verdict(
        available=False,
        reason=FeatureReason.NOT_CONFIGURED,
        unlock=(FeatureUnlock(kind=FeatureUnlockKind.CONFIG, value=name),),
    )


def _always(*, ctx: _Context) -> _Verdict:
    return _AVAILABLE


def _never(*, ctx: _Context) -> _Verdict:
    return _NOT_SUPPORTED


# Runtime checks per catalog key; each runs only when at least one client exists. A key
# without a check falls back to the catalog cell of the own variant.
_CHECKS: Final[Mapping[str, _Check]] = MappingProxyType(
    {
        "hub.sysvars": _check_sysvars,
        "hub.sysvars.push": _check_sysvars_push,
        "hub.sysvars.change_time": _never,
        "hub.programs": _check_programs,
        "hub.alarm_messages": _check_hub_polled(check=lambda c: c.alarm_messages),
        "hub.inbox": _check_hub_polled(check=lambda c: c.inbox_devices),
        "hub.service_messages": _check_hub_polled(check=lambda c: c.service_messages),
        "hub.service_messages.ack": _check_primary(check=lambda c: c.service_messages),
        "hub.service_messages.suppress": _check_primary(check=lambda c: c.service_messages),
        "hub.system_update": _check_system_update,
        # firmware_update_trigger is cleared when the system has no system update (client/backends/ccu.py)
        "hub.system_update.install": _check_primary(check=lambda c: c.firmware_update_trigger),
        # backup is cleared when the system has no backup (client/backends/ccu.py)
        "system.backup.create": _check_primary(check=lambda c: c.backup),
        "system.backup.restore": _never,
        "system.reboot": _never,
        "system.poweroff": _never,
        "system.recovery_mode": _never,
        "system.safe_mode": _never,
        "system.position": _never,
        "system.auth_delegation": _never,
        "device.control": _always,
        "device.configure": _always,
        "device.admin": _never,
        "device.firmware_update": _check_any(check=lambda c: c.device_firmware_update),
        "device.firmware_files": _never,
        "device.communication_test": _never,
        "device.rename": _check_primary(check=lambda c: c.rename),
        "device.values.push": _check_device_values_push,
        "device.links": _check_any(check=lambda c: c.linking),
        "device.paramsets": _always,
        "device.schedules": _always,
        "taxonomy.read": _check_primary(check=lambda c: c.rooms or c.functions),
        "taxonomy.assign": _never,
        "taxonomy.edit": _never,
        "taxonomy.tree": _never,
        "heating_groups.read": _never,
        "heating_groups.write": _never,
        "install_mode": _check_any(check=lambda c: c.install_mode),
        "install_mode.local": _never,
        "radio.duty_cycle": _never,
        "connectivity": _check_connectivity,
        "loom.alarm": _never,
        "loom.matter_bridge": _never,
        "loom.mqtt": _never,
        "loom.measurements": _never,
        "loom.mcp": _never,
        "loom.webhook": _never,
    }
)


def detect_backend_variant(
    *, clients: Sequence[ClientProtocol], system_information: SystemInformation
) -> BackendVariant:
    """
    Return the catalog variant of the system the clients talk to.

    A Homegear backend (also godevccu in Homegear mode, same backend and capabilities) is
    HOMEGEAR. Clients on JSON-RPC-only interfaces alone (CCU-Jack, CUxD) are CCU_JACK: the
    backend model reads "CCU" there, but without an XML-RPC client the central has the
    JSON-RPC feature set. Otherwise ``ccu_type`` and ``is_ha_app`` decide.
    """
    if not clients:
        return BackendVariant.UNKNOWN
    if any(client.model in _HOMEGEAR_MODELS for client in clients):
        return BackendVariant.HOMEGEAR
    if not any(client.interface in PRIMARY_CLIENT_CANDIDATE_INTERFACES for client in clients):
        return BackendVariant.CCU_JACK
    match system_information.ccu_type:
        case CCUType.OPENCCU:
            return BackendVariant.OPENCCU_HA_APP if system_information.is_ha_app else BackendVariant.OPENCCU
        case CCUType.CCU:
            return BackendVariant.CCU
        case CCUType.OPENCCU_LITE:
            return BackendVariant.OPENCCU_LITE
        case _:
            return BackendVariant.UNKNOWN


def build_feature_overview(
    *,
    clients: Sequence[ClientProtocol],
    primary_client: ClientProtocol | None,
    config: CentralConfigProtocol,
    value_change_supported: bool | None,
    catalog: FeatureCatalog | None = None,
) -> FeatureOverview:
    """Return the feature overview for the given runtime state."""
    catalog = catalog or feature_catalog()
    system_information = primary_client.system_information if primary_client else SystemInformation()
    variant = detect_backend_variant(clients=clients, system_information=system_information)
    ctx = _Context(
        clients=tuple(clients),
        primary_client=primary_client,
        config=config,
        value_change_supported=value_change_supported if config.sysvar_value_change_enabled else None,
    )
    interfaces = tuple(sorted({client.interface for client in clients}))
    return FeatureOverview(
        backend=(primary_client or clients[0]).model if clients else None,
        variant=variant,
        path=DIRECT_PATH,
        ccu_type=system_information.ccu_type,
        is_ha_app=system_information.is_ha_app,
        version=system_information.version,
        interfaces=interfaces,
        polled_interfaces=tuple(
            sorted({client.interface for client in clients if not client.capabilities.push_updates})
        ),
        value_change_supported=ctx.value_change_supported,
        features=tuple(
            _feature_state(feature=feature, ctx=ctx, variant=variant, catalog=catalog) for feature in catalog.features
        ),
        catalog=catalog,
    )


def _feature_state(
    *, feature: Feature, ctx: _Context, variant: BackendVariant, catalog: FeatureCatalog
) -> FeatureState:
    """Return the runtime state of one catalog feature."""
    delivery = FeatureDelivery(feature.delivery)
    if not ctx.clients:
        return FeatureState(key=feature.key, available=False, reason=FeatureReason.NOT_READY, delivery=delivery)
    if (check := _CHECKS.get(feature.key)) is not None:
        verdict = check(ctx=ctx)
    else:
        verdict = _catalog_verdict(feature=feature, variant=variant)
    unlock = verdict.unlock
    if not verdict.available and verdict.reason != FeatureReason.NOT_READY:
        # a switch that is off is the whole answer; other systems are named only when this one lacks it
        unlock = _merge_unlock(
            first=unlock,
            second=_catalog_unlock(
                feature=feature,
                variant=variant,
                catalog=catalog,
                own_requirements_only=verdict.reason == FeatureReason.NOT_CONFIGURED,
            ),
        )
    return FeatureState(
        key=feature.key,
        available=verdict.available,
        reason=None if verdict.available else verdict.reason,
        delivery=verdict.delivery or delivery,
        poll_interval_s=verdict.poll_interval_s,
        unlock=() if verdict.available else unlock,
    )


def _catalog_verdict(*, feature: Feature, variant: BackendVariant) -> _Verdict:
    """Return the verdict of the own catalog cell, for a key without a runtime check."""
    if (cell := feature.support.get(f"{variant}/{DIRECT_PATH}")) is None:
        return _NOT_SUPPORTED
    return _AVAILABLE if cell.status == "supported" else _NOT_SUPPORTED


def _catalog_unlock(
    *, feature: Feature, variant: BackendVariant, catalog: FeatureCatalog, own_requirements_only: bool
) -> tuple[FeatureUnlock, ...]:
    """
    Return the catalog's hints for an unavailable feature.

    The requirements of the own conditional cell first; unless ``own_requirements_only``, then
    the loom path if it offers the feature on the own variant, then every other variant whose
    direct cell offers it.
    """
    hints: list[FeatureUnlock] = []
    own_direct = feature.support.get(f"{variant}/{DIRECT_PATH}")
    if own_direct is not None and own_direct.status == "conditional":
        hints.extend(
            FeatureUnlock(kind=FeatureUnlockKind(req.kind), value=req.value, note=req.note)
            for req in own_direct.requires
        )
    if own_requirements_only:
        return tuple(hints)
    own_loom = feature.support.get(f"{variant}/{_LOOM_PATH}")
    if own_loom is not None and own_loom.status != "unsupported":
        hints.append(FeatureUnlock(kind=FeatureUnlockKind.PATH, value=_LOOM_PATH))
    for other in catalog.variants:
        if other == variant:
            continue
        cell = feature.support.get(f"{other}/{DIRECT_PATH}")
        if cell is not None and cell.status != "unsupported":
            hints.append(FeatureUnlock(kind=FeatureUnlockKind.VARIANT, value=other))
    return tuple(hints)


def _merge_unlock(*, first: tuple[FeatureUnlock, ...], second: tuple[FeatureUnlock, ...]) -> tuple[FeatureUnlock, ...]:
    """
    Return ``first`` followed by the hints of ``second`` not already named (kind and value).

    A hint of ``first`` that ``second`` names with a note takes the note.
    """
    by_key = {(hint.kind, hint.value): hint for hint in second}
    merged = tuple(
        by_key[key] if (key := (hint.kind, hint.value)) in by_key and hint.note is None else hint for hint in first
    )
    seen = {(hint.kind, hint.value) for hint in first}
    return merged + tuple(hint for hint in second if (hint.kind, hint.value) not in seen)
