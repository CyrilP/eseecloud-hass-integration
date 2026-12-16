"""PTZ button entities for EseeCloud cameras.

Six buttons per camera that support PTZ: up, down, left, right, zoom in,
zoom out.  Each press sends a short directional move (default 500 ms)
followed by a stop.  For more control, use the ``eseecloud.ptz_move``
service directly.
"""
from __future__ import annotations

import logging
import time

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from ._vendor_lib.cloud_p2p import CloudP2PControl
from .const import (
    CONF_DEVICE_NAME,
    DATA_CAPABILITIES,
    DATA_DEVICE,
    DOMAIN,
)

_LOGGER = logging.getLogger(__name__)

# (button key, action, icon, display name)
_BUTTONS: list[tuple[str, str, str, str]] = [
    ("ptz_up",        "up",        "mdi:arrow-up-bold",         "PTZ up"),
    ("ptz_down",      "down",      "mdi:arrow-down-bold",       "PTZ down"),
    ("ptz_left",      "left",      "mdi:arrow-left-bold",       "PTZ left"),
    ("ptz_right",     "right",     "mdi:arrow-right-bold",      "PTZ right"),
    ("ptz_zoom_in",   "zoom_in",   "mdi:magnify-plus-outline",  "PTZ zoom in"),
    ("ptz_zoom_out",  "zoom_out",  "mdi:magnify-minus-outline", "PTZ zoom out"),
]

_PRESS_DURATION_SEC = 0.5


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    bucket = hass.data[DOMAIN][entry.entry_id]
    device = bucket.get(DATA_DEVICE)
    caps = bucket.get(DATA_CAPABILITIES) or {}
    if device is None:
        return
    if not caps.get("ptz"):
        _LOGGER.debug("camera %s doesn't support PTZ; no buttons added",
                      device.eseeid)
        return

    speed = int(caps.get("ptz_speed") or 6)
    entities = [
        _PtzButton(device, entry, key=key, action=action, icon=icon,
                    display_name=name, speed=speed)
        for key, action, icon, name in _BUTTONS
    ]
    async_add_entities(entities)


class _PtzButton(ButtonEntity):
    _attr_has_entity_name = True

    def __init__(self, device, entry: ConfigEntry, *, key: str, action: str,
                 icon: str, display_name: str, speed: int) -> None:
        self._device = device
        self._eseeid = str(device.eseeid)
        self._device_name = entry.data.get(CONF_DEVICE_NAME, self._eseeid)
        self._action = action
        self._speed = speed
        self._attr_unique_id = f"{self._eseeid}_{key}"
        self._attr_name = display_name
        self._attr_icon = icon

    @property
    def device_info(self) -> DeviceInfo:
        return DeviceInfo(
            identifiers={(DOMAIN, self._eseeid)},
            name=self._device_name,
            manufacturer="EseeCloud",
            model="Cloud camera",
        )

    async def async_press(self) -> None:
        await self.hass.async_add_executor_job(self._do_press)

    def _do_press(self) -> None:
        try:
            with CloudP2PControl(
                eseeid=self._eseeid,
                serial_id=self._device.serial_id,
                device_password=self._device.device_password,
            ) as c:
                c.ptz(self._action, channel=0, speed=self._speed)
                time.sleep(_PRESS_DURATION_SEC)
                c.ptz("stop", channel=0)
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("PTZ %s failed on %s: %s",
                            self._action, self._eseeid, err)
