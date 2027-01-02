# SPDX-License-Identifier: MIT
# Copyright (c) 2021-2026
"""Tests for aiohomematic.central.device_coordinator."""

import asyncio
import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from aiohomematic.central.coordinators import DeviceCoordinator
from aiohomematic.const import DeviceDescription, SourceOfDeviceCreation


class _FakeChannel:
    """Minimal fake Channel for testing."""

    def __init__(self, *, address: str) -> None:
        """Initialize a fake channel."""
        self.address = address


class _FakeDevice:
    """Minimal fake Device for testing."""

    def __init__(
        self,
        *,
        address: str,
        channels: dict[str, _FakeChannel] | None = None,
        is_updatable: bool = False,
        interface_id: str = "test-interface",
    ) -> None:
        """Initialize a fake device."""
        self.address = address
        self.channels = channels or {}
        self.is_updatable = is_updatable
        self.interface_id = interface_id
        self.identifier = f"{interface_id}_{address}"
        self.client = MagicMock()

    async def create_central_links(self) -> None:
        """Create central links."""

    def refresh_firmware_data(self) -> None:
        """Refresh firmware data."""

    def remove(self) -> None:
        """Remove device."""

    async def remove_central_links(self) -> None:
        """Remove central links."""


class _FakeDeviceRegistry:
    """Minimal fake DeviceRegistry for testing."""

    def __init__(self) -> None:
        """Initialize a fake device registry."""
        self._devices: dict[str, _FakeDevice] = {}

    @property
    def devices(self) -> tuple[_FakeDevice, ...]:
        """Return all devices."""
        return tuple(self._devices.values())

    async def add_device(self, *, device: _FakeDevice) -> None:
        """Add device to registry (async for DeviceCoordinator compatibility)."""
        self._devices[device.address] = device

    def add_device_sync(self, *, device: _FakeDevice) -> None:
        """Add device to registry (sync helper for tests)."""
        self._devices[device.address] = device

    def get_channel(self, *, channel_address: str) -> _FakeChannel | None:
        """Get channel by address."""
        device_address = channel_address.split(":")[0]
        if device := self._devices.get(device_address):
            return device.channels.get(channel_address)
        return None

    def get_device(self, *, address: str) -> _FakeDevice | None:
        """Get device by address."""
        # Handle channel addresses
        if ":" in address:
            address = address.split(":")[0]
        return self._devices.get(address)

    def get_device_addresses(self) -> frozenset[str]:
        """Return all device addresses."""
        return frozenset(self._devices.keys())

    def get_virtual_remotes(self) -> tuple[_FakeDevice, ...]:
        """Get virtual remotes."""
        return ()

    def has_device(self, *, address: str) -> bool:
        """Check if device exists."""
        return address in self._devices

    def identify_channel(self, *, text: str) -> _FakeChannel | None:
        """Identify channel in text."""
        for device in self._devices.values():
            for channel in device.channels.values():
                if channel.address in text:
                    return channel
        return None

    async def remove_device(self, *, device_address: str) -> None:
        """Remove device from registry (async for DeviceCoordinator compatibility)."""
        if device_address in self._devices:
            del self._devices[device_address]

    def remove_device_sync(self, *, device_address: str) -> None:
        """Remove device from registry (sync helper for tests)."""
        if device_address in self._devices:
            del self._devices[device_address]


class _FakeClient:
    """Minimal fake Client for testing."""

    def __init__(self, *, interface_id: str) -> None:
        """Initialize a fake client."""
        self.interface_id = interface_id
        self.list_devices = AsyncMock(return_value=())
        self._device_description_override: DeviceDescription | None = None

    async def accept_device_in_inbox(self, *, device_address: str) -> bool:
        """Accept a device from the inbox."""
        return True

    async def fetch_paramset_descriptions(self, *, device_description: DeviceDescription) -> None:
        """Fetch paramset descriptions for a device."""

    async def get_all_device_descriptions(
        self,
        *,
        device_address: str | None = None,
    ) -> tuple[DeviceDescription, ...]:
        """Get all device descriptions."""
        if device_address == "VCU0000001":
            return (
                DeviceDescription(
                    interface_id=self.interface_id,
                    address="VCU0000001",
                    type="HM-LC-Sw1-Pl",
                    paramsets=["MASTER", "VALUES"],
                ),
            )
        return ()

    async def get_device_description(self, *, address: str) -> DeviceDescription | None:
        """Get device description for a specific address."""
        if self._device_description_override and self._device_description_override.get("ADDRESS") == address:
            return self._device_description_override
        if address == "VCU0000001":
            return {
                "ADDRESS": "VCU0000001",
                "TYPE": "HM-LC-Sw1-Pl",
                "PARAMSETS": ["MASTER", "VALUES"],
                "FIRMWARE": "1.0",
            }
        return None


class _FakeDeviceDescriptionsCache:
    """Minimal fake DeviceDescriptionsCache for testing."""

    def __init__(self) -> None:
        """Initialize fake device descriptions cache."""
        self._cache: dict[str, dict[str, DeviceDescription]] = {}  # interface_id -> {address -> description}

    def add_device(self, *, interface_id: str, device_description: DeviceDescription) -> None:
        """Add device description to cache."""
        if interface_id not in self._cache:
            self._cache[interface_id] = {}
        address = device_description.get("ADDRESS", "")
        self._cache[interface_id][address] = device_description

    def add_device_descriptions(self, *, interface_id: str, device_descriptions: tuple[DeviceDescription, ...]) -> None:
        """Add multiple device descriptions to cache."""
        for description in device_descriptions:
            self.add_device(interface_id=interface_id, device_description=description)

    def get_addresses(self, *, interface_id: str | None = None) -> frozenset[str]:
        """Return addresses by interface as a set."""
        if interface_id:
            if interface_id in self._cache:
                return frozenset(self._cache[interface_id].keys())
            return frozenset()
        return frozenset(addr for iid in self._cache for addr in self._cache[iid])

    def get_device_description(self, *, interface_id: str, address: str) -> DeviceDescription | None:
        """Get device description from cache."""
        if interface_id in self._cache:
            return self._cache[interface_id].get(address)
        return None

    def get_device_descriptions(self, *, interface_id: str) -> dict[str, DeviceDescription]:
        """Get all device descriptions for interface as a mapping."""
        if interface_id in self._cache:
            return self._cache[interface_id]
        return {}

    def get_missing_channel_addresses(self, *, interface_id: str, device_address: str) -> tuple[str, ...]:
        """Return the channel addresses of a device that have no cached description."""
        if (
            device_description := self.get_device_description(interface_id=interface_id, address=device_address)
        ) is None:
            return ()
        cached = self._cache.get(interface_id, {})
        return tuple(
            channel_address
            for channel_address in device_description.get("CHILDREN", [])
            if channel_address and channel_address not in cached
        )

    def get_raw_device_descriptions(self, *, interface_id: str) -> tuple[DeviceDescription, ...]:
        """Get all raw device descriptions for interface."""
        if interface_id in self._cache:
            return tuple(self._cache[interface_id].values())
        return ()

    def has_address(self, *, interface_id: str, address: str) -> bool:
        """Return whether a description for the device or channel address is cached."""
        return address in self._cache.get(interface_id, {})

    def has_device_descriptions(self, *, interface_id: str) -> bool:
        """Check if device descriptions exist for interface."""
        return interface_id in self._cache and len(self._cache[interface_id]) > 0


class _FakeCacheCoordinator:
    """Minimal fake CacheCoordinator for testing."""

    def __init__(self) -> None:
        """Initialize fake cache coordinator."""
        self.device_descriptions = _FakeDeviceDescriptionsCache()
        self.device_details = MagicMock()
        self.data_cache = MagicMock()
        self.parameter_visibility = MagicMock()
        self.paramset_descriptions = MagicMock()
        self.remove_device_descriptions = MagicMock()
        self.remove_device_from_caches = MagicMock()
        self.save_all = AsyncMock()


class _FakeClientCoordinator:
    """Minimal fake ClientCoordinator for testing."""

    def __init__(self) -> None:
        """Initialize fake client coordinator."""
        self._clients: dict[str, _FakeClient] = {}

    @property
    def clients(self) -> tuple[_FakeClient, ...]:
        """Return all clients."""
        return tuple(self._clients.values())

    def add_client(self, *, client: _FakeClient) -> None:
        """Add client."""
        self._clients[client.interface_id] = client

    def get_client(self, *, interface_id: str) -> _FakeClient:
        """Get client by interface ID."""
        return self._clients[interface_id]

    def has_client(self, *, interface_id: str) -> bool:
        """Check if client exists."""
        return interface_id in self._clients


