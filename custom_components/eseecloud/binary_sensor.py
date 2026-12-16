"""Binary-sensor platform: `on` for MOTION_TTL_SECONDS after an alarm."""
from __future__ import annotations

import logging
from datetime import datetime, timedelta

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .const import (
    CONF_DEVICE_NAME,
    CONF_ESEEID,
    DATA_COORDINATOR,
    DOMAIN,
    MOTION_EVENT_TYPES,
    MOTION_TTL_SECONDS,
)
from .coordinator import CoordinatorData, EseeAlarmCoordinator

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: EseeAlarmCoordinator = hass.data[DOMAIN][entry.entry_id][
        DATA_COORDINATOR
    ]
    async_add_entities([EseeMotionBinarySensor(coordinator, entry)])


class EseeMotionBinarySensor(
    CoordinatorEntity[EseeAlarmCoordinator], BinarySensorEntity
):
    """Momentary motion sensor driven by the cloud alarm feed."""

    _attr_has_entity_name = True
    _attr_name = "Motion"
    _attr_device_class = BinarySensorDeviceClass.MOTION

    def __init__(
        self, coordinator: EseeAlarmCoordinator, entry: ConfigEntry
    ) -> None:
        super().__init__(coordinator)
        self._entry = entry
        self._eseeid = entry.data[CONF_ESEEID]
        self._device_name = entry.data.get(CONF_DEVICE_NAME, self._eseeid)
        self._attr_unique_id = f"{self._eseeid}_motion"
        self._attr_is_on = False
        self._last_motion_at: datetime | None = None
        self._cancel_reset = None

    @property
    def device_info(self) -> DeviceInfo:
        return DeviceInfo(
            identifiers={(DOMAIN, self._eseeid)},
            name=self._device_name,
            manufacturer="EseeCloud",
            model="Cloud camera",
        )

    @property
    def extra_state_attributes(self) -> dict:
        return {
            "last_motion_at": self._last_motion_at.isoformat()
            if self._last_motion_at
            else None,
        }

    @callback
    def _handle_coordinator_update(self) -> None:
        data: CoordinatorData | None = self.coordinator.data
        if not data or not data.new_keys:
            super()._handle_coordinator_update()
            return

        new_motion = [
            ev
            for ev in data.events
            if ev.unique_key in data.new_keys
            and ev.event_type in MOTION_EVENT_TYPES
        ]
        if new_motion:
            self._attr_is_on = True
            self._last_motion_at = dt_util.utcnow()
            if self._cancel_reset is not None:
                self._cancel_reset()
            self._cancel_reset = async_call_later(
                self.hass, MOTION_TTL_SECONDS, self._reset
            )

        super()._handle_coordinator_update()

    @callback
    def _reset(self, _now) -> None:
        self._cancel_reset = None
        if self._attr_is_on:
            self._attr_is_on = False
            self.async_write_ha_state()

    async def async_will_remove_from_hass(self) -> None:
        if self._cancel_reset is not None:
            self._cancel_reset()
            self._cancel_reset = None
