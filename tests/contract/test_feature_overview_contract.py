# SPDX-License-Identifier: MIT
# Copyright (c) 2021-2026
"""
Contract tests for the feature overview (``central.feature_overview``).

STABILITY GUARANTEE
-------------------
These tests define the stable API contract for the feature overview the
Home Assistant integration and openccu-loom-client consume. Any change that
breaks these tests requires a MAJOR version bump.

The contract ensures that:
1. Every key of the openccu-data feature catalog has a runtime check (the catalog leads)
2. The enums carry the catalog's values verbatim (variants, deliveries, requirement kinds)
   and openccu-loom's four feature reasons
3. With the default capabilities each variant's runtime state matches its catalog cell,
   except for the deviations listed here
4. The JSON shape of a feature state is {key, available, reason, delivery, poll_interval_s?, unlock[]}
5. CentralUnit implements FeatureOverviewProviderProtocol

See ADR-0018 for architectural context.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Final

from openccu_data.feature_catalog import DELIVERIES, REQUIREMENT_KINDS, feature_catalog
import pytest

from aiohomematic.central import CentralUnit
from aiohomematic.central.feature_overview import _CHECKS, build_feature_overview
from aiohomematic.client.backends.capabilities import CCU_CAPABILITIES, HOMEGEAR_CAPABILITIES, JSON_CCU_CAPABILITIES
from aiohomematic.const import (
    Backend,
    BackendVariant,
    CCUType,
    FeatureDelivery,
    FeatureReason,
    FeatureUnlockKind,
    Interface,
    ScheduleTimerConfig,
    SystemInformation,
)
from aiohomematic.interfaces import CentralProtocol, FeatureOverviewProviderProtocol

# openccu-loom pkg/hmenum/feature.go, FeatureReason values.
_LOOM_REASONS: Final = frozenset({"not_supported_by_system", "missing_scope", "not_ready", "addon_not_running"})

# Runtime state that deviates from the catalog cell with the default capabilities:
# (variant, key) -> runtime availability. CCU-Jack values are polled unless the
# integration delivers them through MQTT (interfaces_requiring_periodic_refresh).
_KNOWN_DEVIATIONS: Final[dict[tuple[str, str], bool]] = {
    ("ccu_jack", "device.values.push"): False,
}


def _config() -> Any:
    return SimpleNamespace(
        enable_sysvar_scan=True,
        enable_program_scan=True,
        sysvar_value_change_enabled=True,
        schedule_timer_config=ScheduleTimerConfig(),
    )


def _client(*, interface: Interface, model: str, capabilities: Any, system_information: SystemInformation) -> Any:
    return SimpleNamespace(
        interface=interface, model=model, capabilities=capabilities, system_information=system_information
    )


def _ccu(*, system_information: SystemInformation) -> Any:
    capabilities = CCU_CAPABILITIES
    # as CcuBackend.initialize() adjusts them
    if not system_information.has_backup:
        capabilities = capabilities.model_copy(update={"backup": False})
    if not system_information.has_system_update:
        capabilities = capabilities.model_copy(update={"firmware_update_trigger": False})
    return _client(
        interface=Interface.HMIP_RF, model=Backend.CCU, capabilities=capabilities, system_information=system_information
    )


_SETUPS: Final[dict[str, tuple[Any, bool]]] = {
    "ccu": (_ccu(system_information=SystemInformation(ccu_type=CCUType.CCU)), False),
    "openccu": (_ccu(system_information=SystemInformation(ccu_type=CCUType.OPENCCU)), True),
    "openccu_ha_app": (_ccu(system_information=SystemInformation(ccu_type=CCUType.OPENCCU, is_ha_app=True)), True),
    "ccu_jack": (
        _client(
            interface=Interface.CCU_JACK,
            model=Backend.CCU,
            capabilities=JSON_CCU_CAPABILITIES.model_copy(update={"push_updates": False}),
            system_information=SystemInformation(),
        ),
        False,
    ),
    "homegear": (
        _client(
            interface=Interface.BIDCOS_RF,
            model=Backend.HOMEGEAR,
            capabilities=HOMEGEAR_CAPABILITIES,
            system_information=SystemInformation(),
        ),
        False,
    ),
}


class TestCatalogContract:
    """The overview follows the openccu-data catalog."""

    @pytest.mark.parametrize("variant", sorted(_SETUPS))
    def test_default_capabilities_match_catalog(self, variant: str) -> None:
        """With default capabilities every supported/unsupported cell matches, bar the listed deviations."""
        client, probe = _SETUPS[variant]
        overview = build_feature_overview(
            clients=[client],
            primary_client=client if client.interface != Interface.CCU_JACK else None,
            config=_config(),
            value_change_supported=probe,
        )
        assert overview.variant == variant
        mismatches = {}
        for feature in feature_catalog().features:
            if (status := feature.support[f"{variant}/direct"].status) == "conditional":
                continue
            state = overview.get(key=feature.key)
            assert state is not None
            if state.available != (status == "supported"):
                mismatches[(variant, feature.key)] = state.available
        # Subset, not equality: once openccu-data marks a listed cell conditional, the
        # deviation disappears without breaking this test on an unpinned openccu-data.
        assert mismatches.items() <= _KNOWN_DEVIATIONS.items()

    def test_enum_values_match_catalog_and_loom(self) -> None:
        """Variants, deliveries and requirement kinds are the catalog's; reasons are loom's four plus two."""
        assert {v.value for v in BackendVariant} - {"unknown"} == set(feature_catalog().variants)
        assert {d.value for d in FeatureDelivery} == DELIVERIES
        assert {k.value for k in FeatureUnlockKind} >= REQUIREMENT_KINDS
        assert {r.value for r in FeatureReason} == _LOOM_REASONS | {"not_configured", "probe_failed"}

    def test_every_catalog_key_has_a_runtime_check(self) -> None:
        """A key the catalog adds needs a runtime check here; no check outlives its key."""
        assert set(_CHECKS) == set(feature_catalog().keys)


class TestShapeContract:
    """The JSON shape consumers read."""

    def test_central_unit_provides_overview(self) -> None:
        """CentralUnit and CentralProtocol carry the provider protocol."""
        assert FeatureOverviewProviderProtocol in CentralUnit.__mro__
        assert FeatureOverviewProviderProtocol in CentralProtocol.__mro__

    def test_feature_state_shape(self) -> None:
        """Required keys always, poll_interval_s only when known."""
        client, _ = _SETUPS["openccu"]
        data = build_feature_overview(
            clients=[client], primary_client=client, config=_config(), value_change_supported=None
        ).as_dict()
        assert set(data) == {
            "backend",
            "variant",
            "path",
            "ccu_type",
            "is_ha_app",
            "version",
            "interfaces",
            "polled_interfaces",
            "value_change_supported",
            "features",
            "catalog",
        }
        for feature in data["features"]:
            assert (
                {"key", "available", "reason", "delivery", "unlock"}
                <= set(feature)
                <= {
                    "key",
                    "available",
                    "reason",
                    "delivery",
                    "poll_interval_s",
                    "unlock",
                }
            )