class _FakeConfig:
    """Minimal fake Config for testing."""

    def __init__(self) -> None:
        """Initialize a fake config."""
        self.delay_new_device_creation = False


class _FakeCentral:
    """Minimal fake CentralUnit for testing."""

    def __init__(self, *, name: str = "test_central") -> None:
        """Initialize a fake central."""
        self.name = name
        self.device_registry = _FakeDeviceRegistry()
        self.cache_coordinator = _FakeCacheCoordinator()
        self.client_coordinator = _FakeClientCoordinator()
        self.device_coordinator = MagicMock()
        self.config = _FakeConfig()
        # Add protocol interface mocks
        self.data_cache = MagicMock()
        self.device_descriptions = MagicMock()
        self.device_details = MagicMock()
        self.event_bus = MagicMock()
        self.event_bus.publish = AsyncMock()
        self.parameter_visibility = MagicMock()
        self.paramset_descriptions = MagicMock()
        self.looper = MagicMock()


class TestDeviceCoordinatorBasics:
    """Test basic DeviceCoordinator functionality."""

    def test_device_coordinator_initialization(self) -> None:
        """DeviceCoordinator should initialize with central instance."""
        central = _FakeCentral()
        coordinator = DeviceCoordinator(
            central_info=central,
            client_provider=central,
            config_provider=central,
            coordinator_provider=central,
            data_cache_provider=central.cache_coordinator.data_cache,
            data_point_provider=central,
            device_description_provider=central.cache_coordinator.device_descriptions,
            device_details_provider=central.cache_coordinator.device_details,
            event_bus_provider=central,
            event_publisher=central,
            event_subscription_manager=central,
            file_operations=central,
            parameter_visibility_provider=central.cache_coordinator.parameter_visibility,
            paramset_description_provider=central.cache_coordinator.paramset_descriptions,
            task_scheduler=central.looper,
        )  # type: ignore[arg-type]

        assert coordinator._central_info == central
        assert coordinator._device_add_semaphore is not None

    def test_device_registry_property(self) -> None:
        """Device registry property should return the registry."""
        central = _FakeCentral()
        coordinator = DeviceCoordinator(
            central_info=central,
            client_provider=central,
            config_provider=central,
            coordinator_provider=central,
            data_cache_provider=central.cache_coordinator.data_cache,
            data_point_provider=central,
            device_description_provider=central.cache_coordinator.device_descriptions,
            device_details_provider=central.cache_coordinator.device_details,
            event_bus_provider=central,
            event_publisher=central,
            event_subscription_manager=central,
            file_operations=central,
            parameter_visibility_provider=central.cache_coordinator.parameter_visibility,
            paramset_description_provider=central.cache_coordinator.paramset_descriptions,
            task_scheduler=central.looper,
        )  # type: ignore[arg-type]

        registry = coordinator.device_registry
        assert registry == central.device_registry

    def test_devices_property(self) -> None:
        """Devices property should return all devices from registry."""
        central = _FakeCentral()
        coordinator = DeviceCoordinator(
            central_info=central,
            client_provider=central,
            config_provider=central,
            coordinator_provider=central,
            data_cache_provider=central.cache_coordinator.data_cache,
            data_point_provider=central,
            device_description_provider=central.cache_coordinator.device_descriptions,
            device_details_provider=central.cache_coordinator.device_details,
            event_bus_provider=central,
            event_publisher=central,
            event_subscription_manager=central,
            file_operations=central,
            parameter_visibility_provider=central.cache_coordinator.parameter_visibility,
            paramset_description_provider=central.cache_coordinator.paramset_descriptions,
            task_scheduler=central.looper,
        )  # type: ignore[arg-type]

        device1 = _FakeDevice(address="VCU0000001")
        device2 = _FakeDevice(address="VCU0000002")

        central.device_registry.add_device_sync(device=device1)
        central.device_registry.add_device_sync(device=device2)

        devices = coordinator.devices
        assert len(devices) == 2
        assert device1 in devices  # type: ignore[comparison-overlap]
        assert device2 in devices  # type: ignore[comparison-overlap]


class TestDeviceCoordinatorGetOperations:
    """Test device and channel retrieval operations."""

    def test_get_channel_not_found(self) -> None:
        """Get channel should return None when channel doesn't exist."""
        central = _FakeCentral()
        coordinator = DeviceCoordinator(
            central_info=central,
            client_provider=central,
            config_provider=central,
            coordinator_provider=central,
            data_cache_provider=central.cache_coordinator.data_cache,
            data_point_provider=central,
            device_description_provider=central.cache_coordinator.device_descriptions,
            device_details_provider=central.cache_coordinator.device_details,
            event_bus_provider=central,
            event_publisher=central,
            event_subscription_manager=central,
            file_operations=central,
            parameter_visibility_provider=central.cache_coordinator.parameter_visibility,
            paramset_description_provider=central.cache_coordinator.paramset_descriptions,
            task_scheduler=central.looper,
        )  # type: ignore[arg-type]

        retrieved = coordinator.get_channel(channel_address="VCU9999999:1")
        assert retrieved is None

    def test_get_channel_success(self) -> None:
        """Get channel should return the channel when it exists."""
        central = _FakeCentral()
        coordinator = DeviceCoordinator(
            central_info=central,
            client_provider=central,
            config_provider=central,
            coordinator_provider=central,
            data_cache_provider=central.cache_coordinator.data_cache,
            data_point_provider=central,
            device_description_provider=central.cache_coordinator.device_descriptions,
            device_details_provider=central.cache_coordinator.device_details,
            event_bus_provider=central,
            event_publisher=central,
            event_subscription_manager=central,
            file_operations=central,
            parameter_visibility_provider=central.cache_coordinator.parameter_visibility,
            paramset_description_provider=central.cache_coordinator.paramset_descriptions,
            task_scheduler=central.looper,
        )  # type: ignore[arg-type]

        channel = _FakeChannel(address="VCU0000001:1")
        device = _FakeDevice(address="VCU0000001", channels={"VCU0000001:1": channel})
        central.device_registry.add_device_sync(device=device)

        retrieved = coordinator.get_channel(channel_address="VCU0000001:1")
        assert retrieved == channel

    def test_get_device_not_found(self) -> None:
        """Get device should return None when device doesn't exist."""
        central = _FakeCentral()
        coordinator = DeviceCoordinator(
            central_info=central,
            client_provider=central,
            config_provider=central,
            coordinator_provider=central,
            data_cache_provider=central.cache_coordinator.data_cache,
            data_point_provider=central,
            device_description_provider=central.cache_coordinator.device_descriptions,
            device_details_provider=central.cache_coordinator.device_details,
            event_bus_provider=central,
            event_publisher=central,
            event_subscription_manager=central,
            file_operations=central,
            parameter_visibility_provider=central.cache_coordinator.parameter_visibility,
            paramset_description_provider=central.cache_coordinator.paramset_descriptions,
            task_scheduler=central.looper,
        )  # type: ignore[arg-type]

        retrieved = coordinator.get_device(address="VCU9999999")
        assert retrieved is None

    def test_get_device_success(self) -> None:
        """Get device should return the device when it exists."""
        central = _FakeCentral()
        coordinator = DeviceCoordinator(
            central_info=central,
            client_provider=central,
            config_provider=central,
            coordinator_provider=central,
            data_cache_provider=central.cache_coordinator.data_cache,
            data_point_provider=central,
            device_description_provider=central.cache_coordinator.device_descriptions,
            device_details_provider=central.cache_coordinator.device_details,
            event_bus_provider=central,
            event_publisher=central,
            event_subscription_manager=central,
            file_operations=central,
            parameter_visibility_provider=central.cache_coordinator.parameter_visibility,
            paramset_description_provider=central.cache_coordinator.paramset_descriptions,
            task_scheduler=central.looper,
        )  # type: ignore[arg-type]

        device = _FakeDevice(address="VCU0000001")
        central.device_registry.add_device_sync(device=device)

        retrieved = coordinator.get_device(address="VCU0000001")
        assert retrieved == device

    def test_get_virtual_remotes(self) -> None:
        """Get virtual remotes should return virtual remote devices."""
        central = _FakeCentral()
        coordinator = DeviceCoordinator(
            central_info=central,
            client_provider=central,
            config_provider=central,
            coordinator_provider=central,
            data_cache_provider=central.cache_coordinator.data_cache,
            data_point_provider=central,
            device_description_provider=central.cache_coordinator.device_descriptions,
            device_details_provider=central.cache_coordinator.device_details,
            event_bus_provider=central,
            event_publisher=central,
            event_subscription_manager=central,
            file_operations=central,
            parameter_visibility_provider=central.cache_coordinator.parameter_visibility,
            paramset_description_provider=central.cache_coordinator.paramset_descriptions,
            task_scheduler=central.looper,
        )  # type: ignore[arg-type]

        remotes = coordinator.get_virtual_remotes()
        assert isinstance(remotes, tuple)

    def test_identify_channel_not_found(self) -> None:
        """Identify channel should return None when no match found."""
        central = _FakeCentral()
        coordinator = DeviceCoordinator(
            central_info=central,
            client_provider=central,
            config_provider=central,
            coordinator_provider=central,
            data_cache_provider=central.cache_coordinator.data_cache,
            data_point_provider=central,
            device_description_provider=central.cache_coordinator.device_descriptions,
            device_details_provider=central.cache_coordinator.device_details,
            event_bus_provider=central,
            event_publisher=central,
            event_subscription_manager=central,
            file_operations=central,
            parameter_visibility_provider=central.cache_coordinator.parameter_visibility,
            paramset_description_provider=central.cache_coordinator.paramset_descriptions,
            task_scheduler=central.looper,
        )  # type: ignore[arg-type]

        identified = coordinator.identify_channel(text="No channel address here")
        assert identified is None

    def test_identify_channel_success(self) -> None:
        """Identify channel should find channel in text."""
        central = _FakeCentral()
        coordinator = DeviceCoordinator(
            central_info=central,
            client_provider=central,
            config_provider=central,
            coordinator_provider=central,
            data_cache_provider=central.cache_coordinator.data_cache,
            data_point_provider=central,
            device_description_provider=central.cache_coordinator.device_descriptions,
            device_details_provider=central.cache_coordinator.device_details,
            event_bus_provider=central,
            event_publisher=central,
            event_subscription_manager=central,
            file_operations=central,
            parameter_visibility_provider=central.cache_coordinator.parameter_visibility,
            paramset_description_provider=central.cache_coordinator.paramset_descriptions,
            task_scheduler=central.looper,
        )  # type: ignore[arg-type]

        channel = _FakeChannel(address="VCU0000001:1")
        device = _FakeDevice(address="VCU0000001", channels={"VCU0000001:1": channel})
        central.device_registry.add_device_sync(device=device)

        identified = coordinator.identify_channel(text="Channel VCU0000001:1 is active")
        assert identified == channel


