import json
import time
from urllib.parse import urlparse
from typing import Any, Callable

import paho.mqtt.client as mqtt

from .crypto import encrypt_verify
from .models import AlarmEvent


class AlarmListener:
    def __init__(
        self,
        server: str,
        topic: str,
        username: str | None = None,
        password: str | None = None,
        on_alarm: Callable[[AlarmEvent], None] | None = None,
        client_id: str | None = None,
    ):
        self.server = server
        self.topic = topic
        self.username = username
        self.password = password
        self.on_alarm = on_alarm
        self.client = mqtt.Client(
            mqtt.CallbackAPIVersion.VERSION2,
            client_id=client_id or encrypt_verify(str(int(time.time() * 1000))),
        )
        self.client.on_connect = self._on_connect
        self.client.on_message = self._on_message
        if username:
            self.client.username_pw_set(username, password)

    def _on_connect(self, client: Any, userdata: Any, flags: Any, reason_code: Any, properties: Any = None) -> None:
        client.subscribe(self.topic)

    def _on_message(self, client: Any, userdata: Any, message: Any) -> None:
        payload = message.payload.decode("utf-8", errors="replace")
        event = self.parse(payload)
        if event and self.on_alarm:
            self.on_alarm(event)

    @staticmethod
    def parse(payload: str) -> AlarmEvent | None:
        try:
            data = json.loads(payload)
        except ValueError:
            return AlarmEvent.from_canonical(payload)
        if isinstance(data, str):
            return AlarmEvent.from_canonical(data)
        if not isinstance(data, dict):
            return None
        event = AlarmEvent.from_dict(data)
        if not event.event_type and data.get("msg"):
            canonical = AlarmEvent.from_canonical(str(data["msg"]))
            if canonical:
                canonical.image_url = event.image_url
                canonical.raw = data
                return canonical
        return event

    def start(self) -> None:
        parsed = urlparse(self.server)
        self.client.connect(parsed.hostname or self.server, parsed.port or 1883, 60)
        self.client.loop_start()

    def run_forever(self) -> None:
        parsed = urlparse(self.server)
        self.client.connect(parsed.hostname or self.server, parsed.port or 1883, 60)
        self.client.loop_forever()

    def stop(self) -> None:
        self.client.loop_stop()
        self.client.disconnect()
