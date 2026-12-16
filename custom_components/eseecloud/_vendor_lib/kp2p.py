import base64
import json
import queue
import random
import struct
import threading
import time
from typing import Any, Callable, Iterator

import websocket

from .crypto import kp2p_login_field
from .models import VideoFrame

ARQ_OPEN = bytes.fromhex("d9ffcc028c38eed2d199ac6026947fae")
ARQ_OPEN_RES = bytes.fromhex("96d5390d12fcbe8f4790d932ccd849f3")
ARQ_PREFIX = bytes.fromhex("cefaeffe")
IOT_MAGIC = bytes.fromhex("abbccdde")
API_MAGIC = 0x4B503250
API_MAGIC_BYTES = struct.pack("<I", API_MAGIC)
MARF = 0x4652414D
NARF = 0x4652414E

IOT_PING = 17
IOT_PONG = 18
IOT_DATA = 19
IOT_OPEN_REQ = 20
IOT_OPEN_RES = 21
IOT_DATA_PRIOR = 43

AUTH_REQ, AUTH_RSP = 10, 11
PTZ_REQ, PTZ_RSP = 20, 21
LIVE_REQ, LIVE_RSP = 30, 31
SETUP_REQ, SETUP_RSP = 80, 81
SETUP2_REQ, SETUP2_RSP = 150, 151

PTZ_ACTIONS = {
    "stop": 0,
    "auto": 1,
    "up": 2,
    "down": 3,
    "left": 4,
    "right": 5,
    "iris-open": 6,
    "iris-close": 7,
    "zoomin": 8,
    "zoomout": 9,
    "focus-far": 10,
    "focus-near": 11,
    "aux": 12,
    "preset-set": 13,
    "preset-go": 14,
    "preset-clear": 15,
}


class Kp2pError(Exception):
    pass


class Kp2pAuthError(Kp2pError):
    pass


class Kp2pBusyError(Kp2pError):
    pass


