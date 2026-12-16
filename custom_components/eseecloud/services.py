"""EseeCloud services (PTZ, etc.)."""
from __future__ import annotations

import asyncio
import logging
from typing import Any

import voluptuous as vol
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.helpers import config_validation as cv

from .const import DATA_CAPABILITIES, DATA_DEVICE, DOMAIN
from ._vendor_lib.cloud_p2p import PTZ_ACTIONS, CloudP2PControl

_LOGGER = logging.getLogger(__name__)

SERVICE_PTZ = "ptz_move"

_PTZ_SCHEMA = vol.Schema({
    vol.Required("eseeid"): cv.string,
    vol.Required("action"): vol.In(sorted(PTZ_ACTIONS)),
    vol.Optional("speed", default=6): vol.All(
        vol.Coerce(int), vol.Range(min=3, max=8),
    ),
    vol.Optional("channel", default=0): vol.All(
        vol.Coerce(int), vol.Range(min=0, max=63),
    ),
    vol.Optional("preset", default=0): vol.All(
        vol.Coerce(int), vol.Range(min=0, max=255),
    ),
    vol.Optional("duration"): vol.All(
        vol.Coerce(float), vol.Range(min=0.0, max=10.0),
    ),
})


async def async_register_services(hass: HomeAssistant) -> None:
    """Register the eseecloud.* services, idempotent."""
    if hass.services.has_service(DOMAIN, SERVICE_PTZ):
        return

    async def _handle_ptz(call: ServiceCall) -> None:
        eseeid = str(call.data["eseeid"])
        action = call.data["action"]
        duration = call.data.get("duration")

        # Resolve which entry owns this eseeid
        bucket = _bucket_for_eseeid(hass, eseeid)
        if bucket is None:
            raise ValueError(f"eseeid {eseeid!r} is not configured")
        device = bucket.get(DATA_DEVICE)
        caps = bucket.get(DATA_CAPABILITIES) or {}
        if device is None:
            raise ValueError(f"no cached device record for {eseeid!r}")
        if not caps.get("ptz"):
            _LOGGER.warning(
                "PTZ service called for %s which does not advertise PTZ support — "
                "sending anyway, the device may reject", eseeid,
            )

        speed = call.data["speed"]
        channel = call.data["channel"]
        preset = call.data["preset"]

        def _blocking() -> None:
            with CloudP2PControl(
                eseeid=str(device.eseeid),
                serial_id=device.serial_id,
                device_password=device.device_password,
            ) as c:
                c.ptz(action, channel=channel, speed=speed, preset=preset)
                if duration is not None and action not in ("stop",) \
                        and not action.startswith("preset"):
                    import time
                    time.sleep(float(duration))
                    c.ptz("stop", channel=channel)

        await hass.async_add_executor_job(_blocking)

    hass.services.async_register(
        DOMAIN, SERVICE_PTZ, _handle_ptz, schema=_PTZ_SCHEMA,
    )
    _LOGGER.debug("registered service %s.%s", DOMAIN, SERVICE_PTZ)


async def async_unregister_services(hass: HomeAssistant) -> None:
    if hass.services.has_service(DOMAIN, SERVICE_PTZ):
        hass.services.async_remove(DOMAIN, SERVICE_PTZ)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _bucket_for_eseeid(hass: HomeAssistant, eseeid: str) -> dict[str, Any] | None:
    """Return the per-entry hass.data bucket that owns ``eseeid`` or None."""
    for bucket in (hass.data.get(DOMAIN) or {}).values():
        dev = bucket.get(DATA_DEVICE)
        if dev is not None and str(dev.eseeid) == eseeid:
            return bucket
    return None
