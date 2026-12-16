"""Cloud P2P live-stream client for EseeCloud / Juan Vision cameras.

Pure-Python reimplementation of the vendor Android app's live-view path::

    cloud lookup → regional NGW discovery → signaling WebSocket (key=apconv)
       → media WebSocket (key=amconv)
       → P2PK LOGIN   cmd=140 with calc_device_password(eseeid, pwd)
       → P2PK OPEN    cmd=30  body(12) = (channel, stream, action=2)
       → MARF video + audio frames arrive on IoT cmd=0x13
       → P2PK CLOSE   cmd=30  body(12) = (channel, stream, action=1)

Fully self-contained; no dependency on anything in ``experimental/``.
See ``PROTOCOL.md`` §4, §11, §12 for the wire format details.
"""
from __future__ import annotations

import logging
import os
import random
import socket
import struct
import time
from dataclasses import dataclass, field
from typing import Iterator, Optional

import requests
import websocket

from .crypto import calc_device_password, ngw_sign4app

_LOG = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Signaling / NGW discovery
# ---------------------------------------------------------------------------

_REGION_HOST = "47.74.237.147"
_REGION_PATH = "/returnRegion.php"
_NGW_HOST_DEFAULT = "ngw-cli-4.dvr163.com"
_VENDOR_WS_KEY = "puVOuWb7rel6z2AVZBKnfw=="


def _resolve_region(serial_id: str, *, timeout: float = 20.0) -> Optional[str]:
    """Return the regional NGW IP for a device serial or None if unavailable."""
    try:
        r = requests.get(
            f"http://{_REGION_HOST}{_REGION_PATH}",
            params={"sn": serial_id},
            headers={"User-Agent": "KP2P"},
            timeout=timeout,
        )
        if r.status_code == 200:
            return r.json().get("ip")
    except Exception as exc:  # noqa: BLE001
        _LOG.debug("region lookup failed: %s", exc)
    return None


def _resolve_signaling(
    eseeid: str, *, serial_id: Optional[str] = None,
    ch_count: int = 4, timeout: float = 20.0,
) -> dict:
    """GET /address/clientV2 → signaling endpoint details.

    Returns the full JSON dict with keys like ipv4/tcpport/sid/apconv/amconv/random.
    """
    ngw_ip = None
    if serial_id:
        ngw_ip = _resolve_region(serial_id, timeout=timeout)
    target = ngw_ip or _NGW_HOST_DEFAULT
    ts = int(time.time())
    r = random.randint(1, 1_000_000)
    sign = ngw_sign4app(
        ch_count=ch_count, extconv=3, id_str=eseeid, r=r, timestamp=ts,
    )
    resp = requests.get(
        f"http://{target}/address/clientV2",
        params={
            "id": eseeid, "ch_count": ch_count, "extconv": 3,
            "timestamp": ts, "sign": sign, "r": r,
        },
        headers={
            "User-Agent": "KP2P", "Host": _NGW_HOST_DEFAULT,
            "Connection": "close", "Accept": "*/*",
        },
        timeout=timeout,
    )
    resp.raise_for_status()
    return resp.json()


# ---------------------------------------------------------------------------
# WebSocket (replicating the vendor's exact handshake)
# ---------------------------------------------------------------------------

def _open_kp2p_ws(ip: str, port: int, *, key: int, timeout: float = 20.0) -> websocket.WebSocket:
    """Open the kp2p WebSocket with the vendor's byte-for-byte handshake."""
    host = f"{ip.replace('.', '-')}.kp2p.dvr163.com"
    path = f"/index.html?key={key}&version=2&timeout=60&TEST=true"
    req = (
        f"GET {path} HTTP/1.1\r\n"
        f"Connection: Upgrade\r\n"
        f"Host: {host}\r\n"
        f"Origin: http://{ip}\r\n"
        f"Sec-WebSocket-Extensions: x-webkit-deflate-frame\r\n"
        f"Sec-WebSocket-Key: {_VENDOR_WS_KEY}\r\n"
        f"Sec-WebSocket-Version: 13\r\n"
        f"Upgrade: websocket\r\n"
        f"clientid: {key}\r\n"
        f"\r\n"
    ).encode()

    sock = socket.create_connection((ip, port), timeout=timeout)
    sock.sendall(req)
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = sock.recv(4096)
        if not chunk:
            raise RuntimeError("socket closed during ws handshake")
        buf += chunk
        if len(buf) > 8192:
            raise RuntimeError(f"ws header too long: {buf[:200]!r}")
    headers, rest = buf.split(b"\r\n\r\n", 1)
    if b"101" not in headers.split(b"\r\n", 1)[0]:
        raise RuntimeError(f"ws handshake failed: {headers[:300]!r}")

    ws = websocket.WebSocket()
    ws.sock = sock
    ws.connected = True
    ws.handshake_response = None
    if rest:
        _orig_recv = sock.recv
        _leftover = [rest]
        def _recv(n, *a, **k):  # noqa: E306
            if _leftover and _leftover[0]:
                out = _leftover[0][:n]
                _leftover[0] = _leftover[0][n:]
                return out
            return _orig_recv(n, *a, **k)
        sock.recv = _recv  # type: ignore[assignment]
    sock.settimeout(timeout)
    return ws