class TestDeviceCoordinatorRemoveOperations:
    """Test device removal operations."""

    @pytest.mark.asyncio
    async def test_delete_device(self) -> None:
        """Delete device should remove device and its channels."""
        central = _FakeCentral()

        channel = _FakeChannel(address="VCU0000001:1")
        device = _FakeDevice(address="VCU0000001", channels={"VCU0000001:1": channel})
        device.remove = MagicMock()  # type: ignore[method-assign]

        central.device_registry.add_device_sync(device=device)

        # Mock _delete_devices at class level
        with patch.object(DeviceCoordinator, "_delete_devices", new=AsyncMock()) as mock_delete:
            coordinator = DeviceCoordinator(
                central_info=central,
                client_provider=central,
                config_provider=central,
                coordinator_provider=central,
                data_cache_provider=central.cache_coordinator.data_cache,
                data_point_provider=central,
                device_description_provider=central.cache_coordinator.device_descriptions,
                device_details_provider=central.cache_coordinator.device_details,
                event_bus_provider=central,
                event_publisher=central,
                event_subscription_manager=central,
                file_operations=central,
                parameter_visibility_provider=central.cache_coordinator.parameter_visibility,
                paramset_description_provider=central.cache_coordinator.paramset_descriptions,
                task_scheduler=central.looper,
            )  # type: ignore[arg-type]
            await coordinator.delete_device(interface_id="BidCos-RF", device_address="VCU0000001")

            # Should have called _delete_devices with device and channel addresses
            mock_delete.assert_called_once()
            call_args = mock_delete.call_args
            assert "VCU0000001" in call_args.kwargs["addresses"]
            assert "VCU0000001:1" in call_args.kwargs["addresses"]

    @pytest.mark.asyncio
    async def test_delete_device_not_found(self) -> None:
        """Delete device should handle device not found gracefully."""
        central = _FakeCentral()
        coordinator = DeviceCoordinator(
            central_info=central,
            client_provider=central,
            config_provider=central,
            coordinator_provider=central,
            data_cache_provider=central.cache_coordinator.data_cache,
            data_point_provider=central,
            device_description_provider=central.cache_coordinator.device_descriptions,
            device_details_provider=central.cache_coordinator.device_details,
            event_bus_provider=central,
            event_publisher=central,
            event_subscription_manager=central,
            file_operations=central,
            parameter_visibility_provider=central.cache_coordinator.parameter_visibility,
            paramset_description_provider=central.cache_coordinator.paramset_descriptions,
            task_scheduler=central.looper,
        )  # type: ignore[arg-type]

        # Should not raise
        await coordinator.delete_device(interface_id="BidCos-RF", device_address="VCU9999999")

    @pytest.mark.asyncio
    async def test_delete_devices(self) -> None:
        """Delete devices should remove multiple devices."""
        central = _FakeCentral()
        coordinator = DeviceCoordinator(
            central_info=central,
            client_provider=central,
            config_provider=central,
            coordinator_provider=central,
            data_cache_provider=central.cache_coordinator.data_cache,
            data_point_provider=central,
            device_description_provider=central.cache_coordinator.device_descriptions,
            device_details_provider=central.cache_coordinator.device_details,
            event_bus_provider=central,
            event_publisher=central,
            event_subscription_manager=central,
            file_operations=central,
            parameter_visibility_provider=central.cache_coordinator.parameter_visibility,
            paramset_description_provider=central.cache_coordinator.paramset_descriptions,
            task_scheduler=central.looper,
        )  # type: ignore[arg-type]

        device1 = _FakeDevice(address="VCU0000001", interface_id="BidCos-RF")
        device2 = _FakeDevice(address="VCU0000002", interface_id="BidCos-RF")

        device1.remove = MagicMock()  # type: ignore[method-assign]
        device2.remove = MagicMock()  # type: ignore[method-assign]

        central.device_registry.add_device_sync(device=device1)
        central.device_registry.add_device_sync(device=device2)

        # The backend no longer lists them
        central.client_coordinator.add_client(client=_FakeClient(interface_id="BidCos-RF"))

        await coordinator.delete_devices(
            interface_id="BidCos-RF",
            addresses=("VCU0000001", "VCU0000002"),
        )

        # Both devices should be removed
        assert central.device_registry.has_device(address="VCU0000001") is False
        assert central.device_registry.has_device(address="VCU0000002") is False

        # Caches should be saved
        central.cache_coordinator.save_all.assert_called_once()

    @pytest.mark.asyncio
    async def test_remove_device_not_registered(self) -> None:
        """Remove device should handle device not in registry gracefully."""
        central = _FakeCentral()
        coordinator = DeviceCoordinator(
            central_info=central,
            client_provider=central,
            config_provider=central,
            coordinator_provider=central,
            data_cache_provider=central.cache_coordinator.data_cache,
            data_point_provider=central,
            device_description_provider=central.cache_coordinator.device_descriptions,
            device_details_provider=central.cache_coordinator.device_details,
            event_bus_provider=central,
            event_publisher=central,
            event_subscription_manager=central,
            file_operations=central,
            parameter_visibility_provider=central.cache_coordinator.parameter_visibility,
            paramset_description_provider=central.cache_coordinator.paramset_descriptions,
            task_scheduler=central.looper,
        )  # type: ignore[arg-type]

        device = _FakeDevice(address="VCU9999999")

        # Should not raise
        await coordinator.remove_device(device=device)

    @pytest.mark.asyncio
    async def test_remove_device_success(self) -> None:
        """Remove device should remove device from registry and caches."""
        central = _FakeCentral()
        coordinator = DeviceCoordinator(
            central_info=central,
            client_provider=central,
            config_provider=central,
            coordinator_provider=central,
            data_cache_provider=central.cache_coordinator.data_cache,
            data_point_provider=central,
            device_description_provider=central.cache_coordinator.device_descriptions,
            device_details_provider=central.cache_coordinator.device_details,
            event_bus_provider=central,
            event_publisher=central,
            event_subscription_manager=central,
            file_operations=central,
            parameter_visibility_provider=central.cache_coordinator.parameter_visibility,
            paramset_description_provider=central.cache_coordinator.paramset_descriptions,
            task_scheduler=central.looper,
        )  # type: ignore[arg-type]

        device = _FakeDevice(address="VCU0000001")
        device.remove = MagicMock()  # type: ignore[method-assign]

        central.device_registry.add_device_sync(device=device)
        assert central.device_registry.has_device(address="VCU0000001") is True

        await coordinator.remove_device(device=device)

        # Device should be removed from registry
        assert central.device_registry.has_device(address="VCU0000001") is False
        # Remove method should have been called
        device.remove.assert_called_once()
        # DeviceRemovedEvent should have been published for decoupled cache invalidation
        central.event_bus.publish.assert_called_once()
        event = central.event_bus.publish.call_args.kwargs["event"]
        assert event.device_address == "VCU0000001"
        assert event.interface_id == "test-interface"


