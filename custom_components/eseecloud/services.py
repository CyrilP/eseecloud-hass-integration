"""EseeCloud services (PTZ, playback)."""
from __future__ import annotations

import asyncio
import datetime
import logging
import os
from typing import Any

import voluptuous as vol
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.helpers import config_validation as cv

from .const import DATA_CAPABILITIES, DATA_DEVICE, DOMAIN
from ._vendor_lib.cloud_p2p import PTZ_ACTIONS, CloudP2PControl, PlaybackSession

_LOGGER = logging.getLogger(__name__)

SERVICE_PTZ = "ptz_move"
SERVICE_DOWNLOAD_CLIP = "download_clip"
SERVICE_LIST_RECORDINGS = "list_recordings"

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

_DOWNLOAD_CLIP_SCHEMA = vol.Schema({
    vol.Required("eseeid"): cv.string,
    vol.Required("start_time"): vol.Any(vol.Coerce(int), cv.datetime),
    vol.Required("output_path"): cv.string,
    vol.Optional("channel", default=0): vol.All(
        vol.Coerce(int), vol.Range(min=0, max=63),
    ),
    vol.Optional("max_seconds"): vol.All(
        vol.Coerce(float), vol.Range(min=1.0, max=300.0),
    ),
})

_LIST_RECORDINGS_SCHEMA = vol.Schema({
    vol.Required("eseeid"): cv.string,
    vol.Optional("start_time"): vol.Any(vol.Coerce(int), cv.datetime),
    vol.Optional("end_time"): vol.Any(vol.Coerce(int), cv.datetime),
    vol.Optional("channel", default=0): vol.All(
        vol.Coerce(int), vol.Range(min=0, max=63),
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

    async def _handle_download_clip(call: ServiceCall) -> dict:
        eseeid = str(call.data["eseeid"])
        start_time = call.data["start_time"]
        output_path = call.data["output_path"]
        channel = int(call.data.get("channel", 0))
        max_seconds = call.data.get("max_seconds")

        if isinstance(start_time, datetime.datetime):
            start_ts = int(start_time.timestamp())
        else:
            start_ts = int(start_time)

        bucket = _bucket_for_eseeid(hass, eseeid)
        if bucket is None:
            raise ValueError(f"eseeid {eseeid!r} is not configured")
        device = bucket.get(DATA_DEVICE)
        if device is None:
            raise ValueError(f"no cached device record for {eseeid!r}")

        def _blocking() -> dict:
            from ._vendor_lib.cloud_p2p import PlaybackRecord
            with PlaybackSession(
                eseeid=str(device.eseeid),
                serial_id=device.serial_id,
                device_password=device.device_password,
            ) as p:
                # Search the day containing start_ts to find the real record
                day_start = start_ts - (start_ts % 86400)
                day_end = day_start + 86400 - 1
                recs = p.list_recordings(day_start, day_end, channel=channel)
                # Find the record closest to start_ts (within ±30 s)
                target = None
                for r in recs:
                    if abs(r.start_time - start_ts) <= 30:
                        target = r
                        break
                if target is None:
                    raise ValueError(
                        f"no recording found near {start_ts} "
                        f"(unix). available: "
                        f"{[r.start_time for r in recs]}"
                    )
                result = p.download_clip(
                    target, output_path,
                    channel=channel, max_seconds=max_seconds,
                )
                result["start_time"] = target.start_time
                result["end_time"] = target.end_time
                result["output_path"] = output_path
                return result

        return await hass.async_add_executor_job(_blocking)

    hass.services.async_register(
        DOMAIN, SERVICE_DOWNLOAD_CLIP, _handle_download_clip,
        schema=_DOWNLOAD_CLIP_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )

    async def _handle_list_recordings(call: ServiceCall) -> dict:
        eseeid = str(call.data["eseeid"])
        channel = int(call.data.get("channel", 0))

        start_time = call.data.get("start_time")
        end_time = call.data.get("end_time")
        if start_time is None or end_time is None:
            # Default: today (UTC)
            now = datetime.datetime.now(datetime.timezone.utc)
            day_start = datetime.datetime(
                now.year, now.month, now.day,
                tzinfo=datetime.timezone.utc,
            )
            if start_time is None:
                start_time = int(day_start.timestamp())
            if end_time is None:
                end_time = int(day_start.timestamp()) + 86400 - 1

        if isinstance(start_time, datetime.datetime):
            start_time = int(start_time.timestamp())
        if isinstance(end_time, datetime.datetime):
            end_time = int(end_time.timestamp())

        bucket = _bucket_for_eseeid(hass, eseeid)
        if bucket is None:
            raise ValueError(f"eseeid {eseeid!r} is not configured")
        device = bucket.get(DATA_DEVICE)
        if device is None:
            raise ValueError(f"no cached device record for {eseeid!r}")

        def _blocking() -> dict:
            with PlaybackSession(
                eseeid=str(device.eseeid),
                serial_id=device.serial_id,
                device_password=device.device_password,
            ) as p:
                recs = p.list_recordings(
                    int(start_time), int(end_time), channel=channel,
                )
                return {
                    "count": len(recs),
                    "recordings": [
                        {
                            "start_time": r.start_time,
                            "end_time": r.end_time,
                            "duration": r.duration,
                            "type": r.record_type,
                            "start_iso": datetime.datetime.fromtimestamp(
                                r.start_time, datetime.timezone.utc,
                            ).isoformat(),
                        }
                        for r in recs
                    ],
                }

        return await hass.async_add_executor_job(_blocking)

    hass.services.async_register(
        DOMAIN, SERVICE_LIST_RECORDINGS, _handle_list_recordings,
        schema=_LIST_RECORDINGS_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )

    _LOGGER.debug("registered eseecloud services: ptz_move, download_clip, "
                   "list_recordings")


async def async_unregister_services(hass: HomeAssistant) -> None:
    for name in (SERVICE_PTZ, SERVICE_DOWNLOAD_CLIP, SERVICE_LIST_RECORDINGS):
        if hass.services.has_service(DOMAIN, name):
            hass.services.async_remove(DOMAIN, name)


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