# ---------------------------------------------------------------------------
# IoT framing (over the WebSocket)
# ---------------------------------------------------------------------------

_IOT_MAGIC = b"\xab\xbc\xcd\xde"

IOT_PING = 0x11
IOT_PONG = 0x12
IOT_DATA_PRIOR = 0x2B


def _build_iot(cmd: int, sid: int, payload: bytes, *, errcode: int = 0,
               flag: int = 1, extra: bytes = b"", tick: int = 0) -> bytes:
    hdr = bytearray(32)
    hdr[0:4] = _IOT_MAGIC
    hdr[4] = cmd
    hdr[11] = flag
    hdr[12:16] = struct.pack("<I", tick & 0xFFFFFFFF)
    hdr[16:20] = struct.pack("<I", sid)
    hdr[24:28] = struct.pack("<i", errcode)
    hdr[28:32] = struct.pack("<I", len(payload))
    return bytes(hdr) + payload + extra


def _parse_iot(data: bytes):
    if len(data) < 32 or data[0:4] != _IOT_MAGIC:
        return None
    cmd = data[4]
    flag = data[11]
    sid = struct.unpack("<I", data[16:20])[0]
    errcode = struct.unpack("<i", data[24:28])[0]
    plen = struct.unpack("<I", data[28:32])[0]
    payload = data[32:32 + plen]
    trailer = data[32 + plen:]
    return cmd, flag, sid, errcode, payload, trailer


def _recv(ws: websocket.WebSocket, *, timeout: float = 5.0) -> Optional[bytes]:
    ws.settimeout(timeout)
    try:
        data = ws.recv()
    except websocket.WebSocketTimeoutException:
        return None
    if isinstance(data, str):
        data = data.encode()
    return data


# ---------------------------------------------------------------------------
# P2PK layer
# ---------------------------------------------------------------------------

_P2PK_MAGIC = b"P2PK"
_P2PK_REQ_CTR_LOGIN = 0x1B4830B4
P2PK_CMD_LOGIN = 140
P2PK_CMD_LIVE = 30
P2PK_CMD_PTZ = 20
P2PK_CMD_SETTINGS = 80

# PTZ action codes (from PROTOCOL.md §4.3 and the vendor smali
# `Parameter.PtzOrder` mapping).  Send `stop` to end a continuous move.
PTZ_ACTIONS: dict[str, int] = {
    "stop": 0,
    "auto": 1,
    "up": 2,
    "down": 3,
    "left": 4,
    "right": 5,
    "iris_open": 6,
    "iris_close": 7,
    "zoom_in": 8,
    "zoom_out": 9,
    "focus_far": 10,
    "focus_near": 11,
    "aux": 12,
    "preset_set": 13,
    "preset_go": 14,
    "preset_clear": 15,
}

# ---------------------------------------------------------------------------
# Playback (SD-card recording replay) commands
# ---------------------------------------------------------------------------
P2PK_CMD_PLAYBACK = 40      # client → server: all playback control (sub 1..5)
P2PK_CMD_PLAYBACK_ACK = 41  # server → client: playback responses

# cmd=40 subcommands (first u32 of body)
PLAYBACK_SUB_SEARCH = 1   # list records in a (UTC) day window → response has
                          # 52-B body + N × 20-B record trailer
PLAYBACK_SUB_STOP = 2     # stop current playback
PLAYBACK_SUB_REFINE = 3   # refine to an 8-hour window → starts streaming
                          # the first matching clip in that window
PLAYBACK_SUB_START = 4    # (optional) explicit start; vendor also sends this
                          # but refine alone is sufficient
PLAYBACK_SUB_SEEK = 5     # seek within the current playback


def _build_p2pk(api_cmd: int, req_ctr: int, body: bytes,
                 api_result: int = 0) -> bytes:
    hdr = struct.pack("<4sIIIiI", _P2PK_MAGIC, 1, req_ctr, api_cmd,
                       api_result, len(body))
    return hdr + body


# ---------------------------------------------------------------------------
# Session state
# ---------------------------------------------------------------------------

class _Session:
    def __init__(self) -> None:
        self.sid = random.randint(1, 2**31 - 1)
        self.tick = random.randint(0x1B0000, 0x1C0000)

    def bump(self) -> int:
        self.tick = (self.tick + 1) & 0xFFFFFFFF
        return self.tick


# ---------------------------------------------------------------------------
# Signaling → media WebSocket handoff
# ---------------------------------------------------------------------------