class TestDeviceCoordinatorDeviceCreation:
    """Test device creation operations."""

    @pytest.mark.asyncio
    async def test_add_new_device_manually_multi_interface_isolation(self) -> None:
        """Delayed descriptions from different interfaces must not interfere with each other."""
        central = _FakeCentral()

        client_rf = _FakeClient(interface_id="HmIP-RF")
        client_vd = _FakeClient(interface_id="VirtualDevices")
        central.client_coordinator.add_client(client=client_rf)
        central.client_coordinator.add_client(client=client_vd)

        with patch.object(DeviceCoordinator, "_add_new_devices", new=AsyncMock()) as mock_add:
            coordinator = DeviceCoordinator(
                central_info=central,
                client_provider=central,
                config_provider=central,
                coordinator_provider=central,
                data_cache_provider=central.cache_coordinator.data_cache,
                data_point_provider=central,
                device_description_provider=central.cache_coordinator.device_descriptions,
                device_details_provider=central.cache_coordinator.device_details,
                event_bus_provider=central,
                event_publisher=central,
                event_subscription_manager=central,
                file_operations=central,
                parameter_visibility_provider=central.cache_coordinator.parameter_visibility,
                paramset_description_provider=central.cache_coordinator.paramset_descriptions,
                task_scheduler=central.looper,
            )  # type: ignore[arg-type]

            # Same device address on two interfaces (HmIP-RF + VirtualDevices)
            coordinator._delayed_device_descriptions["HmIP-RF"]["VCU0000001"] = {
                "VCU0000001": {"ADDRESS": "VCU0000001", "PARENT": "", "TYPE": "HmIP-FSM", "CHILDREN": ["VCU0000001:1"]}
            }
            coordinator._delayed_device_descriptions["VirtualDevices"]["VCU0000001"] = {
                "VCU0000001:18": {"ADDRESS": "VCU0000001:18", "PARENT": "VCU0000001", "TYPE": "HEATING_GROUP_CHANNEL"}
            }

            # Confirm device on HmIP-RF
            await coordinator.add_new_devices_manually(
                interface_id="HmIP-RF",
                address_names={"VCU0000001": None},
            )
            assert mock_add.call_count == 1

            # VirtualDevices descriptions must still be intact
            assert "VCU0000001" in coordinator._delayed_device_descriptions["VirtualDevices"]

            # Confirm device on VirtualDevices
            await coordinator.add_new_devices_manually(
                interface_id="VirtualDevices",
                address_names={"VCU0000001": None},
            )
            assert mock_add.call_count == 2

    @pytest.mark.asyncio
    async def test_add_new_device_manually_no_client(self) -> None:
        """Add new device manually should fail gracefully when client doesn't exist."""
        central = _FakeCentral()

        # Mock _add_new_devices to ensure it's not called
        with patch.object(DeviceCoordinator, "_add_new_devices", new=AsyncMock()) as mock_add:
            coordinator = DeviceCoordinator(
                central_info=central,
                client_provider=central,
                config_provider=central,
                coordinator_provider=central,
                data_cache_provider=central.cache_coordinator.data_cache,
                data_point_provider=central,
                device_description_provider=central.cache_coordinator.device_descriptions,
                device_details_provider=central.cache_coordinator.device_details,
                event_bus_provider=central,
                event_publisher=central,
                event_subscription_manager=central,
                file_operations=central,
                parameter_visibility_provider=central.cache_coordinator.parameter_visibility,
                paramset_description_provider=central.cache_coordinator.paramset_descriptions,
                task_scheduler=central.looper,
            )  # type: ignore[arg-type]
            await coordinator.add_new_devices_manually(
                interface_id="NonExistent",
                address_names={"VCU0000001": None},
            )

            # Should not have called _add_new_devices
            mock_add.assert_not_called()

    @pytest.mark.asyncio
    async def test_add_new_device_manually_no_descriptions(self) -> None:
        """Add new device manually should fail gracefully when no descriptions found."""
        central = _FakeCentral()

        client = _FakeClient(interface_id="BidCos-RF")
        central.client_coordinator.add_client(client=client)

        # Mock _add_new_devices to ensure it's not called
        with patch.object(DeviceCoordinator, "_add_new_devices", new=AsyncMock()) as mock_add:
            coordinator = DeviceCoordinator(
                central_info=central,
                client_provider=central,
                config_provider=central,
                coordinator_provider=central,
                data_cache_provider=central.cache_coordinator.data_cache,
                data_point_provider=central,
                device_description_provider=central.cache_coordinator.device_descriptions,
                device_details_provider=central.cache_coordinator.device_details,
                event_bus_provider=central,
                event_publisher=central,
                event_subscription_manager=central,
                file_operations=central,
                parameter_visibility_provider=central.cache_coordinator.parameter_visibility,
                paramset_description_provider=central.cache_coordinator.paramset_descriptions,
                task_scheduler=central.looper,
            )  # type: ignore[arg-type]
            # Try to add device that doesn't exist
            await coordinator.add_new_devices_manually(
                interface_id="BidCos-RF",
                address_names={"VCU9999999": None},
            )

            # Should not have called _add_new_devices
            mock_add.assert_not_called()

    @pytest.mark.asyncio
    async def test_add_new_device_manually_partial_batch_continues(self) -> None:
        """Missing description for one address should not abort the entire batch."""
        central = _FakeCentral()

        client = _FakeClient(interface_id="BidCos-RF")
        central.client_coordinator.add_client(client=client)

        with patch.object(DeviceCoordinator, "_add_new_devices", new=AsyncMock()) as mock_add:
            coordinator = DeviceCoordinator(
                central_info=central,
                client_provider=central,
                config_provider=central,
                coordinator_provider=central,
                data_cache_provider=central.cache_coordinator.data_cache,
                data_point_provider=central,
                device_description_provider=central.cache_coordinator.device_descriptions,
                device_details_provider=central.cache_coordinator.device_details,
                event_bus_provider=central,
                event_publisher=central,
                event_subscription_manager=central,
                file_operations=central,
                parameter_visibility_provider=central.cache_coordinator.parameter_visibility,
                paramset_description_provider=central.cache_coordinator.paramset_descriptions,
                task_scheduler=central.looper,
            )  # type: ignore[arg-type]

            # Only one of two addresses has descriptions
            coordinator._delayed_device_descriptions["BidCos-RF"]["VCU0000001"] = {
                "VCU0000001": {"ADDRESS": "VCU0000001", "PARENT": "", "TYPE": "HM-Test", "CHILDREN": ["VCU0000001:1"]}
            }

            await coordinator.add_new_devices_manually(
                interface_id="BidCos-RF",
                address_names={"VCU9999999": None, "VCU0000001": None},
            )

            # Should still process VCU0000001 despite VCU9999999 missing
            mock_add.assert_called_once()

    @pytest.mark.asyncio
    async def test_add_new_device_manually_success(self) -> None:
        """Add new device manually should use delayed descriptions and create device."""
        central = _FakeCentral()

        client = _FakeClient(interface_id="BidCos-RF")
        central.client_coordinator.add_client(client=client)

        # Mock _add_new_devices
        with patch.object(DeviceCoordinator, "_add_new_devices", new=AsyncMock()) as mock_add:
            coordinator = DeviceCoordinator(
                central_info=central,
                client_provider=central,
                config_provider=central,
                coordinator_provider=central,
                data_cache_provider=central.cache_coordinator.data_cache,
                data_point_provider=central,
                device_description_provider=central.cache_coordinator.device_descriptions,
                device_details_provider=central.cache_coordinator.device_details,
                event_bus_provider=central,
                event_publisher=central,
                event_subscription_manager=central,
                file_operations=central,
                parameter_visibility_provider=central.cache_coordinator.parameter_visibility,
                paramset_description_provider=central.cache_coordinator.paramset_descriptions,
                task_scheduler=central.looper,
            )  # type: ignore[arg-type]

            # Pre-populate delayed device descriptions (simulates delayed device creation)
            coordinator._delayed_device_descriptions["BidCos-RF"]["VCU0000001"] = {
                "VCU0000001": {"ADDRESS": "VCU0000001", "PARENT": "", "TYPE": "HM-Test", "CHILDREN": ["VCU0000001:1"]}
            }

            await coordinator.add_new_devices_manually(
                interface_id="BidCos-RF",
                address_names={"VCU0000001": None},
            )

            # Should have called _add_new_devices
            mock_add.assert_called_once()

    @pytest.mark.asyncio
    async def test_add_new_devices(self) -> None:
        """Add new devices should determine source and call _add_new_devices."""
        central = _FakeCentral()

        # Mock _add_new_devices
        with patch.object(DeviceCoordinator, "_add_new_devices", new=AsyncMock()) as mock_add:
            coordinator = DeviceCoordinator(
                central_info=central,
                client_provider=central,
                config_provider=central,
                coordinator_provider=central,
                data_cache_provider=central.cache_coordinator.data_cache,
                data_point_provider=central,
                device_description_provider=central.cache_coordinator.device_descriptions,
                device_details_provider=central.cache_coordinator.device_details,
                event_bus_provider=central,
                event_publisher=central,
                event_subscription_manager=central,
                file_operations=central,
                parameter_visibility_provider=central.cache_coordinator.parameter_visibility,
                paramset_description_provider=central.cache_coordinator.paramset_descriptions,
                task_scheduler=central.looper,
            )  # type: ignore[arg-type]
            device_descriptions = (
                DeviceDescription(
                    interface_id="BidCos-RF",
                    address="VCU0000001",
                    type="HM-LC-Sw1-Pl",
                    paramsets=["MASTER", "VALUES"],
                ),
            )

            await coordinator.add_new_devices(
                interface_id="BidCos-RF",
                device_descriptions=device_descriptions,
            )

            # Should have called _add_new_devices
            mock_add.assert_called_once()


