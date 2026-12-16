from dataclasses import dataclass, field
from typing import Any


@dataclass
class Device:
    eseeid: str
    tutkid: str = ""
    serial_id: str = ""
    name: str = ""
    device_user: str = "admin"
    device_password: str = ""
    verify: str = ""
    system: str = ""
    port: int | None = None
    ddns: str = ""
    channel_count: int = 1
    raw: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Device":
        eseeid = str(data.get("eseeid") or data.get("id") or "")
        port = data.get("port")
        try:
            port = int(port) if port not in (None, "") else None
        except (TypeError, ValueError):
            port = None
        return cls(
            eseeid=eseeid,
            tutkid=str(data.get("tutkid") or ""),
            serial_id=str(data.get("serial_id") or ""),
            name=str(
                data.get("name")
                or data.get("nickname")
                or data.get("device_nick")
                or eseeid
            ),
            device_user=str(data.get("device_user") or "admin"),
            device_password=str(data.get("device_password") or ""),
            verify=str(data.get("verify") or ""),
            system=str(data.get("system") or ""),
            port=port,
            ddns=str(data.get("ddns") or ""),
            channel_count=int(data.get("ch_count") or data.get("channel_count") or 1),
            raw=data,
        )

    @property
    def connect_key(self) -> str:
        return self.tutkid or self.eseeid

    @property
    def is_tutk(self) -> bool:
        return self.system.upper() == "TUTK"

    @property
    def is_ip_ddns(self) -> bool:
        return self.port is not None

    @property
    def host(self) -> str:
        return self.ddns or self.eseeid.split(":")[0]

    @property
    def connect_verify(self) -> str:
        return self.verify or f"{self.device_user}:{self.device_password}"


@dataclass
class VideoFrame:
    channel: int
    frame_type: int
    codec: str
    fps: int
    width: int
    height: int
    data: bytes

    @property
    def is_keyframe(self) -> bool:
        return self.frame_type == 1

    @property
    def is_audio(self) -> bool:
        return self.frame_type == 0


@dataclass
class AlarmEvent:
    """A single alarm message as returned by pm.dvr163.com."""

    eseeid: str = ""
    event_type: str = ""
    channel: int = 0
    time: int = 0
    dev_time: int = 0
    timezone: str = ""
    dst_offset: int = 0
    child_types: Any = ""
    title: str = ""
    message: str = ""
    message_id: str = ""
    # Base64-encoded absolute URL (as returned by the server). Rarely useful
    # directly because OSS objects are private and need signing.
    image_url: str = ""
    # OSS object coordinates for the thumbnail. Combine with the per-response
    # `readToken` (see EseeCloudClient.alert_history) to fetch bytes.
    bucket: str = ""
    endpoint: str = ""
    object_key: str = ""
    # Comma-separated list of base64-encoded additional OSS keys for events
    # where the device uploads multiple snapshots per alarm (populated only on
    # devices with active OSS cloud recording).
    attach_url: str = ""
    raw: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "AlarmEvent":
        return cls(
            eseeid=str(data.get("eseeid") or data.get("uid") or ""),
            event_type=str(
                data.get("warningType")
                or data.get("type")
                or data.get("event_type")
                or data.get("alert")
                or ""
            ),
            channel=int(data.get("channel") or 0),
            time=int(data.get("time") or 0),
            dev_time=int(data.get("devTime") or data.get("event_time") or 0),
            timezone=str(data.get("timeZone") or data.get("timezone") or ""),
            dst_offset=int(
                data.get("timeDstOffset") or data.get("DSTOffset") or 0
            ),
            child_types=data.get("childWarningTypes") or "",
            title=str(data.get("warningTitle") or data.get("alert") or ""),
            message=str(data.get("warningMsg") or data.get("msg") or ""),
            message_id=str(data.get("messageId") or ""),
            image_url=str(data.get("imgUrl") or data.get("img_url") or ""),
            bucket=str(data.get("bucket") or ""),
            endpoint=str(data.get("endpoint") or ""),
            object_key=str(
                data.get("project_name")
                or data.get("projectName")
                or ""
            ),
            attach_url=str(data.get("attachurl") or data.get("attachUrl") or ""),
            raw=data,
        )

    @classmethod
    def from_canonical(cls, value: str) -> "AlarmEvent | None":
        parts = value.split(":")
        if len(parts) < 7:
            return None
        return cls(
            eseeid=parts[0].strip(),
            event_type=parts[1].strip(),
            channel=int(parts[2].strip() or 0),
            time=int(parts[3].strip() or 0),
            dev_time=int(parts[4].strip() or 0),
            timezone=parts[5].strip(),
            dst_offset=int(parts[6].strip() or 0),
            child_types=":".join(parts[7:]),
        )

    @property
    def is_motion(self) -> bool:
        return self.event_type in {"md", "hd", "ir", "bi", "fd", "vm"}

    @property
    def has_cloud_snapshot(self) -> bool:
        return bool(self.bucket and self.endpoint and self.object_key)

    @property
    def unique_key(self) -> str:
        """Stable identifier for deduplication across polls."""
        return self.message_id or f"{self.eseeid}:{self.channel}:{self.dev_time}:{self.event_type}"
