"""Event platform for EseeCloud — one EventEntity per channel."""
from __future__ import annotations

import logging
from collections import defaultdict

from homeassistant.components.event import EventDeviceClass, EventEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import (
    CONF_DEVICE_NAME,
    CONF_ESEEID,
    DATA_COORDINATOR,
    DOMAIN,
    EVENT_TYPE_AI_HUMAN,
    EVENT_TYPE_AI_PET,
    EVENT_TYPE_AI_VEHICLE,
    EVENT_TYPE_AI_PACKAGE,
    EVENT_TYPE_DOORBELL,
    EVENT_TYPE_FACE,
    EVENT_TYPE_HUMAN_INFRARED,
    EVENT_TYPE_HUMANOID,
    EVENT_TYPE_INFRARED,
    EVENT_TYPE_MOTION,
    EVENT_TYPE_VIDEO_COVER,
)
from .coordinator import CoordinatorData, EseeAlarmCoordinator

_LOGGER = logging.getLogger(__name__)

EVENT_TYPES: tuple[str, ...] = (
    EVENT_TYPE_MOTION,
    EVENT_TYPE_HUMANOID,
    EVENT_TYPE_INFRARED,
    EVENT_TYPE_HUMAN_INFRARED,
    EVENT_TYPE_FACE,
    EVENT_TYPE_VIDEO_COVER,
    EVENT_TYPE_AI_HUMAN,
    EVENT_TYPE_AI_PET,
    EVENT_TYPE_AI_VEHICLE,
    EVENT_TYPE_AI_PACKAGE,
    EVENT_TYPE_DOORBELL,
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: EseeAlarmCoordinator = hass.data[DOMAIN][entry.entry_id][
        DATA_COORDINATOR
    ]

    # Build an entity per channel that has appeared so far.  For most cheap
    # single-channel cameras this is just [0]; NVRs will show more as events
    # arrive.  We create channel 0 unconditionally so it appears immediately.
    seen_channels: set[int] = {0}
    if coordinator.data:
        for ev in coordinator.data.events:
            seen_channels.add(ev.channel)
    entities = [
        EseeAlarmEventEntity(coordinator, entry, ch) for ch in sorted(seen_channels)
    ]
    async_add_entities(entities)

    # Dynamically add entities for new channels as they appear.
    known: set[int] = set(seen_channels)

    @callback
    def _maybe_add_channels() -> None:
        if not coordinator.data:
            return
        new = {ev.channel for ev in coordinator.data.events} - known
        if not new:
            return
        known.update(new)
        async_add_entities(
            EseeAlarmEventEntity(coordinator, entry, ch) for ch in sorted(new)
        )

    entry.async_on_unload(coordinator.async_add_listener(_maybe_add_channels))


class EseeAlarmEventEntity(
    CoordinatorEntity[EseeAlarmCoordinator], EventEntity
):
    """Fires every time a new alarm arrives for this channel."""

    _attr_has_entity_name = True
    _attr_device_class = EventDeviceClass.MOTION
    _attr_event_types = EVENT_TYPES

    def __init__(
        self,
        coordinator: EseeAlarmCoordinator,
        entry: ConfigEntry,
        channel: int,
    ) -> None:
        super().__init__(coordinator)
        self._entry = entry
        self._channel = channel
        self._eseeid = entry.data[CONF_ESEEID]
        self._device_name = entry.data.get(CONF_DEVICE_NAME, self._eseeid)
        self._attr_unique_id = f"{self._eseeid}_ch{channel}_alarm"
        self._attr_name = f"Channel {channel} alarm"

    @property
    def device_info(self) -> DeviceInfo:
        return DeviceInfo(
            identifiers={(DOMAIN, self._eseeid)},
            name=self._device_name,
            manufacturer="EseeCloud",
            model="Cloud camera",
        )

    @callback
    def _handle_coordinator_update(self) -> None:
        data: CoordinatorData | None = self.coordinator.data
        if not data or not data.new_keys:
            super()._handle_coordinator_update()
            return

        # Multiple events may have arrived in a single refresh; fire them in
        # chronological order (oldest first) so history stays coherent.
        new_events = [
            ev
            for ev in data.events
            if ev.unique_key in data.new_keys and ev.channel == self._channel
        ]
        for ev in sorted(new_events, key=lambda e: e.dev_time):
            event_type = ev.event_type if ev.event_type in EVENT_TYPES else EVENT_TYPE_MOTION
            self._trigger_event(
                event_type,
                {
                    "dev_time": ev.dev_time,
                    "message_id": ev.message_id,
                    "raw_event_type": ev.event_type,
                },
            )
        super()._handle_coordinator_update()