class TestDeviceCoordinatorFirmwareOperations:
    """Test firmware-related operations."""

    @pytest.mark.asyncio
    async def test_refresh_firmware_data_all_devices(self) -> None:
        """Refresh firmware data for all devices."""
        central = _FakeCentral()

        device1 = _FakeDevice(address="VCU0000001", is_updatable=True)
        device2 = _FakeDevice(address="VCU0000002", is_updatable=True)

        device1.refresh_firmware_data = MagicMock()  # type: ignore[method-assign]
        device2.refresh_firmware_data = MagicMock()  # type: ignore[method-assign]

        central.device_registry.add_device_sync(device=device1)
        central.device_registry.add_device_sync(device=device2)

        client = _FakeClient(interface_id="BidCos-RF")
        central.client_coordinator.add_client(client=client)

        # Mock refresh_device_descriptions_and_create_missing_devices
        with patch.object(DeviceCoordinator, "refresh_device_descriptions_and_create_missing_devices", new=AsyncMock()):
            coordinator = DeviceCoordinator(
                central_info=central,
                client_provider=central,
                config_provider=central,
                coordinator_provider=central,
                data_cache_provider=central.cache_coordinator.data_cache,
                data_point_provider=central,
                device_description_provider=central.cache_coordinator.device_descriptions,
                device_details_provider=central.cache_coordinator.device_details,
                event_bus_provider=central,
                event_publisher=central,
                event_subscription_manager=central,
                file_operations=central,
                parameter_visibility_provider=central.cache_coordinator.parameter_visibility,
                paramset_description_provider=central.cache_coordinator.paramset_descriptions,
                task_scheduler=central.looper,
            )  # type: ignore[arg-type]
            await coordinator.refresh_firmware_data()

        # Should have refreshed firmware data for all devices
        device1.refresh_firmware_data.assert_called_once()
        device2.refresh_firmware_data.assert_called_once()

    @pytest.mark.asyncio
    async def test_refresh_firmware_data_specific_device(self) -> None:
        """Refresh firmware data for a specific device."""
        central = _FakeCentral()

        device = _FakeDevice(address="VCU0000001", is_updatable=True)
        central.device_registry.add_device_sync(device=device)

        # Mock refresh_device_descriptions_and_create_missing_devices
        with patch.object(
            DeviceCoordinator, "refresh_device_descriptions_and_create_missing_devices", new=AsyncMock()
        ) as mock_refresh:
            coordinator = DeviceCoordinator(
                central_info=central,
                client_provider=central,
                config_provider=central,
                coordinator_provider=central,
                data_cache_provider=central.cache_coordinator.data_cache,
                data_point_provider=central,
                device_description_provider=central.cache_coordinator.device_descriptions,
                device_details_provider=central.cache_coordinator.device_details,
                event_bus_provider=central,
                event_publisher=central,
                event_subscription_manager=central,
                file_operations=central,
                parameter_visibility_provider=central.cache_coordinator.parameter_visibility,
                paramset_description_provider=central.cache_coordinator.paramset_descriptions,
                task_scheduler=central.looper,
            )  # type: ignore[arg-type]
            await coordinator.refresh_firmware_data(device_address="VCU0000001")

        # Should have called refresh_device_descriptions_and_create_missing_devices for the updatable device
        mock_refresh.assert_called_once()

    @pytest.mark.asyncio
    async def test_refresh_firmware_data_updates_cache_for_existing_devices(self) -> None:
        """Refresh firmware data should update cache even for existing devices."""
        central = _FakeCentral()

        client = _FakeClient(interface_id="BidCos-RF")
        central.client_coordinator.add_client(client=client)

        device = _FakeDevice(address="VCU0000001", is_updatable=True)
        device.client = client  # Link device to client
        central.device_registry.add_device_sync(device=device)

        # Add device to device descriptions cache (simulating existing device with old firmware)
        central.cache_coordinator.device_descriptions.add_device(
            interface_id="BidCos-RF",
            device_description={"ADDRESS": "VCU0000001", "TYPE": "HM-Test", "FIRMWARE": "1.0"},
        )

        coordinator = DeviceCoordinator(
            central_info=central,
            client_provider=central,
            config_provider=central,
            coordinator_provider=central,
            data_cache_provider=central.cache_coordinator.data_cache,
            data_point_provider=central,
            device_description_provider=central.cache_coordinator.device_descriptions,
            device_details_provider=central.cache_coordinator.device_details,
            event_bus_provider=central,
            event_publisher=central,
            event_subscription_manager=central,
            file_operations=central,
            parameter_visibility_provider=central.cache_coordinator.parameter_visibility,
            paramset_description_provider=central.cache_coordinator.paramset_descriptions,
            task_scheduler=central.looper,
        )  # type: ignore[arg-type]

        # Set client to return updated firmware version
        client._device_description_override = {"ADDRESS": "VCU0000001", "TYPE": "HM-Test", "FIRMWARE": "2.0"}

        # Refresh firmware data for specific device
        await coordinator.refresh_firmware_data(device_address="VCU0000001")

        # Verify cache was updated with new firmware version
        cached_description = central.cache_coordinator.device_descriptions.get_device_description(
            interface_id="BidCos-RF", address="VCU0000001"
        )
        assert cached_description["FIRMWARE"] == "2.0"


