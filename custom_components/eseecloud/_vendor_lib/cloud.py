import json
import time
from datetime import datetime, timedelta
from typing import Any, Callable

import requests

from .crypto import (
    APP_BUNDLE,
    REAL_APP_BUNDLE,
    encode_with_key,
    md5_hex,
    sign_params,
    verify_cloud,
    verify_password_login,
)
from .models import AlarmEvent, Device

HOST = "https://openapi.dvr163.com:443"
# Default alarm host used by the vendor app when a device has no per-device
# `pm_node`.  Reversed from `VRCamOpenApi.getAlarmHostName()`.
ALARM_HOST = "https://pm.dvr163.com"


class EseeCloudError(Exception):
    def __init__(self, code: int | str, description: str = ""):
        super().__init__(f"EseeCloud error {code}: {description}")
        self.code = code
        self.description = description


class EseeCloudClient:
    def __init__(
        self,
        username: str | None = None,
        password: str | None = None,
        token: str | None = None,
        host: str = HOST,
        phone_imei: str = "ha-eseecloud",
        phone_type: str = "HomeAssistant",
        timeout: float = 15.0,
        session: requests.Session | None = None,
    ):
        self.username = username
        self.password = password
        self.token = token
        self.host = host.rstrip("/")
        self.phone_imei = phone_imei
        self.phone_type = phone_type
        self.timeout = timeout
        self.session = session or requests.Session()
        self.session.headers.update({"Accept": "application/json"})

    def _request(
        self,
        method: str,
        path: str,
        *,
        base: str | None = None,
        params: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
        json_body: Any = None,
        headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        url = (base or self.host).rstrip("/") + path
        response = self.session.request(
            method,
            url,
            params=params,
            data=data,
            json=json_body,
            headers=headers,
            timeout=self.timeout,
        )
        response.raise_for_status()
        payload = response.json()
        if isinstance(payload, dict) and "error" in payload:
            raise EseeCloudError(payload["error"], payload.get("error_description", ""))
        return payload

    def _nonce(
        self, *, base: str | None = None, fixed: bool = False
    ) -> tuple[str, str]:
        path = "/nonce?method=get" if fixed else "/message/nonce?method=get"
        payload = self._request("GET", path, base=base)
        return payload["nonce"], payload["request_id"]

    def _with_nonce(
        self,
        params: dict[str, Any],
        data: dict[str, Any] | None,
        *,
        eseeid: str,
        base: str | None = None,
        key_index: int | None = None,
        cloud_key: bool = False,
    ) -> dict[str, Any]:
        nonce, request_id = self._nonce(base=base)
        if key_index is not None:
            # NonceInterceptor concatenates nonce+request_id into a single
            # part before calling encodeWithKey, so the server key is
            # appended at the very end: md5(nonce + request_id + KEY).
            verify = encode_with_key(
                key_index, nonce.upper() + request_id.upper()
            )
        elif cloud_key:
            verify = verify_cloud(nonce, request_id, eseeid)
        else:
            verify = verify_password_login(nonce, request_id, eseeid)
        params["request_id"] = request_id
        params["verify"] = verify
        if data is not None:
            data["request_id"] = request_id
            data["verify"] = verify
        return params

    def login(self, username: str | None = None, password: str | None = None) -> dict[str, Any]:
        username = username or self.username
        password = password or self.password
        if not username or not password:
            raise ValueError("username and password are required")
        form: dict[str, Any] = {
            "method": "login_v2",
            "user": username,
            "password": md5_hex(password),
            "real_bundle": REAL_APP_BUNDLE,
            "phone_imei": self.phone_imei,
            "phone_type": self.phone_type,
        }
        params = {"app_bundle": APP_BUNDLE}
        self._with_nonce(params, form, eseeid=username)
        result = self._request("POST", "/user/user", params=params, data=form)
        token = result.get("access_token")
        if token:
            self.token = token
            self.username = username
            self.password = password
        return result

    def refresh_token(self) -> dict[str, Any]:
        form = {
            "accessToken": self.token,
            "appBundle": APP_BUNDLE,
            "realBundle": REAL_APP_BUNDLE,
            "phoneImei": self.phone_imei,
            "phoneType": self.phone_type,
        }
        form["sign"] = sign_params(form, 3)
        result = self._request(
            "POST", "/NewAppApi/UserManagement/refreshLoginToken", data=form
        )
        token = result.get("accessToken") or result.get("access_token")
        if token:
            self.token = token
        return result

    def _require_token(self) -> str:
        if not self.token:
            raise ValueError("login required")
        return self.token

    def device_list(self, share: int = 0, version: int = 3) -> list[Device]:
        method = "list_v3" if version >= 3 else "list_v2"
        params = {
            "access_token": self._require_token(),
            "no_status": "",
            "method": method,
            "share": share,
            "app_bundle": REAL_APP_BUNDLE,
        }
        result = self._request("GET", "/device/device", params=params)
        records = result.get("list") or result.get("device") or []
        return [Device.from_dict(item) for item in records if isinstance(item, dict)]

    def device_info(self, eseeid: str) -> dict[str, Any]:
        params = {"method": "info", "eseeid": eseeid, "app_bundle": APP_BUNDLE}
        self._with_nonce(params, None, eseeid=eseeid)
        return self._request("GET", "/device/device", params=params)

    def pm_node(self, eseeid: str) -> str | None:
        params = {"method": "pmnode", "eseeid": eseeid, "app_bundle": APP_BUNDLE}
        self._with_nonce(params, None, eseeid=eseeid)
        result = self._request("GET", "/device/device", params=params)
        records = result.get("list") or []
        if records:
            return records[0].get("pmnode")
        return None

    def device_state(self, eseeids: list[str]) -> dict[str, Any]:
        form: dict[str, Any] = {
            "accessToken": self._require_token(),
            "appBundle": APP_BUNDLE,
            "eseeids": json.dumps(eseeids),
        }
        form["sign"] = sign_params(form, 3)
        return self._request("POST", "/NewAppApi/DeviceApi/getDeviceState", data=form)

    def cloud_sts_token(self, eseeid: str, channel: int = 0) -> dict[str, Any]:
        params = {
            "eseeid": eseeid,
            "channel": channel,
            "accessToken": self._require_token(),
            "app_bundle": APP_BUNDLE,
        }
        return self._request("GET", "/cloud/tmptoken", params=params)

    def bind_push(self) -> dict[str, Any]:
        token = self._require_token()
        form = {
            "accessToken": token,
            "code": md5_hex(token),
            "type": 8,
            "appBundle": REAL_APP_BUNDLE,
            "language": "en",
        }
        return self._request("POST", "/NewAppApi/ThirdChannelApi/bindThirdChannel", data=form)

    def mqtt_config(self) -> dict[str, Any]:
        form = {"accessToken": self._require_token(), "type": 8}
        result = self._request(
            "POST", "/NewAppApi/ThirdChannelApi/isBindThirdChannel", data=form
        )
        third = result.get("thirdParams") or result.get("third_params") or {}
        return {
            "status": result.get("status"),
            "server": f"ws://{third['ip']}:{third['wsPort']}{third['wsPath']}"
            if third.get("ip")
            else None,
            "username": third.get("username"),
            "password": third.get("password"),
        }

    def _pm_nonce(self, base: str) -> tuple[str, str, str]:
        nonce, request_id = self._nonce(base=base)
        # The NonceInterceptor concatenates nonce + request_id into a single
        # part before calling encodeWithKey, so the server key (index 4 =
        # "Japass^2>.j") is appended at the very end:
        #   md5(UPPER(nonce) + UPPER(request_id) + KEY)
        verify = encode_with_key(4, nonce.upper() + request_id.upper())
        return nonce, request_id, verify

    def _alarm_host(self, eseeid: str) -> str:
        """Return the base URL to use for /WarningAppApi/getMessageList.

        The vendor's `getPMNode` endpoint is per-device and returns ``None``
        on cheap/cloud-only devices; in that case the app falls back to the
        shared ``pm.dvr163.com`` host.  We do the same, so callers never need
        to care about pm_node provisioning.
        """
        try:
            node = self.pm_node(eseeid)
        except Exception:
            node = None
        if node:
            return f"https://{node}"
        return ALARM_HOST

    def alert_history(
        self,
        eseeid: str,
        days: int = 7,
        page_size: int = 20,
        *,
        start: datetime | None = None,
        end: datetime | None = None,
        delay: float = 0.0,
        on_page: Callable[[list[AlarmEvent]], None] | None = None,
        host: str | None = None,
    ) -> list[AlarmEvent]:
        """List alarm/motion events for a device.

        Returns newest-first.  Per-event OSS snapshot coordinates live on
        each :class:`AlarmEvent`; use :meth:`event_snapshot` or
        :meth:`alert_page` (if you also need the shared ``readToken``) to
        actually fetch bytes.
        """
        events, _ = self._alert_history(
            eseeid,
            days=days,
            page_size=page_size,
            start=start,
            end=end,
            delay=delay,
            on_page=on_page,
            host=host,
        )
        return events

    def alert_page(
        self,
        eseeid: str,
        days: int = 7,
        page_size: int = 20,
        *,
        host: str | None = None,
    ) -> tuple[list[AlarmEvent], dict[str, Any]]:
        """Lightweight single-page variant that also returns the readToken.

        The ``readToken`` is OSS STS credentials (AccessKeyId / secret /
        SecurityToken) and is valid for ~1 hour.  Pass it to
        :meth:`event_snapshot` to download any object in the response.
        """
        base = host or self._alarm_host(eseeid)
        now = datetime.now()
        start = now - timedelta(days=days)
        _, request_id, verify = self._pm_nonce(base)
        form = {
            "eseeid": json.dumps([eseeid]),
            "type": "",
            "start_time": int(start.timestamp()),
            "end_time": int(now.timestamp()),
            "page_time": int(now.timestamp()),
            "page_size": min(page_size, 20),
            "request_id": request_id,
            "verify": verify,
        }
        result = self._request(
            "POST", "/WarningAppApi/getMessageList", base=base, data=form
        )
        if str(result.get("ack")) != "200":
            raise EseeCloudError(
                result.get("ack") or -1,
                result.get("msg") or "alert fetch failed",
            )
        data = result.get("data") or {}
        events = [AlarmEvent.from_dict(item) for item in data.get("list") or []]
        read_token = data.get("readToken") or {}
        return events, read_token

    def _alert_history(
        self,
        eseeid: str,
        days: int,
        page_size: int,
        *,
        start: datetime | None,
        end: datetime | None,
        delay: float,
        on_page: Callable[[list[AlarmEvent]], None] | None,
        host: str | None,
    ) -> tuple[list[AlarmEvent], dict[str, Any]]:
        base = host or self._alarm_host(eseeid)
        overall_end = end or datetime.now()
        overall_start = start or (overall_end - timedelta(days=days))
        chunk_end = overall_end
        seen: set[str] = set()
        events: list[AlarmEvent] = []
        last_read_token: dict[str, Any] = {}
        floor: int | None = None
        for _ in range(50):
            if chunk_end <= overall_start:
                break
            chunk_start = max(chunk_end - timedelta(days=7), overall_start)
            _, request_id, verify = self._pm_nonce(base)
            form = {
                "eseeid": json.dumps([eseeid]),
                "type": "",
                "start_time": int(chunk_start.timestamp()),
                "end_time": int(chunk_end.timestamp()),
                "page_time": int(chunk_end.timestamp()),
                "page_size": min(page_size, 20),
                "request_id": request_id,
                "verify": verify,
            }
            result = self._request(
                "POST", "/WarningAppApi/getMessageList", base=base, data=form
            )
            if str(result.get("ack")) != "200":
                break
            data = result.get("data") or {}
            page = data.get("list") or []
            rt = data.get("readToken") or {}
            if rt:
                last_read_token = rt
            new = [item for item in page if item.get("messageId") not in seen]
            if not new:
                break
            seen.update(item.get("messageId") for item in page)
            parsed = [AlarmEvent.from_dict(item) for item in new]
            events.extend(parsed)
            if on_page:
                on_page(parsed)
            oldest = min(
                item.get("devTime") or int(chunk_start.timestamp()) for item in new
            )
            floor = oldest if floor is None else min(floor, oldest)
            next_end = datetime.fromtimestamp(floor) - timedelta(seconds=1)
            if next_end >= chunk_end:
                break
            chunk_end = next_end
            if delay:
                time.sleep(delay)
        return events, last_read_token

    # ------------------------------------------------------------------ #
    # OSS snapshot helpers                                                #
    # ------------------------------------------------------------------ #

    def event_snapshot(
        self,
        event: AlarmEvent,
        read_token: dict[str, Any],
        *,
        expires: int = 60,
    ) -> bytes:
        """Download the cloud snapshot JPEG for a given alarm event.

        Requires the ``readToken`` block returned alongside the events by
        :meth:`alert_page` (valid for roughly one hour).  Lazy-imports the
        optional ``oss2`` dependency so the library stays usable without it
        if you don't need cloud snapshots.
        """
        if not event.has_cloud_snapshot:
            raise EseeCloudError(-1, "event has no cloud snapshot")
        if not read_token:
            raise EseeCloudError(-1, "readToken required to presign OSS URL")
        import oss2  # noqa: PLC0415  (optional dependency)

        auth = oss2.StsAuth(
            read_token["appReadId"],
            read_token["appReadSecret"],
            read_token["appReadToken"],
        )
        bucket = oss2.Bucket(auth, f"https://{event.endpoint}", event.bucket)
        signed_url = bucket.sign_url("GET", event.object_key, expires)
        response = self.session.get(signed_url, timeout=self.timeout)
        response.raise_for_status()
        return response.content

    def event_snapshot_url(
        self,
        event: AlarmEvent,
        read_token: dict[str, Any],
        *,
        expires: int = 300,
    ) -> str:
        """Return a presigned OSS URL for the snapshot (no download)."""
        if not event.has_cloud_snapshot:
            raise EseeCloudError(-1, "event has no cloud snapshot")
        if not read_token:
            raise EseeCloudError(-1, "readToken required to presign OSS URL")
        import oss2  # noqa: PLC0415

        auth = oss2.StsAuth(
            read_token["appReadId"],
            read_token["appReadSecret"],
            read_token["appReadToken"],
        )
        bucket = oss2.Bucket(auth, f"https://{event.endpoint}", event.bucket)
        return bucket.sign_url("GET", event.object_key, expires)