class Kp2pClient:
    def __init__(
        self,
        host: str,
        port: int = 10000,
        username: str = "admin",
        password: str = "",
        channel: int = 0,
        stream: int = 0,
        timeout: float = 10.0,
    ):
        self.host = host
        self.port = port
        self.username = username
        self.password = password
        self.channel = channel
        self.stream = stream
        self.timeout = timeout

        self._ws: websocket.WebSocket | None = None
        self._rx_thread: threading.Thread | None = None
        self._ping_thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._handshake = threading.Event()
        self._opened = threading.Event()
        self._authed = threading.Event()
        self._open_error = 0
        self._auth_result = -1
        self._session_id = random.randint(1, 9999)
        self._counter = 0
        self._counter_lock = threading.Lock()
        self._replies: dict[int, queue.Queue[int]] = {}
        self._api_payloads: dict[int, bytes] = {}
        self._frames: queue.Queue[VideoFrame] = queue.Queue()
        self._frames_last: VideoFrame | None = None
        self._fragment: dict[str, Any] | None = None
        self._error: Exception | None = None
        self._last_frame = 0.0
        self._on_frame: Callable[[VideoFrame], None] | None = None

    def _send_raw(self, payload: bytes) -> None:
        if self._ws is None:
            raise Kp2pError("not connected")
        self._ws.send(ARQ_PREFIX + struct.pack("<I", len(payload)))
        self._ws.send(payload)

    def _iot_send(self, command: int, payload: bytes = b"") -> None:
        header = bytearray(32)
        header[0:4] = IOT_MAGIC
        header[4] = command
        header[11] = 1
        struct.pack_into("<I", header, 16, self._session_id)
        struct.pack_into("<I", header, 28, len(payload))
        self._send_raw(bytes(header) + payload)

    def _api_send(self, command: int, payload: bytes) -> int:
        with self._counter_lock:
            self._counter += 1
            counter = self._counter
        header = struct.pack(
            "<IIIIII", API_MAGIC, 1, counter, command, 0, len(payload)
        )
        self._replies[command] = queue.Queue(maxsize=1)
        self._iot_send(IOT_DATA, header + payload)
        return counter

    def _await_reply(self, command: int, timeout: float | None = None) -> int:
        reply = self._replies.get(command)
        if reply is None:
            raise Kp2pError(f"no pending request for command {command}")
        try:
            return reply.get(timeout=timeout or self.timeout)
        except queue.Empty as exc:
            raise Kp2pError(f"timeout waiting for answer to command {command}") from exc
        finally:
            self._replies.pop(command, None)

    def _recv(self) -> bytes:
        if self._ws is None:
            raise Kp2pError("not connected")
        data = self._ws.recv()
        return data.encode("utf-8") if isinstance(data, str) else bytes(data)

    def _rx_loop(self) -> None:
        try:
            while not self._stop.is_set():
                data = self._recv()
                if not data:
                    break
                if data[:4] == ARQ_PREFIX:
                    continue
                if data[:16] == ARQ_OPEN_RES:
                    self._handshake.set()
                    continue
                if len(data) < 32 or data[:4] != IOT_MAGIC:
                    continue
                command = data[4]
                error = struct.unpack_from("<i", data, 24)[0]
                body = data[32:]
                if command == IOT_OPEN_RES:
                    self._open_error = error
                    self._opened.set()
                elif command in (IOT_DATA, IOT_DATA_PRIOR):
                    self._handle_data(body)
        except Exception as exc:
            self._error = exc
            self._authed.set()
            self._opened.set()
            self._handshake.set()

    def _handle_data(self, body: bytes) -> None:
        if self._fragment is not None:
            is_api = (
                len(body) >= 24
                and body[:4] == API_MAGIC_BYTES
                and struct.unpack_from("<I", body, 20)[0] == len(body) - 24
            )
            if not is_api:
                self._fragment["chunks"].append(body)
                self._fragment["got"] += len(body)
                if self._fragment["got"] >= self._fragment["size"]:
                    data = b"".join(self._fragment["chunks"])[: self._fragment["size"]]
                    frame = self._fragment["frame"]
                    self._fragment = None
                    self._emit_frame(data, frame)
                return
        if len(body) < 4:
            return
        magic = struct.unpack_from("<I", body, 0)[0]
        if magic == API_MAGIC and len(body) >= 24:
            command, result = struct.unpack_from("<Ii", body, 12)
            payload = body[24:]
            self._api_payloads[command] = payload
            if command == AUTH_RSP:
                self._auth_result = result
                self._authed.set()
            reply = self._replies.get(command)
            if reply is not None and reply.empty():
                reply.put(result)
            return
        if magic in (MARF, NARF):
            self._handle_media(body)

    def _handle_media(self, body: bytes) -> None:
        record = body[40:] if struct.unpack_from("<I", body, 0)[0] == NARF else body
        if len(record) < 56:
            return
        head_type, size = struct.unpack_from("<II", record, 8)
        if head_type != 0:
            return
        fields = record[24:]
        frame_type, channel = struct.unpack_from("<II", fields, 0)
        meta = fields[8:]
        codec = meta[:8].split(b"\x00")[0].decode("ascii", errors="replace")
        fps, width, height = struct.unpack_from("<III", meta, 8)
        data = meta[32:]
        if self.channel is not None and channel != self.channel:
            return
        if frame_type != 0 and codec not in ("H264", "H265"):
            self._error = Kp2pError(f"unsupported codec: {codec}")
            return
        frame = VideoFrame(channel, frame_type, codec, fps, width, height, data)
        if frame_type == 0:
            return
        self._frames_last = frame
        self._last_frame = time.monotonic()
        if fps == 0:
            self._last_frame = 0.0
            return
        if len(data) < size:
            self._fragment = {
                "size": size,
                "got": len(data),
                "chunks": [data],
                "ftype": frame_type,
                "frame": frame,
            }
            return
        self._emit_frame(data[:size], frame)

    def _emit_frame(self, data: bytes, frame: VideoFrame) -> None:
        self._last_frame = time.monotonic()
        emitted = VideoFrame(
            frame.channel,
            frame.frame_type,
            frame.codec,
            frame.fps,
            frame.width,
            frame.height,
            data,
        )
        self._frames_last = emitted
        if self._on_frame:
            self._on_frame(emitted)
        self._frames.put(emitted)

    def _ping_loop(self) -> None:
        while not self._stop.wait(10.0):
            try:
                self._iot_send(IOT_PING, bytes(96))
            except Exception:
                break

    def connect(self) -> None:
        self._ws = websocket.create_connection(
            f"ws://{self.host}:{self.port}", timeout=self.timeout
        )
        self._stop.clear()
        self._rx_thread = threading.Thread(target=self._rx_loop, daemon=True)
        self._rx_thread.start()
        self._ws.send(ARQ_OPEN + struct.pack("<I", self._session_id))
        if not self._handshake.wait(self.timeout):
            raise Kp2pError("no handshake answer from NVR")
        self._iot_send(IOT_OPEN_REQ, struct.pack("<I", self._session_id) + bytes(4))
        if not self._opened.wait(self.timeout):
            raise Kp2pError("no session answer from NVR")
        if self._open_error != 0:
            raise Kp2pError(f"session refused: {self._open_error}")
        credentials = kp2p_login_field(self.username) + kp2p_login_field(self.password)
        self._api_send(AUTH_REQ, credentials)
        if not self._authed.wait(self.timeout):
            raise Kp2pError("no login answer from NVR")
        if self._auth_result != 0:
            raise Kp2pAuthError(f"login refused: {self._auth_result}")
        self._ping_thread = threading.Thread(target=self._ping_loop, daemon=True)
        self._ping_thread.start()

    def hello(self) -> bool:
        self._ws = websocket.create_connection(
            f"ws://{self.host}:{self.port}", timeout=self.timeout
        )
        try:
            self._ws.send(ARQ_OPEN + struct.pack("<I", self._session_id))
            if self._recv()[:16] != ARQ_OPEN_RES:
                raise Kp2pError("unexpected handshake answer")
            self._iot_send(IOT_OPEN_REQ, struct.pack("<I", self._session_id) + bytes(4))
            deadline = time.monotonic() + self.timeout
            while time.monotonic() < deadline:
                data = self._recv()
                if len(data) >= 32 and data[:4] == IOT_MAGIC and data[4] == IOT_OPEN_RES:
                    error = struct.unpack_from("<i", data, 24)[0]
                    if error != 0:
                        raise Kp2pError(f"session refused: {error}")
                    return True
            raise Kp2pError("no session answer")
        finally:
            self.close()

    def request_live(self, channel: int | None = None, stream: int | None = None) -> None:
        channel = self.channel if channel is None else channel
        stream = self.stream if stream is None else stream
        self.channel = channel
        self._api_send(LIVE_REQ, struct.pack("<III", channel, stream, 2))
        result = self._await_reply(LIVE_RSP)
        if result != 0:
            raise Kp2pBusyError(f"live request refused: {result}")

    def iter_frames(
        self,
        *,
        channel: int | None = None,
        stream: int | None = None,
        watchdog: float = 8.0,
        max_wait: float = 20.0,
    ) -> Iterator[VideoFrame]:
        self.request_live(channel, stream)
        deadline = time.monotonic() + max_wait
        while not self._stop.is_set():
            remaining = deadline - time.monotonic()
            try:
                frame = self._frames.get(timeout=max(0.1, min(1.0, remaining)))
            except queue.Empty:
                if self._error:
                    raise self._error
                if self._frames_last and time.monotonic() - self._last_frame > watchdog:
                    raise Kp2pBusyError("stream frozen")
                if remaining <= 0:
                    raise Kp2pBusyError("no video frames received")
                continue
            deadline = time.monotonic() + max_wait
            yield frame

    def stream_to(
        self,
        writer: Any,
        *,
        channel: int | None = None,
        stream: int | None = None,
        duration: float | None = None,
        **kwargs: Any,
    ) -> int:
        started = time.monotonic()
        written = 0
        for frame in self.iter_frames(channel=channel, stream=stream, **kwargs):
            if frame.frame_type in (1, 2):
                writer.write(frame.data)
                written += len(frame.data)
            if duration and time.monotonic() - started >= duration:
                break
        return written

    def ptz(
        self,
        action: str | int,
        *,
        speed: int = 4,
        preset: int = 1,
        channel: int | None = None,
        hold_ms: int = 0,
        param2: int = 0,
    ) -> int:
        channel = self.channel if channel is None else channel
        code = PTZ_ACTIONS[action] if isinstance(action, str) else int(action)
        param1 = preset if code in (13, 14, 15) else speed
        self._api_send(PTZ_REQ, struct.pack("<IIII", channel, code, param1, param2))
        result = self._await_reply(PTZ_RSP)
        if hold_ms > 0 and 2 <= code <= 11:
            time.sleep(hold_ms / 1000.0)
            self._api_send(PTZ_REQ, struct.pack("<IIII", channel, 0, 0, 0))
            self._await_reply(PTZ_RSP)
        return result

    def settings(
        self,
        api: str,
        *,
        method: str = "Get",
        params: dict[str, Any] | None = None,
        extended: bool = True,
    ) -> dict[str, Any] | str:
        request: dict[str, Any] = {
            "DEV": "XVR",
            "Version": "1.0.0",
            "API": api,
            "Method": method,
        }
        if params is not None:
            request["Parameter"] = params
        request["Authorization"] = {
            "UserName": self.username,
            "Type": "Basic",
            "Digest": base64.b64encode(
                f"{api}:{self.username}:{self.password}".encode("utf-8")
            ).decode("ascii"),
        }
        body = json.dumps(request, separators=(",", ":")).encode("utf-8")
        if extended:
            packet = struct.pack("<I", len(body)) + bytes(32)
            command, answer = SETUP2_REQ, SETUP2_RSP
            offset, length_offset = 36, 32
        else:
            packet = bytearray(2052)
            struct.pack_into("<I", packet, 0, len(body))
            packet[4 : 4 + min(len(body), 2047)] = body[:2047]
            packet = bytes(packet)
            command, answer = SETUP_REQ, SETUP_RSP
            offset, length_offset = 4, 0
        self._api_send(command, packet + body)
        result = self._await_reply(answer)
        if result != 0:
            raise Kp2pError(f"settings request refused: {result}")
        payload = self._api_payloads.get(answer, b"")
        if len(payload) < offset:
            raise Kp2pError("short settings answer")
        size = struct.unpack_from("<I", payload, length_offset)[0]
        text = payload[offset : offset + size].decode("utf-8", errors="replace")
        try:
            return json.loads(text)
        except ValueError:
            return text

    def close(self) -> None:
        self._stop.set()
        if self._ws is not None:
            try:
                self._ws.close()
            except Exception:
                pass
            self._ws = None

    def __enter__(self) -> "Kp2pClient":
        self.connect()
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()