def _resolve_media_address(sig_ip: str, sig_port: int, eseeid: str,
                            sess: _Session, *, apconv: int
                            ) -> tuple[str, int, websocket.WebSocket]:
    """Open signaling WS, cmd=0x2d → cmd=0x10, return (media_ip, media_port, sig_ws)."""
    ws = _open_kp2p_ws(sig_ip, sig_port, key=apconv)
    cookie = os.urandom(4)
    uid = eseeid.encode()
    payload = b"\x00" * 4 + cookie + uid.ljust(14, b"\x00") + b"\x00" * 18
    assert len(payload) == 40
    trailer = b"\x01\x00\x00\x00\x01\x00\x00\x00"
    ws.send_binary(_build_iot(
        0x2D, sess.sid, payload, errcode=-1, extra=trailer, tick=sess.tick,
    ))
    reply = ws.recv()
    if isinstance(reply, str):
        reply = reply.encode()
    r = _parse_iot(reply)
    if not r:
        ws.close()
        raise RuntimeError(f"invalid signaling reply {reply[:48].hex()}")
    cmd, flag, rsid, err, p, _ = r
    if cmd != 0x10 or err != 0 or len(p) < 62:
        ws.close()
        raise RuntimeError(f"bad signaling reply cmd=0x{cmd:02x} err={err} len={len(p)}")
    media_ip = socket.inet_ntoa(p[40:44][::-1])
    media_port = struct.unpack("<H", p[60:62])[0]
    return media_ip, media_port, ws


def _open_media_session(media_ip: str, media_port: int, sess: _Session,
                         *, amconv: int) -> websocket.WebSocket:
    """Open the media WS and do the cmd 0x24/0x25 then 0x14/0x15 dance."""
    ws = _open_kp2p_ws(media_ip, media_port, key=amconv)
    # OPEN
    ws.send_binary(_build_iot(0x24, sess.sid, b"", errcode=-1, tick=sess.tick))
    reply = ws.recv()
    if isinstance(reply, str):
        reply = reply.encode()
    _parse_iot(reply)
    # ANSWER
    ans = struct.pack("<I", sess.sid) + b"\x10\x00\x00\x00"
    ws.send_binary(_build_iot(0x14, sess.sid, ans, tick=0))
    reply = ws.recv()
    if isinstance(reply, str):
        reply = reply.encode()
    _parse_iot(reply)
    return ws


# ---------------------------------------------------------------------------
# P2PK LOGIN (auth3_req_t: user @0, hash @1024, total 2048 bytes)
# ---------------------------------------------------------------------------

def _send_p2pk_login(ws: websocket.WebSocket, sess: _Session, *,
                     user: str, password_hash: str) -> None:
    user_slot = (user.encode() + b"\x00").ljust(1024, b"\x00")
    pass_slot = (password_hash.encode() + b"\x00").ljust(1024, b"\x00")
    body = user_slot + pass_slot
    api_pkt = _build_p2pk(P2PK_CMD_LOGIN, _P2PK_REQ_CTR_LOGIN, body)
    ws.send_binary(_build_iot(IOT_DATA_PRIOR, sess.sid, api_pkt, tick=sess.tick))


# ---------------------------------------------------------------------------
# MARF / NARF media frame
# ---------------------------------------------------------------------------

MARF_MAGIC = b"MARF"
NARF_MAGIC = b"NARF"


@dataclass
class MediaFrame:
    codec: str          # "H264" / "H265" / "AAC1" / ...
    frame_type: int     # 0 audio, 1 key (I), 2 inter (P/B)
    channel: int
    width: int
    height: int
    fps: int
    data: bytes = field(repr=False)


_NUMERIC_CODEC_MAP = {
    # Vendor MARF codec IDs observed during playback streams (SD-card replay).
    # Live streams use ASCII "H264"/"H265"/"AAC1" in the codec field, but
    # playback uses single-byte numeric IDs with the rest of the field zero.
    0x0F: "H265",   # playback HEVC video
    0x0E: "H264",   # playback H.264 video (not confirmed but by analogy)
    0x08: "AAC1",   # playback AAC audio (not confirmed)
    0x05: "G711A",  # playback G.711 a-law (not confirmed)
    0x06: "G711U",  # playback G.711 u-law (not confirmed)
}


def _parse_marf(buf: bytes, offset: int) -> tuple[MediaFrame, int]:
    hdr = buf[offset:offset + 64]
    frame_size = struct.unpack("<I", hdr[12:16])[0]
    frame_type = struct.unpack("<I", hdr[24:28])[0]
    channel = struct.unpack("<I", hdr[28:32])[0]
    codec_raw = hdr[32:40]
    # Live streams: ASCII tag like "H264".  Playback streams: single byte at
    # offset 32 with numeric codec ID (0x0f = H.265, 0x0e = H.264, …).
    codec_ascii = codec_raw.rstrip(b"\x00").decode("ascii", errors="replace")
    if len(codec_ascii) == 1 and ord(codec_ascii) in _NUMERIC_CODEC_MAP:
        codec = _NUMERIC_CODEC_MAP[ord(codec_ascii)]
    elif codec_ascii and codec_ascii.isprintable():
        codec = codec_ascii
    else:
        # Fallback: look at first byte as numeric ID
        codec = _NUMERIC_CODEC_MAP.get(codec_raw[0], codec_ascii)
    fps = struct.unpack("<I", hdr[40:44])[0]
    width = struct.unpack("<I", hdr[44:48])[0]
    height = struct.unpack("<I", hdr[48:52])[0]
    body = buf[offset + 64:offset + 64 + frame_size]
    frame = MediaFrame(codec=codec, frame_type=frame_type, channel=channel,
                        width=width, height=height, fps=fps, data=body)
    return frame, frame_size


