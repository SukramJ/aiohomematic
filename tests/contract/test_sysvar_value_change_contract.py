# SPDX-License-Identifier: MIT
# Copyright (c) 2021-2026
"""
Contract tests for the system variable ValueChange long polling surface.

STABILITY GUARANTEE
-------------------
These tests define the stable API contract for the ValueChange.* wire names,
the opt-in setting, the exception type and the protocol split. Any change that
breaks these tests requires a MAJOR version bump.

The contract ensures that:
1. The JSON-RPC wire names and keys match the backend
2. ValueChange.* methods are optional for the supported-methods check
3. The long polling surface stays off ClientProtocol (CUxD/CCU-Jack unaffected)
4. The capability model of JSON backends is unchanged
5. The opt-in only takes effect together with the sysvar scan

See ADR-0018 for architectural context.
"""

from __future__ import annotations

from typing import Final

import pytest

from aiohomematic.central import CentralConfig
from aiohomematic.central.coordinators import HubCoordinator
from aiohomematic.client import AioJsonRpcAioHttpClient
from aiohomematic.client.backends.capabilities import JSON_CCU_CAPABILITIES, BackendCapabilities
from aiohomematic.client.json_rpc import _VALUE_CHANGE_METHODS, _JsonKey, _JsonRpcMethod
from aiohomematic.const import OptionalSettings
from aiohomematic.exceptions import ClientException, ValueChangeException
from aiohomematic.interfaces import ClientProtocol, SysvarValueChangeClientProtocol, SysvarValueChangeSinkProtocol

# Field set of BackendCapabilities as on origin/main before ValueChange long polling.
_CAPABILITY_FIELDS: Final = frozenset(
    {
        "device_firmware_update",
        "firmware_update_trigger",
        "firmware_updates",
        "linking",
        "value_usage_reporting",
        "functions",
        "rooms",
        "metadata",
        "rename",
        "ise_id_lookup",
        "alarm_messages",
        "service_messages",
        "system_update_info",
        "inbox_devices",
        "install_mode",
        "programs",
        "backup",
        "ping_pong",
        "push_updates",
        "rpc_callback",
    }
)


def _config(*, optional_settings: tuple[OptionalSettings, ...], enable_sysvar_scan: bool) -> CentralConfig:
    """Return a minimal central config."""
    return CentralConfig(
        central_id="test-id",
        host="192.168.1.1",
        interface_configs=set(),
        name="test",
        password="secret",
        username="admin",
        optional_settings=optional_settings,
        enable_sysvar_scan=enable_sysvar_scan,
    )


class TestValueChangeWireContract:
    """Contract: JSON-RPC wire names and keys of ValueChange.*."""

    @pytest.mark.asyncio
    async def test_check_supported_methods_ignores_value_change(self) -> None:
        """Contract: a backend without ValueChange.* is not reported as lacking methods."""
        client = object.__new__(AioJsonRpcAioHttpClient)
        client._supported_methods = frozenset(m for m in _JsonRpcMethod if m not in _VALUE_CHANGE_METHODS)  # type: ignore[attr-defined]
        assert await client._check_supported_methods() is True

    def test_json_key_names(self) -> None:
        """Contract: _JsonKey carries the ValueChange keys."""
        assert _JsonKey.CLIENT == "client"
        assert _JsonKey.MAX_WAIT == "maxWait"
        assert _JsonKey.MIN_WAIT == "minWait"
        assert _JsonKey.CHANGES == "changes"
        assert _JsonKey.LOST == "lost"

    def test_json_rpc_method_names(self) -> None:
        """Contract: _JsonRpcMethod carries the four ValueChange.* wire names."""
        assert _JsonRpcMethod.VALUE_CHANGE_GET_VALUES == "ValueChange.getValues"
        assert _JsonRpcMethod.VALUE_CHANGE_POLL == "ValueChange.poll"
        assert _JsonRpcMethod.VALUE_CHANGE_SUBSCRIBE == "ValueChange.subscribe"
        assert _JsonRpcMethod.VALUE_CHANGE_UNSUBSCRIBE == "ValueChange.unsubscribe"
        assert {m for m in _JsonRpcMethod if str(m).startswith("ValueChange.")} == set(_VALUE_CHANGE_METHODS)

    def test_value_change_methods_set(self) -> None:
        """Contract: _VALUE_CHANGE_METHODS is exactly the four methods."""
        assert frozenset(
            {
                _JsonRpcMethod.VALUE_CHANGE_GET_VALUES,
                _JsonRpcMethod.VALUE_CHANGE_POLL,
                _JsonRpcMethod.VALUE_CHANGE_SUBSCRIBE,
                _JsonRpcMethod.VALUE_CHANGE_UNSUBSCRIBE,
            }
        ) == frozenset(_VALUE_CHANGE_METHODS)


