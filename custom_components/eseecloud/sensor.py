"""Sensor platform: expose last-event timestamp + last-event type."""
from __future__ import annotations

from datetime import datetime, timezone

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import CONF_DEVICE_NAME, CONF_ESEEID, DATA_COORDINATOR, DOMAIN
from .coordinator import EseeAlarmCoordinator


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: EseeAlarmCoordinator = hass.data[DOMAIN][entry.entry_id][
        DATA_COORDINATOR
    ]
    async_add_entities(
        [
            EseeLastEventTimestamp(coordinator, entry),
            EseeLastEventType(coordinator, entry),
        ]
    )


class _BaseEseeSensor(CoordinatorEntity[EseeAlarmCoordinator], SensorEntity):
    _attr_has_entity_name = True

    def __init__(self, coordinator: EseeAlarmCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator)
        self._eseeid = entry.data[CONF_ESEEID]
        self._device_name = entry.data.get(CONF_DEVICE_NAME, self._eseeid)

    @property
    def device_info(self) -> DeviceInfo:
        return DeviceInfo(
            identifiers={(DOMAIN, self._eseeid)},
            name=self._device_name,
            manufacturer="EseeCloud",
            model="Cloud camera",
        )


class EseeLastEventTimestamp(_BaseEseeSensor):
    _attr_name = "Last event"
    _attr_device_class = SensorDeviceClass.TIMESTAMP

    def __init__(self, coordinator, entry) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{self._eseeid}_last_event_ts"

    @property
    def native_value(self) -> datetime | None:
        ev = self.coordinator.data.latest if self.coordinator.data else None
        if not ev or not ev.dev_time:
            return None
        return datetime.fromtimestamp(ev.dev_time, tz=timezone.utc)


class EseeLastEventType(_BaseEseeSensor):
    _attr_name = "Last event type"

    def __init__(self, coordinator, entry) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{self._eseeid}_last_event_type"

    @property
    def native_value(self) -> str | None:
        ev = self.coordinator.data.latest if self.coordinator.data else None
        if not ev:
            return None
        return ev.event_type or None
