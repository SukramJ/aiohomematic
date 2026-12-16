"""Unit tests for the feature overview (aiohomematic.central.feature_overview) with fake clients."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

from openccu_data.feature_catalog import feature_catalog
import pytest

from aiohomematic.central import FeatureOverview, FeatureState
from aiohomematic.central.feature_overview import build_feature_overview, detect_backend_variant
from aiohomematic.client.backends.capabilities import (
    CCU_CAPABILITIES,
    HOMEGEAR_CAPABILITIES,
    JSON_CCU_CAPABILITIES,
    BackendCapabilities,
)
from aiohomematic.const import (
    Backend,
    BackendVariant,
    CCUType,
    FeatureDelivery,
    FeatureReason,
    FeatureUnlockKind,
    Interface,
    OptionalSettings,
    ScheduleTimerConfig,
    SystemInformation,
)


def _client(
    *,
    interface: Interface,
    model: str = Backend.CCU,
    capabilities: BackendCapabilities = CCU_CAPABILITIES,
    system_information: SystemInformation | None = None,
) -> Any:
    return SimpleNamespace(
        interface=interface,
        model=model,
        capabilities=capabilities,
        system_information=system_information or SystemInformation(),
    )


def _config(
    *,
    enable_sysvar_scan: bool = True,
    enable_program_scan: bool = True,
    sysvar_value_change_enabled: bool = False,
) -> Any:
    return SimpleNamespace(
        enable_sysvar_scan=enable_sysvar_scan,
        enable_program_scan=enable_program_scan,
        sysvar_value_change_enabled=sysvar_value_change_enabled,
        schedule_timer_config=ScheduleTimerConfig(),
    )


def _openccu(*, is_ha_app: bool = False) -> SystemInformation:
    return SystemInformation(ccu_type=CCUType.OPENCCU, is_ha_app=is_ha_app, version="3.89.14.20261204")


def _ccu_client(*, system_information: SystemInformation, push: bool = True) -> Any:
    capabilities = CCU_CAPABILITIES.model_copy(update={"push_updates": push})
    # mirror CcuBackend.initialize(): backup and the update trigger follow the system information
    if not system_information.has_backup:
        capabilities = capabilities.model_copy(update={"backup": False})
    if not system_information.has_system_update:
        capabilities = capabilities.model_copy(update={"firmware_update_trigger": False})
    return _client(interface=Interface.HMIP_RF, capabilities=capabilities, system_information=system_information)


def _overview(
    *, clients: list[Any], config: Any | None = None, value_change_supported: bool | None = None
) -> FeatureOverview:
    primary = next((c for c in clients if c.interface == Interface.HMIP_RF or c.interface == Interface.BIDCOS_RF), None)
    return build_feature_overview(
        clients=clients,
        primary_client=primary,
        config=config or _config(),
        value_change_supported=value_change_supported,
    )


def _state(overview: FeatureOverview, key: str) -> FeatureState:
    state = overview.get(key=key)
    assert state is not None, key
    return state


def _unlock(state: FeatureState) -> list[tuple[str, str]]:
    return [(str(hint.kind), hint.value) for hint in state.unlock]


class TestDetectBackendVariant:
    """The catalog variant follows backend model, interfaces and system information."""

    @pytest.mark.parametrize(
        ("system_information", "expected"),
        [
            (SystemInformation(ccu_type=CCUType.CCU), BackendVariant.CCU),
            (SystemInformation(ccu_type=CCUType.OPENCCU), BackendVariant.OPENCCU),
            (SystemInformation(ccu_type=CCUType.OPENCCU, is_ha_app=True), BackendVariant.OPENCCU_HA_APP),
            (SystemInformation(ccu_type=CCUType.OPENCCU_LITE), BackendVariant.OPENCCU_LITE),
            (SystemInformation(), BackendVariant.UNKNOWN),
        ],
    )
    def test_ccu_type_decides_for_xml_rpc_clients(
        self, system_information: SystemInformation, expected: BackendVariant
    ) -> None:
        """With an XML-RPC client the ccu_type and is_ha_app decide."""
        clients = [_client(interface=Interface.HMIP_RF), _client(interface=Interface.CUXD)]
        assert detect_backend_variant(clients=clients, system_information=system_information) == expected

    @pytest.mark.parametrize("model", [Backend.HOMEGEAR, Backend.GODEVCCU])
    def test_homegear_backend(self, model: str) -> None:
        """A Homegear backend (godevccu in Homegear mode too) is the homegear variant."""
        clients = [_client(interface=Interface.BIDCOS_RF, model=model, capabilities=HOMEGEAR_CAPABILITIES)]
        assert (
            detect_backend_variant(clients=clients, system_information=SystemInformation()) == BackendVariant.HOMEGEAR
        )

    def test_json_only_clients_are_ccu_jack(self) -> None:
        """CCU-Jack reports model CCU, yet JSON-RPC-only clients are the ccu_jack variant."""
        clients = [
            _client(interface=Interface.CCU_JACK, capabilities=JSON_CCU_CAPABILITIES),
            _client(interface=Interface.CUXD, capabilities=JSON_CCU_CAPABILITIES),
        ]
        assert all(c.model == Backend.CCU for c in clients)
        assert (
            detect_backend_variant(clients=clients, system_information=SystemInformation()) == BackendVariant.CCU_JACK
        )

    def test_no_clients_is_unknown(self) -> None:
        """Nothing connected yet: unknown."""
        assert detect_backend_variant(clients=[], system_information=_openccu()) == BackendVariant.UNKNOWN


class TestFeatureOverview:
    """Runtime state per catalog feature."""

    def test_backup_and_system_update(self) -> None:
        """Backup on OpenCCU (also the HA app), system update and its install only on a standalone OpenCCU."""
        ccu = _overview(clients=[_ccu_client(system_information=SystemInformation(ccu_type=CCUType.CCU))])
        openccu = _overview(clients=[_ccu_client(system_information=_openccu())])
        ha_app = _overview(clients=[_ccu_client(system_information=_openccu(is_ha_app=True))])

        assert _state(openccu, "system.backup.create").available
        assert _state(ha_app, "system.backup.create").available
        backup = _state(ccu, "system.backup.create")
        assert not backup.available
        assert backup.reason == FeatureReason.NOT_SUPPORTED_BY_SYSTEM
        assert ("variant", "openccu") in _unlock(backup)
        assert ("variant", "openccu_ha_app") in _unlock(backup)

        for key in ("hub.system_update", "hub.system_update.install"):
            assert _state(openccu, key).available, key
            assert not _state(ha_app, key).available, key
            assert not _state(ccu, key).available, key
        assert (
            _state(openccu, "hub.system_update").poll_interval_s == ScheduleTimerConfig().system_update_check_interval
        )

    def test_catalog_order_and_json(self) -> None:
        """Every catalog feature appears once in catalog order; as_dict is JSON and carries the catalog."""
        overview = _overview(clients=[_ccu_client(system_information=_openccu())])
        catalog = feature_catalog()
        assert tuple(s.key for s in overview.features) == catalog.keys
        assert overview.catalog is catalog
        data = json.loads(json.dumps(overview.as_dict()))
        assert data["variant"] == "openccu"
        assert data["path"] == "direct"
        assert data["catalog"]["schema_version"] == catalog.schema_version
        sysvars = next(f for f in data["features"] if f["key"] == "hub.sysvars")
        assert sysvars == {
            "key": "hub.sysvars",
            "available": True,
            "reason": None,
            "delivery": "poll",
            "poll_interval_s": ScheduleTimerConfig().sys_scan_interval,
            "unlock": [],
        }
        control = next(f for f in data["features"] if f["key"] == "device.control")
        assert "poll_interval_s" not in control

    def test_ccu_jack_only(self) -> None:
        """CCU-Jack alone: no hub features, device values polled until push is configured."""
        overview = _overview(
            clients=[
                _client(
                    interface=Interface.CCU_JACK,
                    capabilities=JSON_CCU_CAPABILITIES.model_copy(update={"push_updates": False}),
                )
            ]
        )
        assert overview.variant == BackendVariant.CCU_JACK
        assert overview.backend == Backend.CCU
        assert overview.polled_interfaces == (Interface.CCU_JACK,)
        for key in ("hub.sysvars", "hub.programs", "hub.service_messages", "taxonomy.read", "install_mode"):
            assert not _state(overview, key).available, key
        assert _state(overview, "device.control").available
        values = _state(overview, "device.values.push")
        assert not values.available
        assert values.reason == FeatureReason.NOT_CONFIGURED
        assert values.delivery == FeatureDelivery.POLL
        assert values.poll_interval_s == ScheduleTimerConfig().periodic_refresh_interval
        assert _unlock(values)[0] == ("config", "interfaces_requiring_periodic_refresh")

    def test_homegear(self) -> None:
        """Homegear: system variables yes, programs and links no."""
        overview = _overview(
            clients=[_client(interface=Interface.BIDCOS_RF, model=Backend.HOMEGEAR, capabilities=HOMEGEAR_CAPABILITIES)]
        )
        assert overview.variant == BackendVariant.HOMEGEAR
        assert _state(overview, "hub.sysvars").available
        assert not _state(overview, "hub.programs").available
        assert not _state(overview, "device.links").available

    def test_mixed_push_and_poll_is_hybrid(self) -> None:
        """An XML-RPC interface pushes, CCU-Jack is polled: device values are hybrid."""
        overview = _overview(
            clients=[
                _ccu_client(system_information=_openccu()),
                _client(
                    interface=Interface.CCU_JACK,
                    capabilities=JSON_CCU_CAPABILITIES.model_copy(update={"push_updates": False}),
                ),
            ]
        )
        values = _state(overview, "device.values.push")
        assert values.available
        assert values.delivery == FeatureDelivery.HYBRID
        assert values.poll_interval_s == ScheduleTimerConfig().periodic_refresh_interval

    def test_no_clients_not_ready(self) -> None:
        """Before the clients exist every feature is not ready, without unlock hints."""
        overview = _overview(clients=[])
        assert overview.variant == BackendVariant.UNKNOWN
        assert overview.backend is None
        assert all(s.reason == FeatureReason.NOT_READY and not s.unlock for s in overview.features)

    def test_not_available_on_direct_points_to_loom(self) -> None:
        """A feature only loom offers on the own variant names the loom path."""
        catalog = feature_catalog()
        overview = _overview(clients=[_ccu_client(system_information=_openccu())])
        for feature in catalog.features:
            if feature.support["openccu/loom"].status == "unsupported":
                continue
            state = _state(overview, feature.key)
            if state.reason == FeatureReason.NOT_SUPPORTED_BY_SYSTEM:
                assert ("path", "loom") in _unlock(state), feature.key

    def test_scan_switched_off(self) -> None:
        """Sysvar and program scan off: not configured, the switch is the unlock hint."""
        overview = _overview(
            clients=[_ccu_client(system_information=_openccu())],
            config=_config(enable_sysvar_scan=False, enable_program_scan=False),
        )
        sysvars = _state(overview, "hub.sysvars")
        assert sysvars.reason == FeatureReason.NOT_CONFIGURED
        assert _unlock(sysvars) == [("config", "enable_sysvar_scan")]
        programs = _state(overview, "hub.programs")
        assert programs.reason == FeatureReason.NOT_CONFIGURED
        assert _unlock(programs) == [("config", "enable_program_scan")]
        push = _state(overview, "hub.sysvars.push")
        assert _unlock(push)[:2] == [("config", OptionalSettings.SYSVAR_VALUE_CHANGE), ("config", "enable_sysvar_scan")]


class TestSysvarPush:
    """hub.sysvars.push follows the setting and the stored ValueChange probe."""

    @pytest.mark.parametrize(
        ("enabled", "probe", "available", "reason", "sysvar_delivery"),
        [
            (False, None, False, FeatureReason.NOT_CONFIGURED, FeatureDelivery.POLL),
            (False, True, False, FeatureReason.NOT_CONFIGURED, FeatureDelivery.POLL),
            (True, None, False, FeatureReason.NOT_READY, FeatureDelivery.POLL),
            (True, False, False, FeatureReason.PROBE_FAILED, FeatureDelivery.POLL),
            (True, True, True, None, FeatureDelivery.HYBRID),
        ],
    )
    def test_probe(
        self,
        enabled: bool,
        probe: bool | None,
        available: bool,
        reason: FeatureReason | None,
        sysvar_delivery: FeatureDelivery,
    ) -> None:
        """Setting off: not configured; on: the probe result decides."""
        overview = _overview(
            clients=[_ccu_client(system_information=_openccu())],
            config=_config(sysvar_value_change_enabled=enabled),
            value_change_supported=probe,
        )
        push = _state(overview, "hub.sysvars.push")
        assert push.available is available
        assert push.reason == reason
        assert push.delivery == FeatureDelivery.PUSH
        assert _state(overview, "hub.sysvars").delivery == sysvar_delivery
        assert overview.value_change_supported == (probe if enabled else None)
        if reason == FeatureReason.PROBE_FAILED:
            assert _unlock(push)[0] == ("capability", "valuechange")
            # the catalog's requirement of the own (conditional) cell lends its note
            assert push.unlock[0].kind == FeatureUnlockKind.CAPABILITY
            assert push.unlock[0].note is not None
        if not available and reason != FeatureReason.NOT_READY:
            assert push.unlock


class TestCentralUnit:
    """central.feature_overview on a central with recorded CCU clients."""

    @pytest.mark.parametrize(
        (
            "address_device_translation",
            "do_mock_client",
            "ignore_devices_on_create",
            "un_ignore_list",
        ),
        [
            ({}, True, None, None),
        ],
    )
    async def test_feature_overview(self, central_client_factory_with_ccu_client: Any) -> None:
        """The overview lists every catalog feature for the connected clients."""
        central, _, _ = central_client_factory_with_ccu_client
        overview = central.feature_overview
        assert tuple(s.key for s in overview.features) == feature_catalog().keys
        assert overview.interfaces
        assert _state(overview, "device.control").available
        assert overview.value_change_supported is None  # setting off
        assert _state(overview, "hub.sysvars.push").reason == FeatureReason.NOT_CONFIGURED
