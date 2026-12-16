"""DataUpdateCoordinator for the EseeCloud cloud alarm feed."""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from ._vendor_lib.cloud import EseeCloudClient
from ._vendor_lib.models import AlarmEvent

from .const import BUS_EVENT, DEFAULT_HISTORY_DAYS, DOMAIN

_LOGGER = logging.getLogger(__name__)


@dataclass
class CoordinatorData:
    """Snapshot of what the coordinator currently holds.

    * ``events``      - the last page returned by the API, newest first.
    * ``read_token``  - OSS STS creds valid for roughly one hour.  Shared
                        across all events in the page.
    * ``latest``      - convenience pointer to events[0] (or None).
    * ``new_keys``    - unique keys of events that were not present in the
                        previous refresh.  Used by entities to decide whether
                        to fire a push event.
    """

    events: list[AlarmEvent] = field(default_factory=list)
    read_token: dict[str, Any] = field(default_factory=dict)
    latest: AlarmEvent | None = None
    new_keys: set[str] = field(default_factory=set)


class EseeAlarmCoordinator(DataUpdateCoordinator[CoordinatorData]):
    """Polls /WarningAppApi/getMessageList and broadcasts new alarms."""

    def __init__(
        self,
        hass: HomeAssistant,
        client: EseeCloudClient,
        eseeid: str,
        *,
        scan_interval: int,
        history_days: int = DEFAULT_HISTORY_DAYS,
        entry_id: str,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_alarms_{eseeid}",
            update_interval=timedelta(seconds=scan_interval),
        )
        self.client = client
        self.eseeid = eseeid
        self.entry_id = entry_id
        self._history_days = history_days
        # Seen set bootstrapped on first refresh so we don't flood the bus
        # with old events.
        self._seen: set[str] = set()
        self._bootstrap_done = False

    async def _async_update_data(self) -> CoordinatorData:
        try:
            events, read_token = await self.hass.async_add_executor_job(
                self._fetch_blocking
            )
        except Exception as err:  # noqa: BLE001
            raise UpdateFailed(f"EseeCloud alarm fetch failed: {err}") from err

        new_keys: set[str] = set()
        for ev in events:
            key = ev.unique_key
            if key in self._seen:
                continue
            new_keys.add(key)

        if not self._bootstrap_done:
            # First refresh: do NOT broadcast — just remember what exists so
            # a restart doesn't replay historical events.
            self._seen.update(ev.unique_key for ev in events)
            self._bootstrap_done = True
            new_keys = set()
        else:
            # Broadcast new ones to the bus for user automations.
            for ev in events:
                if ev.unique_key in new_keys:
                    self._fire_bus(ev)
                    self._seen.add(ev.unique_key)

        return CoordinatorData(
            events=events,
            read_token=read_token,
            latest=events[0] if events else None,
            new_keys=new_keys,
        )

    def _fetch_blocking(
        self,
    ) -> tuple[list[AlarmEvent], dict[str, Any]]:
        # Single-page fetch is enough for polling: we only care about the
        # most recent ~20 events.  History_days keeps the time window small.
        return self.client.alert_page(
            self.eseeid, days=self._history_days, page_size=20
        )

    @callback
    def _fire_bus(self, event: AlarmEvent) -> None:
        self.hass.bus.async_fire(
            BUS_EVENT,
            {
                "entry_id": self.entry_id,
                "eseeid": event.eseeid,
                "channel": event.channel,
                "event_type": event.event_type,
                "is_motion": event.is_motion,
                "dev_time": event.dev_time,
                "message_id": event.message_id,
                "bucket": event.bucket,
                "endpoint": event.endpoint,
                "object_key": event.object_key,
            },
        )
