# SPDX-License-Identifier: MIT
# Copyright (c) 2021-2026
"""Module for data points implemented using the update category."""

from datetime import datetime
from typing import Final, override

from aiohomematic.const import (
    HMIP_FIRMWARE_UPDATE_IN_PROGRESS_STATES,
    HMIP_FIRMWARE_UPDATE_READY_STATES,
    DataPointCategory,
    Interface,
)
from aiohomematic.decorators import inspector
from aiohomematic.interfaces import DeviceProtocol
from aiohomematic.model.data_point import CallbackDataPoint
from aiohomematic.model.support import DataPointPathData, generate_unique_id
from aiohomematic.property_decorators import DelegatedProperty
from aiohomematic.type_aliases import UnsubscribeCallback

__all__ = ["DpUpdate"]


class DpUpdate(CallbackDataPoint):
    """
    Implementation of a update.

    This is a default data point that gets automatically generated.
    """

    __slots__ = ("_device", "_unsubscribe_firmware_updated")

    _category = DataPointCategory.UPDATE

    def __init__(self, *, device: DeviceProtocol) -> None:
        """Initialize the callback data_point."""
        self._device: Final = device
        self._unsubscribe_firmware_updated: UnsubscribeCallback | None = None
        super().__init__(
            unique_id=generate_unique_id(
                config_provider=device.config_provider,
                address=device.address,
                parameter="Update",
            ),
            central_info=device.central_info,
            event_bus_provider=device.event_bus_provider,
            event_publisher=device.event_publisher,
            task_scheduler=device.task_scheduler,
            paramset_description_provider=device.paramset_description_provider,
            parameter_visibility_provider=device.parameter_visibility_provider,
        )
        self._set_modified_at(modified_at=datetime.now())

    available: Final = DelegatedProperty[bool](path="_device.available")
    device: Final = DelegatedProperty[DeviceProtocol](path="_device")
    firmware: Final = DelegatedProperty[str | None](path="_device.firmware")
    firmware_update_state: Final = DelegatedProperty[str | None](path="_device.firmware_update_state")

    @property
    def full_name(self) -> str:
        """Return the full name of the data_point."""
        return f"{self._device.name} Update"

    @property
    def in_progress(self) -> bool:
        """Update installation progress."""
        if self._device.interface == Interface.HMIP_RF:
            return self._device.firmware_update_state in HMIP_FIRMWARE_UPDATE_IN_PROGRESS_STATES
        return False

    @property
    def latest_firmware(self) -> str | None:
        """Latest firmware available for install."""
        if self._device.available_firmware and (
            (
                self._device.interface == Interface.HMIP_RF
                and self._device.firmware_update_state in HMIP_FIRMWARE_UPDATE_READY_STATES
            )
            or self._device.interface in (Interface.BIDCOS_RF, Interface.BIDCOS_WIRED)
        ):
            return self._device.available_firmware
        return self._device.firmware

    @property
    def name(self) -> str:
        """Return the name of the data_point."""
        return "Update"

    @property
    def translation_key(self) -> str:
        """Return translation key for Home Assistant."""
        return "device_update"

    @override
    def cleanup_subscriptions(self) -> None:
        """Clean up the firmware subscription and all EventBus subscriptions of this data point."""
        self._drop_firmware_subscription()
        super().cleanup_subscriptions()

    async def on_config_changed(self) -> None:
        """Do what is needed on device config change."""

    @inspector
    async def refresh_firmware_data(self) -> None:
        """Refresh device firmware data."""
        await self._device.device_data_refresher.refresh_firmware_data(device_address=self._device.address)
        self._set_modified_at(modified_at=datetime.now())

    @override
    def register(self) -> None:
        """Mark update data point as registered and follow the device's firmware changes."""
        self._is_registered = True
        if self._unsubscribe_firmware_updated is None:
            self._unsubscribe_firmware_updated = self._device.subscribe_to_firmware_updated(
                handler=self._on_firmware_updated
            )

    @override
    def unregister(self) -> None:
        """Mark update data point as no longer registered and stop following firmware changes."""
        self._is_registered = False
        self._drop_firmware_subscription()

    @inspector
    async def update_firmware(self, *, refresh_after_update_intervals: tuple[int, ...]) -> bool:
        """Turn the update on."""
        return await self._device.update_firmware(refresh_after_update_intervals=refresh_after_update_intervals)

    def _drop_firmware_subscription(self) -> None:
        """Unsubscribe from the device's firmware changes."""
        if self._unsubscribe_firmware_updated is not None:
            self._unsubscribe_firmware_updated()
            self._unsubscribe_firmware_updated = None

    @override
    def _get_path_data(self) -> DataPointPathData:
        """Return the path data of the data_point."""
        return DataPointPathData(
            interface=None,
            address=self._device.address,
            channel_no=None,
            kind=DataPointCategory.UPDATE,
        )

    @override
    def _get_signature(self) -> str:
        """Return the signature of the data_point."""
        return f"{self._category}/{self._device.model}"

    def _on_firmware_updated(self) -> None:
        """Publish the state change of the update data point when the device firmware data changed."""
        self._set_modified_at(modified_at=datetime.now())
        self.publish_data_point_updated_event()