class TestDeviceCoordinatorCentralLinks:
    """Test central links operations."""

    @pytest.mark.asyncio
    async def test_create_central_links(self) -> None:
        """Create central links should call create_central_links on all devices."""
        central = _FakeCentral()
        coordinator = DeviceCoordinator(
            central_info=central,
            client_provider=central,
            config_provider=central,
            coordinator_provider=central,
            data_cache_provider=central.cache_coordinator.data_cache,
            data_point_provider=central,
            device_description_provider=central.cache_coordinator.device_descriptions,
            device_details_provider=central.cache_coordinator.device_details,
            event_bus_provider=central,
            event_publisher=central,
            event_subscription_manager=central,
            file_operations=central,
            parameter_visibility_provider=central.cache_coordinator.parameter_visibility,
            paramset_description_provider=central.cache_coordinator.paramset_descriptions,
            task_scheduler=central.looper,
        )  # type: ignore[arg-type]

        device1 = _FakeDevice(address="VCU0000001")
        device2 = _FakeDevice(address="VCU0000002")

        device1.create_central_links = AsyncMock()  # type: ignore[method-assign]
        device2.create_central_links = AsyncMock()  # type: ignore[method-assign]

        central.device_registry.add_device_sync(device=device1)
        central.device_registry.add_device_sync(device=device2)

        await coordinator.create_central_links()

        # Should have called create_central_links on all devices
        device1.create_central_links.assert_called_once()
        device2.create_central_links.assert_called_once()

    @pytest.mark.asyncio
    async def test_remove_central_links(self) -> None:
        """Remove central links should call remove_central_links on all devices."""
        central = _FakeCentral()
        coordinator = DeviceCoordinator(
            central_info=central,
            client_provider=central,
            config_provider=central,
            coordinator_provider=central,
            data_cache_provider=central.cache_coordinator.data_cache,
            data_point_provider=central,
            device_description_provider=central.cache_coordinator.device_descriptions,
            device_details_provider=central.cache_coordinator.device_details,
            event_bus_provider=central,
            event_publisher=central,
            event_subscription_manager=central,
            file_operations=central,
            parameter_visibility_provider=central.cache_coordinator.parameter_visibility,
            paramset_description_provider=central.cache_coordinator.paramset_descriptions,
            task_scheduler=central.looper,
        )  # type: ignore[arg-type]

        device1 = _FakeDevice(address="VCU0000001")
        device2 = _FakeDevice(address="VCU0000002")

        device1.remove_central_links = AsyncMock()  # type: ignore[method-assign]
        device2.remove_central_links = AsyncMock()  # type: ignore[method-assign]

        central.device_registry.add_device_sync(device=device1)
        central.device_registry.add_device_sync(device=device2)

        await coordinator.remove_central_links()

        # Should have called remove_central_links on all devices
        device1.remove_central_links.assert_called_once()
        device2.remove_central_links.assert_called_once()


class TestDeviceCoordinatorListDevices:
    """Test list devices operation."""

    def test_list_devices(self) -> None:
        """List devices should return device descriptions from cache."""
        central = _FakeCentral()
        coordinator = DeviceCoordinator(
            central_info=central,
            client_provider=central,
            config_provider=central,
            coordinator_provider=central,
            data_cache_provider=central.cache_coordinator.data_cache,
            data_point_provider=central,
            device_description_provider=central.cache_coordinator.device_descriptions,
            device_details_provider=central.cache_coordinator.device_details,
            event_bus_provider=central,
            event_publisher=central,
            event_subscription_manager=central,
            file_operations=central,
            parameter_visibility_provider=central.cache_coordinator.parameter_visibility,
            paramset_description_provider=central.cache_coordinator.paramset_descriptions,
            task_scheduler=central.looper,
        )  # type: ignore[arg-type]

        # Mock device descriptions cache
        expected_descriptions = [
            DeviceDescription(
                interface_id="BidCos-RF",
                address="VCU0000001",
                type="HM-LC-Sw1-Pl",
                paramsets=["MASTER", "VALUES"],
            ),
        ]
        central.cache_coordinator.device_descriptions.get_raw_device_descriptions = MagicMock(
            return_value=expected_descriptions
        )

        result = coordinator.list_devices(interface_id="BidCos-RF")

        assert result == expected_descriptions
        central.cache_coordinator.device_descriptions.get_raw_device_descriptions.assert_called_once_with(
            interface_id="BidCos-RF"
        )


class TestDeviceCoordinatorIntegration:
    """Integration tests for DeviceCoordinator."""

    @pytest.mark.asyncio
    async def test_full_device_lifecycle(self) -> None:
        """Test full device lifecycle (add, use, remove)."""
        central = _FakeCentral()
        coordinator = DeviceCoordinator(
            central_info=central,
            client_provider=central,
            config_provider=central,
            coordinator_provider=central,
            data_cache_provider=central.cache_coordinator.data_cache,
            data_point_provider=central,
            device_description_provider=central.cache_coordinator.device_descriptions,
            device_details_provider=central.cache_coordinator.device_details,
            event_bus_provider=central,
            event_publisher=central,
            event_subscription_manager=central,
            file_operations=central,
            parameter_visibility_provider=central.cache_coordinator.parameter_visibility,
            paramset_description_provider=central.cache_coordinator.paramset_descriptions,
            task_scheduler=central.looper,
        )  # type: ignore[arg-type]

        # Add device
        device = _FakeDevice(address="VCU0000001")
        device.remove = MagicMock()  # type: ignore[method-assign]

        central.device_registry.add_device_sync(device=device)

        # Verify device exists
        assert coordinator.get_device(address="VCU0000001") == device
        assert len(coordinator.devices) == 1

        # Remove device
        await coordinator.remove_device(device=device)

        # Verify device is removed
        assert coordinator.get_device(address="VCU0000001") is None
        assert len(coordinator.devices) == 0


