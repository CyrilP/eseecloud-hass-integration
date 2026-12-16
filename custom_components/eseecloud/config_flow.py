"""Config flow for EseeCloud (cloud-only)."""
from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry, ConfigFlow, OptionsFlow
from homeassistant.core import callback
from homeassistant.data_entry_flow import FlowResult

from .const import (
    CONF_DEVICE_NAME,
    CONF_ESEEID,
    CONF_HISTORY_DAYS,
    CONF_PASSWORD,
    CONF_SCAN_INTERVAL,
    CONF_USERNAME,
    DEFAULT_HISTORY_DAYS,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
)

_LOGGER = logging.getLogger(__name__)


class EseeCloudConfigFlow(ConfigFlow, domain=DOMAIN):
    """Login + device picker."""

    VERSION = 1

    def __init__(self) -> None:
        self._username: str | None = None
        self._password: str | None = None
        self._devices: list[Any] = []

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                from ._vendor_lib.cloud import EseeCloudClient

                def _login_and_list() -> list:
                    client = EseeCloudClient(
                        username=user_input[CONF_USERNAME],
                        password=user_input[CONF_PASSWORD],
                    )
                    client.login()
                    return client.device_list()

                devices = await self.hass.async_add_executor_job(_login_and_list)
                if not devices:
                    errors["base"] = "no_devices"
                else:
                    self._username = user_input[CONF_USERNAME]
                    self._password = user_input[CONF_PASSWORD]
                    self._devices = devices
                    if len(devices) == 1:
                        return await self._create_for_device(devices[0])
                    return await self.async_step_pick_device()
            except Exception as err:  # noqa: BLE001
                _LOGGER.exception("EseeCloud login failed: %s", err)
                errors["base"] = "cannot_connect"

        schema = vol.Schema(
            {
                vol.Required(CONF_USERNAME): str,
                vol.Required(CONF_PASSWORD): str,
            }
        )
        return self.async_show_form(
            step_id="user", data_schema=schema, errors=errors
        )

    async def async_step_pick_device(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        if user_input is not None:
            device = next(
                d for d in self._devices if str(d.eseeid) == user_input[CONF_ESEEID]
            )
            return await self._create_for_device(device)

        options = {str(d.eseeid): f"{d.name} ({d.eseeid})" for d in self._devices}
        schema = vol.Schema({vol.Required(CONF_ESEEID): vol.In(options)})
        return self.async_show_form(step_id="pick_device", data_schema=schema)

    async def _create_for_device(self, device) -> FlowResult:
        await self.async_set_unique_id(str(device.eseeid))
        self._abort_if_unique_id_configured()
        return self.async_create_entry(
            title=device.name or str(device.eseeid),
            data={
                CONF_USERNAME: self._username,
                CONF_PASSWORD: self._password,
                CONF_ESEEID: str(device.eseeid),
                CONF_DEVICE_NAME: device.name or str(device.eseeid),
            },
        )

    @staticmethod
    @callback
    def async_get_options_flow(entry: ConfigEntry) -> OptionsFlow:
        return EseeCloudOptionsFlow(entry)


class EseeCloudOptionsFlow(OptionsFlow):
    """Let the user tweak poll interval / history window at runtime."""

    def __init__(self, entry: ConfigEntry) -> None:
        self.entry = entry

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        if user_input is not None:
            return self.async_create_entry(title="", data=user_input)

        current_scan = self.entry.options.get(
            CONF_SCAN_INTERVAL,
            self.entry.data.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL),
        )
        current_days = self.entry.options.get(
            CONF_HISTORY_DAYS,
            self.entry.data.get(CONF_HISTORY_DAYS, DEFAULT_HISTORY_DAYS),
        )
        schema = vol.Schema(
            {
                vol.Required(CONF_SCAN_INTERVAL, default=current_scan): vol.All(
                    int, vol.Range(min=15, max=3600)
                ),
                vol.Required(CONF_HISTORY_DAYS, default=current_days): vol.All(
                    int, vol.Range(min=1, max=30)
                ),
            }
        )
        return self.async_show_form(step_id="init", data_schema=schema)