# ---------------------------------------------------------------------------
# Public client
# ---------------------------------------------------------------------------

class CloudLiveStream:
    """Opens a cloud P2P live stream to one EseeCloud camera.

    Not thread-safe.  Open on a worker, iterate ``frames()`` to pump video,
    then ``close()``.  Can be used as a context manager.
    """

    def __init__(
        self,
        eseeid: str,
        serial_id: str,
        device_password: str,
        *,
        device_user: str = "admin",
        ws_timeout: float = 15.0,
    ) -> None:
        self.eseeid = eseeid
        self.serial_id = serial_id
        self.device_password = device_password
        self.device_user = device_user
        self.ws_timeout = ws_timeout

        self._sig_ws: Optional[websocket.WebSocket] = None
        self._media_ws: Optional[websocket.WebSocket] = None
        self._sess: Optional[_Session] = None
        self._opened_channel: Optional[int] = None
        self._opened_stream_type: Optional[int] = None

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def open(self, *, channel: int = 0, stream_type: int = 1) -> None:
        """Perform signaling + login + stream-open on the P2P relay."""
        if self._media_ws is not None:
            raise RuntimeError("stream already open")

        sess = _Session()
        _LOG.info("open: resolving signaling for %s (serial=%s)",
                   self.eseeid, self.serial_id)
        try:
            cv2 = _resolve_signaling(self.eseeid, serial_id=self.serial_id)
        except Exception as exc:
            raise RuntimeError(f"signaling resolve failed: {exc!r}") from exc
        _LOG.info("open: signaling @ %s:%s", cv2.get("ipv4"), cv2.get("tcpport"))
        server_sid = int(cv2.get("sid") or 0)
        if server_sid:
            sess.sid = server_sid
        try:
            media_ip, media_port, sig_ws = _resolve_media_address(
                cv2["ipv4"], int(cv2["tcpport"]), self.eseeid, sess,
                apconv=int(cv2["apconv"]),
            )
        except Exception as exc:
            raise RuntimeError(f"media address resolve failed: {exc!r}") from exc
        _LOG.info("open: media @ %s:%d", media_ip, media_port)
        try:
            media_ws = _open_media_session(
                media_ip, media_port, sess, amconv=int(cv2["amconv"]),
            )
        except Exception as exc:
            try: sig_ws.close()
            except Exception: pass
            raise RuntimeError(f"media session open failed: {exc!r}") from exc
        _LOG.info("open: media WS up, sending LOGIN")

        passwd_hash = calc_device_password(self.eseeid, self.device_password)
        _LOG.debug("passwd_hash=%s", passwd_hash)
        _send_p2pk_login(media_ws, sess, user=self.device_user,
                          password_hash=passwd_hash)
        # Drain login ACK + any initial pings
        for _ in range(4):
            data = _recv(media_ws, timeout=2.0)
            if data is None:
                break
            self._reply_to_ping(media_ws, sess, data)

        req_ctr = random.randint(0x10000000, 0x7FFFFFFF)
        body = struct.pack("<III", channel, stream_type, 2)
        api_pkt = _build_p2pk(P2PK_CMD_LIVE, req_ctr, body)
        media_ws.send_binary(_build_iot(
            IOT_DATA_PRIOR, sess.sid, api_pkt, tick=sess.bump(),
        ))
        _LOG.info("OPEN cmd=30 ch=%d stream=%d req_ctr=0x%x",
                   channel, stream_type, req_ctr)

        self._sig_ws = sig_ws
        self._media_ws = media_ws
        self._sess = sess
        self._opened_channel = channel
        self._opened_stream_type = stream_type

    def close(self) -> None:
        if (self._media_ws is not None and self._sess is not None
                and self._opened_channel is not None
                and self._opened_stream_type is not None):
            try:
                req_ctr = random.randint(0x10000000, 0x7FFFFFFF)
                body = struct.pack(
                    "<III", self._opened_channel,
                    self._opened_stream_type, 1,
                )
                api_pkt = _build_p2pk(P2PK_CMD_LIVE, req_ctr, body)
                self._media_ws.send_binary(_build_iot(
                    IOT_DATA_PRIOR, self._sess.sid, api_pkt,
                    tick=self._sess.bump(),
                ))
            except Exception as exc:  # noqa: BLE001
                _LOG.debug("error sending close: %s", exc)

        for ws in (self._media_ws, self._sig_ws):
            try:
                if ws is not None:
                    ws.close()
            except Exception:
                pass
        self._media_ws = None
        self._sig_ws = None
        self._sess = None
        self._opened_channel = None
        self._opened_stream_type = None

    def __enter__(self) -> "CloudLiveStream":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # ------------------------------------------------------------------
    # Frame iterator
    # ------------------------------------------------------------------

    def frames(
        self, *,
        max_frames: Optional[int] = None,
        idle_timeout: float = 10.0,
    ) -> Iterator[MediaFrame]:
        """Yield MediaFrame objects.  Handles PING/PONG + MARF reassembly."""
        if self._media_ws is None or self._sess is None:
            raise RuntimeError("not open")
        ws = self._media_ws
        sess = self._sess

        yielded = 0
        last_frame_at = time.monotonic()
        pending_frame: Optional[MediaFrame] = None
        pending_expected = 0
        pending_accum = bytearray()

        while True:
            if max_frames is not None and yielded >= max_frames:
                return

            data = _recv(ws, timeout=idle_timeout)
            if data is None:
                if time.monotonic() - last_frame_at > idle_timeout:
                    _LOG.warning("stream idle %.1fs, stopping", idle_timeout)
                    return
                continue

            self._reply_to_ping(ws, sess, data)

            marf_at = data.find(MARF_MAGIC)
            if marf_at < 0:
                marf_at = data.find(NARF_MAGIC)

            if marf_at >= 0:
                pending_frame = None
                pending_accum = bytearray()
                pending_expected = 0

                frame, declared_size = _parse_marf(data, marf_at)
                if len(frame.data) >= declared_size:
                    last_frame_at = time.monotonic()
                    yielded += 1
                    yield frame
                else:
                    pending_frame = frame
                    pending_expected = declared_size
                    pending_accum = bytearray(frame.data)
                continue

            if pending_frame is not None:
                payload_start = 32 if len(data) > 32 else 0
                pending_accum.extend(data[payload_start:])
                if len(pending_accum) >= pending_expected:
                    pending_frame.data = bytes(pending_accum[:pending_expected])
                    out = pending_frame
                    pending_frame = None
                    pending_accum = bytearray()
                    pending_expected = 0
                    last_frame_at = time.monotonic()
                    yielded += 1
                    yield out

    def _reply_to_ping(self, ws, sess: _Session, data: bytes) -> None:
        parsed = _parse_iot(data)
        if parsed is None:
            return
        cmd, _, _, _, payload, _ = parsed
        if cmd == IOT_PING:
            try:
                ws.send_binary(_build_iot(IOT_PONG, sess.sid, payload, tick=0))
            except Exception:
                pass