class TestIdentifyDevicesMissingParamsets:
    """Tests for _identify_devices_missing_paramsets method."""

    def test_all_paramsets_missing(self) -> None:
        """Test that device is returned when all paramsets are missing."""
        # Cache is empty for this address
        paramset_cache_data: dict[str, dict[str, dict]] = {}
        coordinator = self._make_coordinator(paramset_cache_data=paramset_cache_data)

        device_descriptions: tuple[DeviceDescription, ...] = (
            {"ADDRESS": "CUX0000001:1", "PARAMSETS": ["VALUES", "MASTER"]},
        )

        result = coordinator._identify_devices_missing_paramsets(
            interface_id="test-CUxD", device_descriptions=device_descriptions
        )

        assert len(result) == 1
        assert result[0]["ADDRESS"] == "CUX0000001:1"

    def test_all_paramsets_present(self) -> None:
        """Test that no devices are returned when all paramsets are present."""
        # Cache has both VALUES and MASTER for the channel
        paramset_cache_data = {
            "CUX0000001:1": {"VALUES": {"STATE": {}}, "MASTER": {"CONFIG": {}}},
        }
        coordinator = self._make_coordinator(paramset_cache_data=paramset_cache_data)

        device_descriptions: tuple[DeviceDescription, ...] = (
            {"ADDRESS": "CUX0000001:1", "PARAMSETS": ["VALUES", "MASTER"]},
        )

        result = coordinator._identify_devices_missing_paramsets(
            interface_id="test-CUxD", device_descriptions=device_descriptions
        )

        assert result == ()

    def test_device_with_empty_paramsets(self) -> None:
        """Test that devices with empty PARAMSETS list are skipped."""
        paramset_cache_data: dict[str, dict[str, dict]] = {}
        coordinator = self._make_coordinator(paramset_cache_data=paramset_cache_data)

        device_descriptions: tuple[DeviceDescription, ...] = ({"ADDRESS": "CUX0000001", "PARAMSETS": []},)

        result = coordinator._identify_devices_missing_paramsets(
            interface_id="test-CUxD", device_descriptions=device_descriptions
        )

        # Should be empty since device has no expected paramsets
        assert result == ()

    def test_device_without_paramsets_field(self) -> None:
        """Test that devices without PARAMSETS field are skipped."""
        paramset_cache_data: dict[str, dict[str, dict]] = {}
        coordinator = self._make_coordinator(paramset_cache_data=paramset_cache_data)

        device_descriptions: tuple[DeviceDescription, ...] = (
            {"ADDRESS": "CUX0000001"},  # No PARAMSETS field
        )

        result = coordinator._identify_devices_missing_paramsets(
            interface_id="test-CUxD", device_descriptions=device_descriptions
        )

        # Should be empty since device has no expected paramsets
        assert result == ()

    def test_missing_one_paramset(self) -> None:
        """Test that device is returned when one paramset is missing."""
        # Cache only has VALUES, but device expects VALUES and MASTER
        paramset_cache_data = {
            "CUX0000001:1": {"VALUES": {"STATE": {}}},
        }
        coordinator = self._make_coordinator(paramset_cache_data=paramset_cache_data)

        device_descriptions: tuple[DeviceDescription, ...] = (
            {"ADDRESS": "CUX0000001:1", "PARAMSETS": ["VALUES", "MASTER"]},
        )

        result = coordinator._identify_devices_missing_paramsets(
            interface_id="test-CUxD", device_descriptions=device_descriptions
        )

        assert len(result) == 1
        assert result[0]["ADDRESS"] == "CUX0000001:1"

    def test_multiple_devices_mixed(self) -> None:
        """Test with multiple devices where some have missing paramsets."""
        paramset_cache_data = {
            # Device 1: has all paramsets
            "CUX0000001:1": {"VALUES": {"STATE": {}}, "MASTER": {"CONFIG": {}}},
            # Device 2: missing MASTER
            "CUX0000002:1": {"VALUES": {"STATE": {}}},
            # Device 3: has all paramsets
            "CUX0000003:1": {"VALUES": {"STATE": {}}, "MASTER": {"CONFIG": {}}},
        }
        coordinator = self._make_coordinator(paramset_cache_data=paramset_cache_data)

        device_descriptions: tuple[DeviceDescription, ...] = (
            {"ADDRESS": "CUX0000001:1", "PARAMSETS": ["VALUES", "MASTER"]},
            {"ADDRESS": "CUX0000002:1", "PARAMSETS": ["VALUES", "MASTER"]},
            {"ADDRESS": "CUX0000003:1", "PARAMSETS": ["VALUES", "MASTER"]},
        )

        result = coordinator._identify_devices_missing_paramsets(
            interface_id="test-CUxD", device_descriptions=device_descriptions
        )

        # Only device 2 should be in the result
        assert len(result) == 1
        assert result[0]["ADDRESS"] == "CUX0000002:1"

    def _make_coordinator(self, *, paramset_cache_data: dict[str, dict[str, dict]]) -> DeviceCoordinator:
        """Create a DeviceCoordinator with mocked paramset cache."""
        central = _FakeCentral()

        # Configure paramset_descriptions mock to return data based on address
        def get_channel_paramset_descriptions(*, interface_id: str, channel_address: str) -> dict:
            return paramset_cache_data.get(channel_address, {})

        central.cache_coordinator.paramset_descriptions.get_channel_paramset_descriptions = (
            get_channel_paramset_descriptions
        )

        return DeviceCoordinator(
            central_info=central,
            client_provider=central,
            config_provider=central,
            coordinator_provider=central,
            data_cache_provider=central.cache_coordinator.data_cache,
            data_point_provider=central,
            device_description_provider=central.cache_coordinator.device_descriptions,
            device_details_provider=central.cache_coordinator.device_details,
            event_bus_provider=central,
            event_publisher=central,
            event_subscription_manager=central,
            file_operations=central,
            parameter_visibility_provider=central.cache_coordinator.parameter_visibility,
            paramset_description_provider=central.cache_coordinator.paramset_descriptions,
            task_scheduler=central.looper,
        )  # type: ignore[arg-type]


class TestIdentifyMissingDeviceDescriptions:
    """
    Tests for _identify_missing_device_descriptions method.

    This method identifies device/channel descriptions whose ADDRESS is missing from cache,
    regardless of whether the parent device is known. This is critical for handling devices
    that were factory reset and re-paired with the same address (issue #2894).
    """

    def test_all_descriptions_missing(self) -> None:
        """Test that all descriptions are returned when cache is empty."""
        coordinator = self._make_coordinator(cached_addresses=frozenset())

        device_descriptions: tuple[DeviceDescription, ...] = (
            {"ADDRESS": "HEQ0128279:0", "PARENT": "HEQ0128279", "TYPE": "MAINTENANCE"},
            {"ADDRESS": "HEQ0128279:1", "PARENT": "HEQ0128279", "TYPE": "SHUTTER_CONTACT"},
        )

        result = coordinator._identify_missing_device_descriptions(
            interface_id="test-BidCos-RF", device_descriptions=device_descriptions
        )

        assert len(result) == 2
        assert {r["ADDRESS"] for r in result} == {"HEQ0128279:0", "HEQ0128279:1"}

    def test_all_descriptions_present(self) -> None:
        """Test that no descriptions are returned when all are cached."""
        coordinator = self._make_coordinator(cached_addresses=frozenset({"HEQ0128279", "HEQ0128279:0", "HEQ0128279:1"}))

        device_descriptions: tuple[DeviceDescription, ...] = (
            {"ADDRESS": "HEQ0128279:0", "PARENT": "HEQ0128279", "TYPE": "MAINTENANCE"},
            {"ADDRESS": "HEQ0128279:1", "PARENT": "HEQ0128279", "TYPE": "SHUTTER_CONTACT"},
        )

        result = coordinator._identify_missing_device_descriptions(
            interface_id="test-BidCos-RF", device_descriptions=device_descriptions
        )

        assert result == ()

    def test_comparison_with_identify_new_device_descriptions(self) -> None:
        """
        Test that _identify_missing differs from _identify_new when parent is known.

        _identify_new_device_descriptions checks the PARENT address.
        _identify_missing_device_descriptions checks the ADDRESS itself.

        For factory reset devices, the parent is known but channels are missing.
        """
        # Parent device is known
        coordinator = self._make_coordinator(cached_addresses=frozenset({"HEQ0128279"}))

        device_descriptions: tuple[DeviceDescription, ...] = (
            {"ADDRESS": "HEQ0128279:0", "PARENT": "HEQ0128279", "TYPE": "MAINTENANCE"},
            {"ADDRESS": "HEQ0128279:1", "PARENT": "HEQ0128279", "TYPE": "SHUTTER_CONTACT"},
        )

        # _identify_new returns empty (parent is known)
        new_result = coordinator._identify_new_device_descriptions(
            interface_id="test-BidCos-RF", device_descriptions=device_descriptions
        )
        assert new_result == ()

        # _identify_missing returns the channels (addresses are not in cache)
        missing_result = coordinator._identify_missing_device_descriptions(
            interface_id="test-BidCos-RF", device_descriptions=device_descriptions
        )
        assert len(missing_result) == 2

    def test_device_entry_without_parent(self) -> None:
        """Test device entries (without PARENT) are also checked."""
        coordinator = self._make_coordinator(cached_addresses=frozenset())

        device_descriptions: tuple[DeviceDescription, ...] = (
            {"ADDRESS": "HEQ0128279", "TYPE": "HM-Sec-SC"},  # Device entry, no PARENT
        )

        result = coordinator._identify_missing_device_descriptions(
            interface_id="test-BidCos-RF", device_descriptions=device_descriptions
        )

        assert len(result) == 1
        assert result[0]["ADDRESS"] == "HEQ0128279"

    def test_mixed_some_channels_missing(self) -> None:
        """Test with multiple devices where some channels are missing."""
        # Device 1: all channels present, Device 2: channels missing
        coordinator = self._make_coordinator(cached_addresses=frozenset({"DEV001", "DEV001:0", "DEV001:1", "DEV002"}))

        device_descriptions: tuple[DeviceDescription, ...] = (
            {"ADDRESS": "DEV001:0", "PARENT": "DEV001", "TYPE": "MAINTENANCE"},
            {"ADDRESS": "DEV001:1", "PARENT": "DEV001", "TYPE": "SENSOR"},
            {"ADDRESS": "DEV002:0", "PARENT": "DEV002", "TYPE": "MAINTENANCE"},
            {"ADDRESS": "DEV002:1", "PARENT": "DEV002", "TYPE": "SENSOR"},
        )

        result = coordinator._identify_missing_device_descriptions(
            interface_id="test-BidCos-RF", device_descriptions=device_descriptions
        )

        # Only DEV002 channels should be identified as missing
        assert len(result) == 2
        assert {r["ADDRESS"] for r in result} == {"DEV002:0", "DEV002:1"}

    def test_parent_known_but_channels_missing_factory_reset_scenario(self) -> None:
        """
        Test the factory reset scenario: parent device known but channels missing.

        This is the critical case for issue #2894:
        1. User performs factory reset on device (5sec button press, red blinking, etc.)
        2. Device is re-paired to CCU
        3. Since device was known to CCU, old configuration is restored
        4. Device appears in CCU device list (not inbox) with old name
        5. CCU sends newDevices with channel descriptions
        6. But parent address (HEQ0128279) is already in aiohomematic cache
        7. Without the fix, channels would not be cached -> device disappears from HA
        """
        # Only parent device is known, channels are missing
        coordinator = self._make_coordinator(cached_addresses=frozenset({"HEQ0128279"}))

        device_descriptions: tuple[DeviceDescription, ...] = (
            {"ADDRESS": "HEQ0128279:0", "PARENT": "HEQ0128279", "TYPE": "MAINTENANCE"},
            {"ADDRESS": "HEQ0128279:1", "PARENT": "HEQ0128279", "TYPE": "SHUTTER_CONTACT"},
        )

        result = coordinator._identify_missing_device_descriptions(
            interface_id="test-BidCos-RF", device_descriptions=device_descriptions
        )

        # Both channel descriptions should be identified as missing
        assert len(result) == 2
        assert {r["ADDRESS"] for r in result} == {"HEQ0128279:0", "HEQ0128279:1"}

    def _make_coordinator(self, *, cached_addresses: frozenset[str]) -> DeviceCoordinator:
        """Create a DeviceCoordinator with mocked device descriptions cache."""
        central = _FakeCentral()

        # Configure device_descriptions mock to return the specified addresses
        central.cache_coordinator.device_descriptions.get_addresses = lambda *, interface_id: cached_addresses
        central.cache_coordinator.device_descriptions.has_address = lambda *, interface_id, address: (
            address in cached_addresses
        )

        return DeviceCoordinator(
            central_info=central,
            client_provider=central,
            config_provider=central,
            coordinator_provider=central,
            data_cache_provider=central.cache_coordinator.data_cache,
            data_point_provider=central,
            device_description_provider=central.cache_coordinator.device_descriptions,
            device_details_provider=central.cache_coordinator.device_details,
            event_bus_provider=central,
            event_publisher=central,
            event_subscription_manager=central,
            file_operations=central,
            parameter_visibility_provider=central.cache_coordinator.parameter_visibility,
            paramset_description_provider=central.cache_coordinator.paramset_descriptions,
            task_scheduler=central.looper,
        )  # type: ignore[arg-type]