class TestValueChangeSettingContract:
    """Contract: the opt-in setting and its dependency on the sysvar scan."""

    def test_disabled_without_setting(self) -> None:
        """Contract: without the setting long polling stays off."""
        config = _config(optional_settings=(), enable_sysvar_scan=True)
        assert config.sysvar_value_change_enabled is False

    def test_enabled_requires_sysvar_scan(self) -> None:
        """Contract: the setting alone, without the sysvar scan, does not enable long polling."""
        config = _config(optional_settings=(OptionalSettings.SYSVAR_VALUE_CHANGE,), enable_sysvar_scan=False)
        assert config.sysvar_value_change_enabled is False

    def test_enabled_with_sysvar_scan(self) -> None:
        """Contract: the setting together with the sysvar scan enables long polling."""
        config = _config(optional_settings=(OptionalSettings.SYSVAR_VALUE_CHANGE,), enable_sysvar_scan=True)
        assert config.sysvar_value_change_enabled is True

    def test_optional_setting_value(self) -> None:
        """Contract: OptionalSettings.SYSVAR_VALUE_CHANGE value is stable."""
        assert OptionalSettings.SYSVAR_VALUE_CHANGE.value == "SYSVAR_VALUE_CHANGE"


class TestValueChangeExceptionContract:
    """Contract: ValueChangeException keeps the backend error code."""

    def test_value_change_exception(self) -> None:
        """Contract: ValueChangeException is a ClientException and keeps code."""
        err = ValueChangeException("boom", code=409)
        assert isinstance(err, ClientException)
        assert err.code == 409


class TestValueChangeProtocolContract:
    """Contract: ValueChange protocol split."""

    def test_client_implements_client_protocol(self) -> None:
        """Contract: the JSON-RPC client explicitly inherits SysvarValueChangeClientProtocol."""
        assert SysvarValueChangeClientProtocol in AioJsonRpcAioHttpClient.__mro__

    @pytest.mark.parametrize(
        "name",
        [
            "get_subscribed_values",
            "is_value_change_supported",
            "poll_value_changes",
            "subscribe_value_changes",
            "unsubscribe_value_changes",
        ],
    )
    def test_client_protocol_stays_free_of_value_change(self, name: str) -> None:
        """Contract: ClientProtocol does not carry ValueChange methods."""
        assert not hasattr(ClientProtocol, name)

    def test_hub_coordinator_implements_sink_protocol(self) -> None:
        """Contract: HubCoordinator explicitly inherits SysvarValueChangeSinkProtocol."""
        assert SysvarValueChangeSinkProtocol in HubCoordinator.__mro__


class TestValueChangeCapabilityContract:
    """Contract: JSON backend capabilities are unchanged by long polling."""

    def test_capability_field_set_unchanged(self) -> None:
        """Contract: BackendCapabilities has no additional or missing fields."""
        assert frozenset(BackendCapabilities.model_fields) == _CAPABILITY_FIELDS

    def test_json_ccu_capabilities_without_ping_pong_and_callback(self) -> None:
        """Contract: JSON_CCU_CAPABILITIES keeps ping_pong and rpc_callback False."""
        assert JSON_CCU_CAPABILITIES.ping_pong is False
        assert JSON_CCU_CAPABILITIES.rpc_callback is False