# ---------------------------------------------------------------------------
# Short-lived control session (PTZ, capability probe) — no video stream open.
# ---------------------------------------------------------------------------

class CloudP2PControl:
    """Short-lived P2PK session used for non-streaming commands.

    Unlike :class:`CloudLiveStream` this does not call cmd=30 live-open; it
    just authenticates and lets the caller send SOUP or PTZ commands then
    close.  Use as a context manager::

        with CloudP2PControl(eseeid, serial_id, device_password) as c:
            caps = c.probe_capabilities()      # read IPCam feature flags
            c.ptz("up", speed=6)               # non-blocking move-up
            time.sleep(0.5)
            c.ptz("stop")

    Opening a session takes ~1-2 s (signaling + login).  PTZ moves are
    fire-and-forget: the device acks via cmd=21 but the response is not
    waited for, matching the vendor app's behaviour.
    """

    def __init__(
        self,
        eseeid: str,
        serial_id: str,
        device_password: str,
        *,
        device_user: str = "admin",
    ) -> None:
        self.eseeid = eseeid
        self.serial_id = serial_id
        self.device_password = device_password
        self.device_user = device_user
        self._sig_ws: Optional[websocket.WebSocket] = None
        self._media_ws: Optional[websocket.WebSocket] = None
        self._sess: Optional[_Session] = None
        self._passwd_hash: Optional[str] = None

    def open(self) -> None:
        if self._media_ws is not None:
            raise RuntimeError("already open")
        sess = _Session()
        cv2 = _resolve_signaling(self.eseeid, serial_id=self.serial_id)
        server_sid = int(cv2.get("sid") or 0)
        if server_sid:
            sess.sid = server_sid
        media_ip, media_port, sig_ws = _resolve_media_address(
            cv2["ipv4"], int(cv2["tcpport"]), self.eseeid, sess,
            apconv=int(cv2["apconv"]),
        )
        media_ws = _open_media_session(
            media_ip, media_port, sess, amconv=int(cv2["amconv"]),
        )
        self._passwd_hash = calc_device_password(self.eseeid, self.device_password)
        _send_p2pk_login(media_ws, sess, user=self.device_user,
                          password_hash=self._passwd_hash)
        # Drain login ACK + any initial pings
        for _ in range(4):
            data = _recv(media_ws, timeout=2.0)
            if data is None:
                break
            parsed = _parse_iot(data)
            if parsed and parsed[0] == IOT_PING:
                media_ws.send_binary(_build_iot(
                    IOT_PONG, sess.sid, parsed[4], tick=0,
                ))
        self._sig_ws = sig_ws
        self._media_ws = media_ws
        self._sess = sess

    def close(self) -> None:
        for ws in (self._media_ws, self._sig_ws):
            try:
                if ws is not None:
                    ws.close()
            except Exception:
                pass
        self._media_ws = None
        self._sig_ws = None
        self._sess = None

    def __enter__(self) -> "CloudP2PControl":
        self.open()
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # ------------------------------------------------------------------
    # PTZ
    # ------------------------------------------------------------------
    def ptz(self, action: str, *, channel: int = 0, speed: int = 6,
            preset: int = 0) -> None:
        """Send a PTZ command.

        ``action`` is one of the keys in :data:`PTZ_ACTIONS`
        (``up``/``down``/``left``/``right``/``stop``/``zoom_in``/
        ``zoom_out``/``preset_go``/``preset_set``/``preset_clear``/…).

        For directional moves, ``speed`` 3-8 (default 6, matches vendor).
        For preset ops, pass the preset index in ``preset``.
        """
        if self._media_ws is None or self._sess is None:
            raise RuntimeError("not open")
        if action not in PTZ_ACTIONS:
            raise ValueError(f"unknown PTZ action: {action!r}")
        act = PTZ_ACTIONS[action]
        param1 = preset if action.startswith("preset") else max(3, min(8, int(speed)))
        param2 = 0
        body = struct.pack("<IIII", channel, act, param1, param2)
        req_ctr = random.randint(0x10000000, 0x7FFFFFFF)
        api_pkt = _build_p2pk(P2PK_CMD_PTZ, req_ctr, body)
        self._media_ws.send_binary(_build_iot(
            IOT_DATA_PRIOR, self._sess.sid, api_pkt, tick=self._sess.bump(),
        ))
        _LOG.info("PTZ cmd=20 ch=%d action=%s(%d) p1=%d p2=%d",
                   channel, action, act, param1, param2)

    # ------------------------------------------------------------------
    # Capability probe
    # ------------------------------------------------------------------
    def probe_capabilities(self, *, channel: int = 0,
                           timeout: float = 5.0) -> dict:
        """Query the device and return a flat capability dict.

        Returns something like::

            {
              "ptz": True,
              "ptz_speed": 6,
              "model": "B4-Q-AP",
              "firmware": "4.2.52.0",
              "ir": False,
              ...
            }

        Keys are inferred from the vendor SOUP response; missing keys mean
        the device didn't report that capability.
        """
        if self._media_ws is None or self._sess is None:
            raise RuntimeError("not open")
        assert self._passwd_hash is not None

        req = {
            "Version": "2.0.0",
            "Method": "get",
            "IPCam": {
                "DeviceInfo": {},
                "ptzManager": {},
                "ChannelInfo": [{}],
                "Feature": {},
                "WorkMode": {},
            },
            "Authorization": {
                "Verify": "", "username": self.device_user,
                "password": self._passwd_hash,
            },
        }
        import json as _json
        json_bytes = _json.dumps(req, separators=(",", ":")).encode()
        inner = struct.pack("<I", len(json_bytes)) + json_bytes
        inner = inner.ljust(2052, b"\x00")
        api_pkt = _build_p2pk(P2PK_CMD_SETTINGS, 0x498A63FD, inner)
        self._media_ws.send_binary(_build_iot(
            IOT_DATA_PRIOR, self._sess.sid, api_pkt,
            tick=self._sess.bump(),
        ))

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            data = _recv(self._media_ws, timeout=1.0)
            if data is None:
                continue
            parsed = _parse_iot(data)
            if not parsed:
                continue
            cmd, _, _, _, payload, _ = parsed
            if cmd == IOT_PING:
                self._media_ws.send_binary(_build_iot(
                    IOT_PONG, self._sess.sid, payload, tick=0,
                ))
                continue
            if cmd != IOT_DATA_PRIOR or payload[:4] != _P2PK_MAGIC:
                continue
            api_cmd = struct.unpack("<I", payload[12:16])[0]
            if api_cmd != 81:
                continue
            body_len = struct.unpack("<I", payload[20:24])[0]
            body = payload[24:24 + body_len]
            inner_len = struct.unpack("<I", body[:4])[0]
            body_json = body[4:4 + inner_len].rstrip(b"\x00")
            try:
                obj = _json.loads(body_json)
            except Exception:
                continue
            ipcam = obj.get("IPCam") or {}
            dev = ipcam.get("DeviceInfo") or {}
            ptz = ipcam.get("ptzManager")
            return {
                "ptz": isinstance(ptz, dict),
                "ptz_speed": (ptz or {}).get("ptzCtrlSpeed", 6),
                "model": dev.get("Model"),
                "firmware": dev.get("FWVersion"),
                "mac": dev.get("MAC"),
                "raw": obj,
            }
        _LOG.warning("probe_capabilities: no reply in %.1fs", timeout)
        return {"ptz": False}


