"""Home Assistant integration for EseeCloud."""
from __future__ import annotations

import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .const import (
    CONF_ESEEID,
    CONF_HISTORY_DAYS,
    CONF_PASSWORD,
    CONF_SCAN_INTERVAL,
    CONF_USERNAME,
    DATA_CAPABILITIES,
    DATA_CLIENT,
    DATA_COORDINATOR,
    DATA_DEVICE,
    DEFAULT_HISTORY_DAYS,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
)
from .coordinator import EseeAlarmCoordinator
from .services import async_register_services, async_unregister_services

_LOGGER = logging.getLogger(__name__)

PLATFORMS = ["camera", "event", "binary_sensor", "sensor", "button"]


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up EseeCloud from a config entry."""
    from ._vendor_lib.cloud import EseeCloudClient

    username = entry.data[CONF_USERNAME]
    password = entry.data[CONF_PASSWORD]
    eseeid = entry.data[CONF_ESEEID]

    scan_interval = entry.options.get(
        CONF_SCAN_INTERVAL, entry.data.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
    )
    history_days = entry.options.get(
        CONF_HISTORY_DAYS, entry.data.get(CONF_HISTORY_DAYS, DEFAULT_HISTORY_DAYS)
    )

    client = EseeCloudClient(username=username, password=password)
    # Login runs blocking HTTP, so punt to the executor.
    await hass.async_add_executor_job(client.login)

    # Fetch the full device record so downstream platforms (especially the
    # live-stream camera) have access to serial_id / device_password without
    # having to call the API themselves.
    devices = await hass.async_add_executor_job(client.device_list)
    device = next((d for d in devices if str(d.eseeid) == str(eseeid)), None)
    if device is None:
        _LOGGER.warning("eseeid %s not found in cloud account", eseeid)

    # Probe device capabilities (PTZ etc.) so we only create entities the
    # hardware actually supports.  Best-effort: if the probe fails the
    # integration still loads with PTZ disabled.
    capabilities: dict = {"ptz": False}
    if device is not None:
        try:
            capabilities = await hass.async_add_executor_job(
                _probe_capabilities, device,
            )
            _LOGGER.info(
                "eseecloud %s capabilities: ptz=%s model=%s",
                eseeid, capabilities.get("ptz"), capabilities.get("model"),
            )
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("capability probe failed: %s", err)

    coordinator = EseeAlarmCoordinator(
        hass,
        client,
        eseeid,
        scan_interval=scan_interval,
        history_days=history_days,
        entry_id=entry.entry_id,
    )
    # Fetch once synchronously so entities have initial data; bootstrap
    # inside the coordinator suppresses alarm-event broadcast on first run.
    await coordinator.async_config_entry_first_refresh()

    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN][entry.entry_id] = {
        DATA_CLIENT: client,
        DATA_COORDINATOR: coordinator,
        DATA_DEVICE: device,
        DATA_CAPABILITIES: capabilities,
    }

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    await async_register_services(hass)
    entry.async_on_unload(entry.add_update_listener(async_reload_entry))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        hass.data.get(DOMAIN, {}).pop(entry.entry_id, None)
        # If this was the last entry, drop services too.
        if not hass.data.get(DOMAIN):
            await async_unregister_services(hass)
    return unloaded


def _probe_capabilities(device) -> dict:
    """Blocking: open a short P2P session and ask the device for its
    capabilities.  Runs in the executor; never raises."""
    from ._vendor_lib.cloud_p2p import CloudP2PControl
    try:
        with CloudP2PControl(
            eseeid=str(device.eseeid),
            serial_id=device.serial_id,
            device_password=device.device_password,
        ) as c:
            caps = c.probe_capabilities(timeout=6.0)
            # Trim the raw SOUP blob — too noisy for hass.data
            caps.pop("raw", None)
            return caps
    except Exception as err:  # noqa: BLE001
        _LOGGER.debug("capability probe raised: %s", err)
        return {"ptz": False}


async def async_reload_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload config entry."""
    await async_unload_entry(hass, entry)
    await async_setup_entry(hass, entry)


async def async_setup(hass: HomeAssistant, config) -> bool:
    """Set up the EseeCloud integration (YAML not supported)."""
    hass.data.setdefault(DOMAIN, {})
    return True