class _BuildableDevice:
    """Fake device returned by a patched ``Device`` constructor during create_devices tests."""

    def __init__(self, *, address: str, interface_id: str) -> None:
        """Initialize a buildable fake device."""
        self.address = address
        self.interface_id = interface_id
        self.finalize_init_called = False

    async def finalize_init(self) -> None:
        """Record that finalize_init was awaited."""
        self.finalize_init_called = True


def _make_create_devices_coordinator() -> tuple[DeviceCoordinator, _FakeCentral]:
    """Create a DeviceCoordinator wired with the prerequisites of ``create_devices``."""
    central = _FakeCentral()
    # create_devices guards on has_clients and dispatches via event_coordinator.
    central.client_coordinator.has_clients = True  # type: ignore[attr-defined]
    central.event_coordinator = MagicMock()  # type: ignore[attr-defined]

    coordinator = DeviceCoordinator(
        central_info=central,
        client_provider=central,
        config_provider=central,
        coordinator_provider=central,
        data_cache_provider=central.cache_coordinator.data_cache,
        data_point_provider=central,
        device_description_provider=central.cache_coordinator.device_descriptions,
        device_details_provider=central.cache_coordinator.device_details,
        event_bus_provider=central,
        event_publisher=central,
        event_subscription_manager=central,
        file_operations=central,
        parameter_visibility_provider=central.cache_coordinator.parameter_visibility,
        paramset_description_provider=central.cache_coordinator.paramset_descriptions,
        task_scheduler=central.looper,
    )  # type: ignore[arg-type]
    return coordinator, central


class TestDeviceCoordinatorCreateDevicesInterruption:
    """
    Cover interruption handling of ``DeviceCoordinator.create_devices``.

    Regression guard for issue #3213: when device creation is interrupted by a
    ``CancelledError`` (e.g. Home Assistant cancelling a slow config-entry setup, or the
    event loop being blocked past its timeout), creation must not fail silently. The
    interruption is logged and propagates; already-built devices are not dispatched.
    """

    @pytest.mark.asyncio
    async def test_create_devices_completes_without_warning(self, caplog: pytest.LogCaptureFixture) -> None:
        """An uninterrupted run dispatches devices and emits no interruption warning."""
        coordinator, central = _make_create_devices_coordinator()

        with (
            patch(
                "aiohomematic.central.coordinators.device.Device",
                side_effect=lambda *, context: _BuildableDevice(
                    address=context.device_address, interface_id=context.interface_id
                ),
            ),
            patch("aiohomematic.central.coordinators.device.create_data_points_and_events"),
            patch("aiohomematic.central.coordinators.device.create_custom_data_points"),
            patch("aiohomematic.central.coordinators.device.create_week_profile_data_point"),
            patch("aiohomematic.central.coordinators.device._get_new_data_points", return_value={}),
            patch("aiohomematic.central.coordinators.device._get_new_event_groups", return_value=()),
            caplog.at_level(logging.WARNING, logger="aiohomematic.central.coordinators.device"),
        ):
            await coordinator.create_devices(
                new_device_addresses={"test-interface": {"VCU0000001", "VCU0000002"}},
                source=SourceOfDeviceCreation.CACHE,
            )

        assert not any("CREATE_DEVICES interrupted" in r.getMessage() for r in caplog.records)
        # All devices dispatched and registered.
        central.event_coordinator.publish_system_event.assert_called_once()  # type: ignore[attr-defined]
        assert len(central.device_registry.get_device_addresses()) == 2

    @pytest.mark.asyncio
    async def test_create_devices_logs_warning_when_cancelled_mid_loop(self, caplog: pytest.LogCaptureFixture) -> None:
        """A CancelledError mid-loop must surface a warning and propagate (not vanish silently)."""
        coordinator, central = _make_create_devices_coordinator()

        # add_device succeeds for the first device, then a CancelledError interrupts the run
        # (mirrors the production log where the loop died at ``await add_device`` of device 40/88).
        add_calls = {"count": 0}
        real_add = central.device_registry.add_device

        async def _add_device_then_cancel(*, device: object) -> None:
            add_calls["count"] += 1
            if add_calls["count"] == 2:
                raise asyncio.CancelledError
            await real_add(device=device)  # type: ignore[arg-type]

        central.device_registry.add_device = _add_device_then_cancel  # type: ignore[assignment]

        with (
            patch(
                "aiohomematic.central.coordinators.device.Device",
                side_effect=lambda *, context: _BuildableDevice(
                    address=context.device_address, interface_id=context.interface_id
                ),
            ),
            patch("aiohomematic.central.coordinators.device.create_data_points_and_events"),
            patch("aiohomematic.central.coordinators.device.create_custom_data_points"),
            patch("aiohomematic.central.coordinators.device.create_week_profile_data_point"),
            caplog.at_level(logging.WARNING, logger="aiohomematic.central.coordinators.device"),
            pytest.raises(asyncio.CancelledError),
        ):
            await coordinator.create_devices(
                new_device_addresses={"test-interface": {"VCU0000001", "VCU0000002", "VCU0000003"}},
                source=SourceOfDeviceCreation.CACHE,
            )

        # The interruption is observable instead of silent.
        warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert any("CREATE_DEVICES interrupted" in msg and "of 3" in msg for msg in warnings), warnings

        # Already-built devices were NOT dispatched to consumers (no DEVICES_CREATED event).
        central.event_coordinator.publish_system_event.assert_not_called()  # type: ignore[attr-defined]

        # Exactly one device made it into the registry before the interruption (stranded).
        assert len(central.device_registry.get_device_addresses()) == 1