# ---------------------------------------------------------------------------
# Playback (SD-card recording replay)
# ---------------------------------------------------------------------------

@dataclass
class PlaybackRecord:
    """A single motion-triggered recording on the camera's SD card.

    Returned by :meth:`PlaybackSession.list_recordings`.  Pass the
    ``start_time`` to :meth:`PlaybackSession.download_clip` to fetch it.
    """
    start_time: int   # unix timestamp (UTC)
    end_time: int     # unix timestamp (UTC)
    record_type: int  # 2 = motion detection on our hardware
    raw: bytes = field(default=b"", repr=False)

    @property
    def duration(self) -> int:
        return self.end_time - self.start_time


class PlaybackSession:
    """Short-lived P2P session to list and download SD-card recordings.

    Usage::

        with PlaybackSession(eseeid, serial_id, device_password) as p:
            recs = p.list_recordings(start_utc, end_utc)
            # pick one
            with open('/tmp/clip.h265', 'wb') as f:
                for frame in p.stream_clip(recs[0], max_seconds=30):
                    if frame.codec == 'H265':
                        f.write(frame.data)

    The protocol is:

    1. ``cmd=40 subcmd=1`` SEARCH with start/end unix timestamps → device
       responds with a 52-byte activity bitmap plus a trailer of 20-byte
       records (flag, type, start_ts, end_ts, reserved).
    2. ``cmd=40 subcmd=3`` REFINE with an 8-hour window containing the
       record of interest → device immediately starts streaming MARF frames
       for the first matching clip in that window.

    Note: playback frames use *numeric* codec IDs (``0x0f`` = H.265) in
    the MARF header instead of the ASCII ``"H264"``/``"H265"`` tags used
    by live streams.  Our parser handles both.
    """

    def __init__(
        self,
        eseeid: str,
        serial_id: str,
        device_password: str,
        *,
        device_user: str = "admin",
    ) -> None:
        self.eseeid = eseeid
        self.serial_id = serial_id
        self.device_password = device_password
        self.device_user = device_user
        self._ctrl: Optional[CloudP2PControl] = None

    def open(self) -> None:
        if self._ctrl is not None:
            raise RuntimeError("already open")
        self._ctrl = CloudP2PControl(
            eseeid=self.eseeid, serial_id=self.serial_id,
            device_password=self.device_password, device_user=self.device_user,
        )
        self._ctrl.open()

    def close(self) -> None:
        if self._ctrl is not None:
            try:
                self._ctrl.close()
            finally:
                self._ctrl = None

    def __enter__(self) -> "PlaybackSession":
        self.open()
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # ------------------------------------------------------------------
    # List recordings
    # ------------------------------------------------------------------
    def list_recordings(
        self, start_utc: int, end_utc: int, *,
        channel: int = 0, max_results: int = 5000,
        timeout: float = 8.0,
    ) -> list[PlaybackRecord]:
        """Return the list of recordings on the SD card within the given
        UTC timestamp window.

        ``start_utc`` and ``end_utc`` should typically bracket a day in UTC
        (midnight to midnight -1 s).  The device appears to limit search
        granularity to roughly 24-hour windows.
        """
        if self._ctrl is None:
            raise RuntimeError("session not open")
        ws = self._ctrl._media_ws
        sess = self._ctrl._sess
        assert ws is not None and sess is not None

        body = bytearray(52)
        struct.pack_into("<I", body, 0, PLAYBACK_SUB_SEARCH)
        struct.pack_into("<I", body, 8, 1)
        struct.pack_into("<I", body, 24, 15)
        struct.pack_into("<I", body, 32, int(start_utc))
        struct.pack_into("<I", body, 36, int(end_utc))
        struct.pack_into("<I", body, 40, channel + 1)
        struct.pack_into("<I", body, 48, int(max_results))

        req_ctr = random.randint(0x10000000, 0x7FFFFFFF)
        api_pkt = _build_p2pk(P2PK_CMD_PLAYBACK, req_ctr, bytes(body))
        ws.send_binary(_build_iot(
            IOT_DATA_PRIOR, sess.sid, api_pkt, tick=sess.bump(),
        ))
        _LOG.info("playback SEARCH ch=%d window=%d..%d",
                   channel, start_utc, end_utc)

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            data = _recv(ws, timeout=1.0)
            if data is None:
                continue
            parsed = _parse_iot(data)
            if not parsed:
                continue
            cmd, _, _, _, payload, _ = parsed
            if cmd == IOT_PING:
                ws.send_binary(_build_iot(
                    IOT_PONG, sess.sid, payload, tick=0,
                ))
                continue
            if cmd != IOT_DATA_PRIOR or payload[:4] != _P2PK_MAGIC:
                continue
            api_cmd = struct.unpack("<I", payload[12:16])[0]
            if api_cmd != P2PK_CMD_PLAYBACK_ACK:
                continue
            body_len = struct.unpack("<I", payload[20:24])[0]
            resp_body = payload[24:24 + body_len]
            if len(resp_body) < 4:
                continue
            sub = struct.unpack("<I", resp_body[:4])[0]
            if sub != PLAYBACK_SUB_SEARCH:
                continue
            trailer = payload[24 + body_len:]
            records: list[PlaybackRecord] = []
            for i in range(0, len(trailer) - 19, 20):
                rec = trailer[i:i + 20]
                _flag, rec_type, s, e, _rsv = struct.unpack("<IIIII", rec)
                if s == 0 and e == 0:
                    continue
                records.append(PlaybackRecord(
                    start_time=s, end_time=e, record_type=rec_type, raw=rec,
                ))
            _LOG.info("playback SEARCH -> %d records", len(records))
            return records
        _LOG.warning("playback SEARCH: no reply in %.1fs", timeout)
        return []

    # ------------------------------------------------------------------
    # Stream a clip
    # ------------------------------------------------------------------
    def stream_clip(
        self, record: PlaybackRecord, *,
        channel: int = 0, max_seconds: float = 60.0,
        idle_timeout: float = 10.0,
    ) -> Iterator[MediaFrame]:
        """Yield :class:`MediaFrame` objects for the recording that starts
        at ``record.start_time``.

        Internally this issues ``cmd=40 subcmd=3 REFINE`` with an 8-hour
        window beginning at ``record.start_time``; the device then streams
        MARF frames containing the H.265 (or H.264) bitstream.

        Playback streams until either ``max_seconds`` of wall-clock time
        elapses or the device stops sending frames for ``idle_timeout``
        seconds, whichever comes first.
        """
        if self._ctrl is None:
            raise RuntimeError("session not open")
        ws = self._ctrl._media_ws
        sess = self._ctrl._sess
        assert ws is not None and sess is not None

        body = bytearray(52)
        struct.pack_into("<I", body, 0, PLAYBACK_SUB_REFINE)
        struct.pack_into("<I", body, 8, 1)
        struct.pack_into("<I", body, 24, 15)
        struct.pack_into("<I", body, 32, int(record.start_time))
        struct.pack_into("<I", body, 36, int(record.start_time) + 28800)
        struct.pack_into("<I", body, 44, 0xFFFFFFFF)
        struct.pack_into("<I", body, 48, 0xFFFFFFFF)

        req_ctr = random.randint(0x10000000, 0x7FFFFFFF)
        api_pkt = _build_p2pk(P2PK_CMD_PLAYBACK, req_ctr, bytes(body))
        ws.send_binary(_build_iot(
            IOT_DATA_PRIOR, sess.sid, api_pkt, tick=sess.bump(),
        ))
        _LOG.info(
            "playback REFINE ts=%d (triggers streaming)", record.start_time,
        )

        # Reuse CloudLiveStream.frames() for MARF reassembly — same wire
        # format as live streams.  Build a transient CloudLiveStream shell
        # that points at our already-open websockets.
        fake = CloudLiveStream.__new__(CloudLiveStream)
        fake._media_ws = ws
        fake._sess = sess
        fake._sig_ws = self._ctrl._sig_ws
        fake._opened_channel = channel
        fake._opened_stream_type = 0

        deadline = time.monotonic() + max_seconds
        for frame in fake.frames(idle_timeout=idle_timeout):
            yield frame
            if time.monotonic() > deadline:
                _LOG.info("playback stream: max_seconds=%.1f reached",
                           max_seconds)
                try:
                    stop_body = bytearray(52)
                    struct.pack_into("<I", stop_body, 0, PLAYBACK_SUB_STOP)
                    stop_pkt = _build_p2pk(
                        P2PK_CMD_PLAYBACK,
                        random.randint(0x10000000, 0x7FFFFFFF),
                        bytes(stop_body),
                    )
                    ws.send_binary(_build_iot(
                        IOT_DATA_PRIOR, sess.sid, stop_pkt,
                        tick=sess.bump(),
                    ))
                except Exception:
                    pass
                break

    # ------------------------------------------------------------------
    # Convenience: download a clip to an MP4 file
    # ------------------------------------------------------------------
    def download_clip(
        self, record: PlaybackRecord, output_path: str, *,
        channel: int = 0, max_seconds: Optional[float] = None,
        idle_timeout: float = 10.0,
    ) -> dict:
        """Download a clip to ``output_path`` as an MP4 file.

        Spawns ffmpeg to mux the raw HEVC/H.264 bitstream into MP4.
        Returns a dict with ``frames``, ``bytes_raw``, ``bytes_out``,
        ``duration_sec``.

        ``max_seconds`` defaults to ``record.duration + 5`` so the whole
        clip is captured without wasting time waiting after it ends.
        """
        if max_seconds is None:
            max_seconds = float(record.duration) + 5.0

        import subprocess
        import tempfile

        tmp_raw = tempfile.NamedTemporaryFile(
            suffix=".h265", delete=False,
        ).name
        try:
            n_video = 0
            bytes_raw = 0
            codec = "H265"
            t0 = time.monotonic()
            with open(tmp_raw, "wb") as f:
                for frame in self.stream_clip(
                    record, channel=channel,
                    max_seconds=max_seconds, idle_timeout=idle_timeout,
                ):
                    if frame.codec in ("H264", "H265"):
                        codec = frame.codec
                        f.write(frame.data)
                        n_video += 1
                        bytes_raw += len(frame.data)
            elapsed = time.monotonic() - t0

            if bytes_raw == 0:
                raise RuntimeError("no video frames received")

            fmt = "hevc" if codec == "H265" else "h264"
            # Assume 14 fps for PTS synthesis; real framerate in MARF
            # header varies but 14 matches our hardware's typical output.
            r = subprocess.run(
                [
                    "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                    "-r", "14", "-f", fmt, "-i", tmp_raw,
                    "-c:v", "copy", output_path,
                ],
                capture_output=True,
            )
            if r.returncode != 0:
                raise RuntimeError(
                    f"ffmpeg mux failed: {r.stderr.decode('utf-8', 'replace')[:300]}"
                )
            import os
            bytes_out = os.path.getsize(output_path)
            return {
                "frames": n_video,
                "bytes_raw": bytes_raw,
                "bytes_out": bytes_out,
                "duration_sec": elapsed,
                "codec": codec,
            }
        finally:
            try:
                import os
                os.unlink(tmp_raw)
            except OSError:
                pass
