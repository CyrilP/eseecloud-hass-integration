"""Camera platforms for EseeCloud.

Two entities per device:

* ``EseeCloudSnapshotCamera`` — thumbnail of the most recent cloud alarm
  event (cheap, polled via the coordinator).
* ``EseeCloudLiveCamera``     — on-demand live stream via the cloud P2P
  relay.  Opens a ``CloudLiveStream`` on request, waits for an I-frame,
  decodes it to JPEG with ffmpeg and returns the image.  Supports HA's
  streaming machinery by spawning an ffmpeg worker that pipes the raw
  H.264/H.265 bitstream into an MPEG-TS over the loopback interface.
"""
from __future__ import annotations

import asyncio
import logging
import socket
import struct
import threading
import time
from typing import Optional

from homeassistant.components.camera import (
    Camera,
    CameraEntityFeature,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import (
    CONF_DEVICE_NAME,
    CONF_ESEEID,
    DATA_CLIENT,
    DATA_COORDINATOR,
    DATA_DEVICE,
    DOMAIN,
)
from .coordinator import EseeAlarmCoordinator
from ._vendor_lib.cloud_p2p import CloudLiveStream

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    data = hass.data[DOMAIN][entry.entry_id]
    coordinator: EseeAlarmCoordinator = data[DATA_COORDINATOR]
    client = data[DATA_CLIENT]
    device = data.get(DATA_DEVICE)

    entities: list[Camera] = [
        EseeCloudSnapshotCamera(coordinator, client, entry),
    ]
    if device is not None:
        # Two live entities per device: HD (stream_type=0, main / high-res)
        # and SD (stream_type=1, sub / low-res).  This matches the two
        # qualities exposed by the vendor EseeCloud app.  Each has its own
        # bridge so HD and SD can be opened simultaneously by different
        # dashboards without interference.
        for st, label, suffix in (
            (0, "Live HD", "live_hd"),
            (1, "Live SD", "live_sd"),
        ):
            entities.append(
                EseeCloudLiveCamera(
                    device, entry,
                    stream_type=st,
                    quality_label=label,
                    unique_suffix=suffix,
                )
            )
        # Camera showing the first keyframe of the most recent
        # motion-triggered recording from the SD card, with an attribute
        # pointing to the downloaded MP4 for playback.
        entities.append(EseeCloudLastClipCamera(coordinator, device, entry))
    async_add_entities(entities)


# ---------------------------------------------------------------------------
# Snapshot of last alarm (unchanged)
# ---------------------------------------------------------------------------

class EseeCloudSnapshotCamera(CoordinatorEntity[EseeAlarmCoordinator], Camera):
    """Shows the thumbnail of the most recent cloud alarm event."""

    _attr_has_entity_name = True
    _attr_name = "Last event snapshot"

    def __init__(
        self,
        coordinator: EseeAlarmCoordinator,
        client,
        entry: ConfigEntry,
    ) -> None:
        CoordinatorEntity.__init__(self, coordinator)
        Camera.__init__(self)
        self._client = client
        self._eseeid = entry.data[CONF_ESEEID]
        self._device_name = entry.data.get(CONF_DEVICE_NAME, self._eseeid)
        self._attr_unique_id = f"{self._eseeid}_snapshot"
        self._cached_image: bytes | None = None
        self._cached_key: str | None = None

    @property
    def device_info(self) -> DeviceInfo:
        return DeviceInfo(
            identifiers={(DOMAIN, self._eseeid)},
            name=self._device_name,
            manufacturer="EseeCloud",
            model="Cloud camera",
        )

    @property
    def extra_state_attributes(self) -> dict | None:
        ev = self.coordinator.data.latest if self.coordinator.data else None
        if not ev:
            return None
        return {
            "eseeid": ev.eseeid,
            "channel": ev.channel,
            "event_type": ev.event_type,
            "dev_time": ev.dev_time,
            "message_id": ev.message_id,
        }

    async def async_camera_image(
        self, width: int | None = None, height: int | None = None
    ) -> bytes | None:
        data = self.coordinator.data
        if not data or not data.latest or not data.latest.has_cloud_snapshot:
            return None
        ev = data.latest

        if ev.unique_key == self._cached_key and self._cached_image is not None:
            return self._cached_image

        try:
            image = await self.hass.async_add_executor_job(
                self._client.event_snapshot, ev, data.read_token
            )
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning(
                "Failed to download snapshot for event %s: %s", ev.unique_key, err
            )
            return None

        self._cached_image = image
        self._cached_key = ev.unique_key
        return image

    @callback
    def _handle_coordinator_update(self) -> None:
        new_latest = (
            self.coordinator.data.latest if self.coordinator.data else None
        )
        if new_latest and new_latest.unique_key != self._cached_key:
            self._cached_image = None
        super()._handle_coordinator_update()


# ---------------------------------------------------------------------------
# Last motion-clip camera (SD-card playback)
# ---------------------------------------------------------------------------

class EseeCloudLastClipCamera(CoordinatorEntity[EseeAlarmCoordinator], Camera):
    """Shows the first frame of the most recent motion-triggered recording
    on the camera's SD card.

    When a new motion event arrives via the cloud alarm feed, this entity
    downloads the matching clip from the SD card (via P2P playback) and
    extracts its first frame as a JPEG.  The full MP4 is cached under the
    ``clip_file_path`` attribute for dashboards / automations that want
    to play it.
    """

    _attr_has_entity_name = True
    _attr_name = "Last motion clip"
    _attr_icon = "mdi:video"

    def __init__(self, coordinator: EseeAlarmCoordinator, device,
                 entry: ConfigEntry) -> None:
        CoordinatorEntity.__init__(self, coordinator)
        Camera.__init__(self)
        self._device = device
        self._eseeid = str(device.eseeid)
        self._device_name = entry.data.get(CONF_DEVICE_NAME, self._eseeid)
        self._attr_unique_id = f"{self._eseeid}_last_clip"
        self._clip_lock = asyncio.Lock()
        self._cached_jpeg: Optional[bytes] = None
        self._cached_for_key: Optional[str] = None
        self._cached_clip_path: Optional[str] = None
        self._cached_clip_meta: dict = {}

    @property
    def device_info(self) -> DeviceInfo:
        return DeviceInfo(
            identifiers={(DOMAIN, self._eseeid)},
            name=self._device_name,
            manufacturer="EseeCloud",
            model="Cloud camera",
        )

    @property
    def extra_state_attributes(self) -> dict | None:
        ev = self.coordinator.data.latest if self.coordinator.data else None
        if not ev:
            return None
        attrs: dict = {
            "event_type": ev.event_type,
            "event_time": ev.dev_time,
            "event_id": ev.message_id,
        }
        if self._cached_clip_path:
            attrs["clip_file_path"] = self._cached_clip_path
            attrs.update(self._cached_clip_meta)
        return attrs

    async def async_camera_image(
        self, width: int | None = None, height: int | None = None,
    ) -> bytes | None:
        data = self.coordinator.data
        if not data or not data.latest:
            return None
        ev = data.latest
        if ev.unique_key == self._cached_for_key and self._cached_jpeg:
            return self._cached_jpeg
        async with self._clip_lock:
            if ev.unique_key == self._cached_for_key and self._cached_jpeg:
                return self._cached_jpeg
            try:
                result = await self.hass.async_add_executor_job(
                    self._download_and_snapshot, ev.dev_time,
                )
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("last-clip fetch failed for %s: %s",
                                 ev.unique_key, err)
                return self._cached_jpeg
            if result:
                self._cached_jpeg = result.get("jpeg")
                self._cached_clip_path = result.get("clip_path")
                self._cached_clip_meta = result.get("meta", {})
                self._cached_for_key = ev.unique_key
            return self._cached_jpeg

    def _download_and_snapshot(self, event_unix_ts: int) -> dict | None:
        """Blocking: find the recording matching ``event_unix_ts``,
        download it, extract first frame as JPEG.  Returns a dict with
        ``jpeg``, ``clip_path``, ``meta`` or None on failure."""
        from ._vendor_lib.cloud_p2p import PlaybackSession
        import os as _os
        import subprocess as _sp

        # Pick a cache dir; prefer HA config www so the user can link
        clip_dir = "/config/www/eseecloud_clips"
        try:
            _os.makedirs(clip_dir, exist_ok=True)
        except OSError:
            clip_dir = "/tmp"

        clip_path = _os.path.join(
            clip_dir, f"{self._eseeid}_last_motion.mp4",
        )

        day_start = event_unix_ts - (event_unix_ts % 86400)
        day_end = day_start + 86400 - 1

        with PlaybackSession(
            eseeid=self._eseeid,
            serial_id=self._device.serial_id,
            device_password=self._device.device_password,
        ) as p:
            recs = p.list_recordings(day_start, day_end)
            if not recs:
                _LOGGER.info("last-clip: no recordings for day")
                return None
            # Find record closest to the alarm time (within ±120s to be
            # tolerant of camera/server clock skew and buffer delay)
            target = None
            best_dist = 10**9
            for r in recs:
                dist = abs(r.start_time - event_unix_ts)
                if dist < best_dist and dist <= 120:
                    best_dist = dist
                    target = r
            if target is None:
                _LOGGER.info("last-clip: no recording within 120s of %d",
                              event_unix_ts)
                return None
            meta = p.download_clip(target, clip_path)

        # Extract the first frame as JPEG
        try:
            r = _sp.run([
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-i", clip_path,
                "-frames:v", "1",
                "-f", "image2pipe", "-vcodec", "mjpeg", "-q:v", "4",
                "pipe:1",
            ], capture_output=True, timeout=10)
            jpeg = r.stdout if r.returncode == 0 else None
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("last-clip: jpeg extract failed: %s", err)
            jpeg = None

        return {
            "jpeg": jpeg,
            "clip_path": clip_path,
            "meta": meta,
        }

    @callback
    def _handle_coordinator_update(self) -> None:
        new_latest = (
            self.coordinator.data.latest if self.coordinator.data else None
        )
        if new_latest and new_latest.unique_key != self._cached_for_key:
            self._cached_jpeg = None
        super()._handle_coordinator_update()


# ---------------------------------------------------------------------------
# Live cloud-P2P camera
# ---------------------------------------------------------------------------

class EseeCloudLiveCamera(Camera):
    """Live cloud-P2P camera at a given quality (HD / SD).

    * ``async_camera_image`` opens a stream, grabs the first I-frame and
      transcodes it to JPEG with ffmpeg.  This may take 1-3 seconds.
    * ``stream_source`` returns the URL of an internal MPEG-TS bridge that
      streams live video to HA's ``stream`` component on demand.  The
      bridge spawns on first request and persists while the entity is in
      use; HA can reconnect any number of times without respawning the
      P2P relay.

    Two of these entities are created per device, one for the main stream
    (HD, ``stream_type=0``) and one for the sub stream (SD,
    ``stream_type=1``).  The P2P relay supports both in parallel, so
    opening HD does not prevent SD from working (and vice-versa).
    """

    _attr_has_entity_name = True
    _attr_supported_features = CameraEntityFeature.STREAM

    def __init__(
        self, device, entry: ConfigEntry, *,
        stream_type: int = 0,
        quality_label: str = "Live",
        unique_suffix: str = "live",
    ) -> None:
        Camera.__init__(self)
        self._device = device
        self._eseeid = str(device.eseeid)
        self._serial_id = device.serial_id
        self._device_password = device.device_password
        self._device_name = entry.data.get(CONF_DEVICE_NAME, self._eseeid)
        self._stream_type = stream_type
        self._attr_name = quality_label
        self._attr_unique_id = f"{self._eseeid}_{unique_suffix}"

        self._bridge: Optional[_LiveTsBridge] = None
        self._bridge_lock = asyncio.Lock()
        self._snapshot_lock = asyncio.Lock()
        self._cached_snapshot: Optional[bytes] = None
        self._cached_snapshot_at: float = 0.0

    @property
    def device_info(self) -> DeviceInfo:
        return DeviceInfo(
            identifiers={(DOMAIN, self._eseeid)},
            name=self._device_name,
            manufacturer="EseeCloud",
            model="Cloud camera",
        )

    # --------------------- snapshot ---------------------
    async def async_camera_image(
        self, width: int | None = None, height: int | None = None
    ) -> bytes | None:
        # Cache snapshots for 10 seconds to avoid hammering the P2P relay.
        now = time.monotonic()
        if self._cached_snapshot is not None and now - self._cached_snapshot_at < 10:
            return self._cached_snapshot

        async with self._snapshot_lock:
            # Re-check inside the lock in case another request filled it.
            if self._cached_snapshot is not None and \
                    time.monotonic() - self._cached_snapshot_at < 10:
                return self._cached_snapshot
            try:
                img = await self.hass.async_add_executor_job(self._fetch_snapshot)
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("Live snapshot failed: %s", err)
                return None
            if img:
                self._cached_snapshot = img
                self._cached_snapshot_at = time.monotonic()
            return img

    def _fetch_snapshot(self) -> bytes | None:
        """Blocking: open a short-lived P2P stream, grab the first I-frame
        and transcode to JPEG via ffmpeg."""
        bitstream = bytearray()
        codec = "H264"
        try:
            with CloudLiveStream(
                eseeid=self._eseeid,
                serial_id=self._serial_id,
                device_password=self._device_password,
            ) as stream:
                stream.open(channel=0, stream_type=self._stream_type)
                got_key = False
                for frame in stream.frames(max_frames=20, idle_timeout=8.0):
                    if frame.codec not in ("H264", "H265"):
                        continue
                    codec = frame.codec
                    # Only start accumulating from the first key frame so that
                    # ffmpeg sees a decodable stream.
                    if not got_key:
                        if frame.frame_type != 1:
                            continue
                        got_key = True
                    bitstream.extend(frame.data)
                    # Two frames is usually enough for a clean snapshot.
                    if got_key and len(bitstream) > 5000:
                        break
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Snapshot: stream open failed: %s", err)
            return None

        if not bitstream:
            return None

        return _decode_first_frame_to_jpeg(bytes(bitstream), codec=codec)

    # --------------------- live stream ---------------------
    async def stream_source(self) -> str | None:
        """Return the URL of a locally-listening MPEG-TS server that bridges
        the P2P stream.

        The bridge owns a persistent TCP listener on 127.0.0.1 and pumps
        MPEG-TS from ffmpeg's stdout to every accepted client.  HA may
        reconnect to it as many times as it wants during a session (HLS
        segmentation, keep-alive timeouts) without us respawning the P2P
        relay or ffmpeg process.

        The bridge is rebuilt only when the underlying pipeline has
        actually died (P2P stream failure, ffmpeg crash, etc.).
        """
        quality = "HD" if self._stream_type == 0 else "SD"
        async with self._bridge_lock:
            if self._bridge is not None and self._bridge.listener_is_up():
                return self._bridge.url
            if self._bridge is not None:
                _LOGGER.info("live bridge [%s]: tearing down dead bridge",
                              quality)
                await self.hass.async_add_executor_job(self._bridge.stop)
            self._bridge = _LiveTsBridge(
                hass=self.hass,
                eseeid=self._eseeid,
                serial_id=self._serial_id,
                device_password=self._device_password,
                stream_type=self._stream_type,
            )
            ok = await self.hass.async_add_executor_job(self._bridge.start)
            if not ok:
                _LOGGER.warning("live bridge [%s] failed to start", quality)
                self._bridge = None
                return None
            return self._bridge.url


# ---------------------------------------------------------------------------
# Bridge: Python owns the TCP listener, ffmpeg writes MPEG-TS to stdout.
# ---------------------------------------------------------------------------

class _LiveTsBridge:
    """Live MPEG-TS bridge for HA's stream component.

    Architecture::

        P2P WS ─┐
                ▼
           [feeder]  → ffmpeg(stdin) ─ ffmpeg → ffmpeg(stdout)
                                                      │
                                                      ▼
                                              [stdout pump] ──┐
                                                              │
                                   ┌──────────────────────────┘
                                   ▼
                              TCP listener (Python-owned) ─ accept() ─▶ HA

    We own the TCP listener so:

    * HA can connect/reconnect multiple times during a session (restarting
      HLS segmentation, keep-alive timeouts, etc.) without us having to
      respawn the P2P relay + ffmpeg pipeline.
    * We can pre-buffer the most recent MPEG-TS bytes and send them
      instantly on each new client connection, eliminating the "connected
      but nothing received" race that killed ``-listen 1``.
    * ffmpeg 8.x's MPEG-TS-to-TCP behaviour is irrelevant; we only use
      ffmpeg's stdout, which is well-exercised.
    """

    # Rolling TS buffer kept so new client connections get an instant burst.
    # ~0.5 s of H.265 at 14 fps is ~250-500 KB with keyframes.
    _REPLAY_BYTES = 256 * 1024

    def __init__(self, hass: HomeAssistant, *, eseeid: str,
                 serial_id: str, device_password: str,
                 stream_type: int = 0) -> None:
        self.hass = hass
        self.eseeid = eseeid
        self.serial_id = serial_id
        self.device_password = device_password
        self.stream_type = stream_type
        # Human-readable tag used in log lines so HD vs SD bridges can be
        # told apart at a glance.
        self._quality_tag = "HD" if stream_type == 0 else "SD"
        self._stop = threading.Event()
        self._ready = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._proc = None
        self._port: Optional[int] = None
        self._listen_sock: Optional[socket.socket] = None

        # Clients: list of (sock, write_queue, lock) — one entry per active HA
        # connection.  The ffmpeg-stdout pump broadcasts to all of them.
        self._clients_lock = threading.Lock()
        self._clients: list[_BridgeClient] = []

        # Rolling TS replay buffer (bytes).  Protected by _buffer_lock.
        self._buffer_lock = threading.Lock()
        self._buffer = bytearray()

    @property
    def url(self) -> str:
        if self._port is None:
            raise RuntimeError("bridge not started")
        return f"tcp://127.0.0.1:{self._port}"

    @property
    def alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive() \
                and not self._stop.is_set()

    def listener_is_up(self) -> bool:
        """True iff our TCP listener socket is still accepting."""
        return (self.alive
                and self._listen_sock is not None
                and self._ready.is_set())

    def start(self, *, ready_timeout: float = 25.0) -> bool:
        """Spawn the pipeline and return once the TCP listener is accepting
        AND ffmpeg has produced the first MPEG-TS bytes."""
        if self.alive and self._ready.is_set():
            return True

        # Bind our listener socket upfront so .url is valid immediately and
        # HA's first connect() never races with a port-not-yet-listening.
        self._listen_sock = socket.socket()
        self._listen_sock.setsockopt(socket.SOL_SOCKET,
                                       socket.SO_REUSEADDR, 1)
        self._listen_sock.bind(("127.0.0.1", 0))
        self._port = self._listen_sock.getsockname()[1]
        self._listen_sock.listen(4)
        self._listen_sock.settimeout(1.0)
        _LOGGER.info("live bridge [%s]: python listener on 127.0.0.1:%d",
                      self._quality_tag, self._port)

        self._stop.clear()
        self._ready.clear()
        self._thread = threading.Thread(
            target=self._run, name=f"esee-live-{self.eseeid}", daemon=True,
        )
        self._thread.start()

        if not self._ready.wait(timeout=ready_timeout):
            _LOGGER.warning("live bridge [%s]: pipeline not ready in %.1fs",
                             self._quality_tag, ready_timeout)
            self.stop()
            return False
        return True

    def stop(self) -> None:
        self._stop.set()
        if self._proc is not None:
            try: self._proc.terminate()
            except Exception: pass
        if self._listen_sock is not None:
            try: self._listen_sock.close()
            except Exception: pass
        with self._clients_lock:
            for c in self._clients:
                try: c.sock.close()
                except Exception: pass
            self._clients.clear()

    # ------------------------------------------------------------------
    # Main pipeline thread
    # ------------------------------------------------------------------
    def _run(self) -> None:
        import subprocess

        prebuf = bytearray()
        prebuf_lock = threading.Lock()
        got_key = threading.Event()
        ready_to_spawn = threading.Event()
        # ~0.85 s at 14 fps; just enough for ffmpeg to establish stream
        # parameters before we start pumping output.
        PREBUF_MIN_FRAMES = 12
        proc = None
        stream = None

        def _feed_loop() -> None:
            nonlocal proc
            frames_seen = 0
            try:
                for frame in stream.frames(idle_timeout=15.0):
                    if self._stop.is_set():
                        break
                    if frame.codec not in ("H264", "H265"):
                        continue
                    if not got_key.is_set():
                        if frame.frame_type != 1:
                            continue
                        with prebuf_lock:
                            prebuf.extend(frame.data)
                        got_key.set()
                        frames_seen = 1
                        continue
                    if proc is None:
                        with prebuf_lock:
                            prebuf.extend(frame.data)
                        frames_seen += 1
                        if frames_seen >= PREBUF_MIN_FRAMES:
                            ready_to_spawn.set()
                        continue
                    if proc.stdin is not None:
                        try:
                            proc.stdin.write(frame.data)
                            proc.stdin.flush()
                        except (BrokenPipeError, OSError):
                            _LOGGER.info(
                                "live feeder: ffmpeg stdin closed, exiting",
                            )
                            break
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("live feeder error: %s", err)

        # 1. Open P2P stream at the configured quality
        try:
            stream = CloudLiveStream(
                eseeid=self.eseeid, serial_id=self.serial_id,
                device_password=self.device_password,
            )
            stream.open(channel=0, stream_type=self.stream_type)
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("live bridge [%s] open failed: %s",
                             self._quality_tag, err)
            return

        feeder = threading.Thread(target=_feed_loop,
                                   name=f"esee-feeder-{self.eseeid}",
                                   daemon=True)
        feeder.start()

        # 2. Wait for first keyframe
        if not got_key.wait(timeout=15.0):
            _LOGGER.warning("live bridge [%s]: no keyframe in 15s, aborting", self._quality_tag)
            self._stop.set()
            try: stream.close()
            except Exception: pass
            return
        ready_to_spawn.wait(timeout=5.0)
        _LOGGER.info("live bridge [%s]: prebuf ready (%d bytes), spawning ffmpeg",
                      self._quality_tag, len(prebuf))

        # 3. Spawn ffmpeg writing MPEG-TS to STDOUT (not TCP).
        #
        # ffmpeg 8.x requires explicit timestamps on the input: without
        # ``-use_wallclock_as_timestamps 1`` + ``-r 14`` it errors with
        # "first pts and dts value must be set" for the mpegts muxer.
        self._proc = subprocess.Popen(
            [
                "ffmpeg", "-hide_banner", "-loglevel", "warning",
                "-fflags", "+nobuffer+discardcorrupt+genpts",
                "-flags", "low_delay",
                "-use_wallclock_as_timestamps", "1",
                "-r", "14",
                "-f", "hevc", "-i", "pipe:0",
                "-c:v", "copy", "-an",
                "-flush_packets", "1",
                "-f", "mpegts",
                "pipe:1",
            ],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, bufsize=0,
        )
        proc = self._proc

        # 4. Drain ffmpeg stderr (prevents pipe-buffer deadlock)
        def _stderr_drain() -> None:
            try:
                for raw in iter(proc.stderr.readline, b""):
                    line = raw.decode("utf-8", "replace").rstrip()
                    if not line:
                        continue
                    low = line.lower()
                    if "error" in low or "invalid" in low or "fail" in low:
                        _LOGGER.warning("ffmpeg: %s", line)
                    else:
                        _LOGGER.debug("ffmpeg: %s", line)
            except Exception:
                pass
        threading.Thread(target=_stderr_drain,
                          name=f"esee-ffmpeg-stderr-{self.eseeid}",
                          daemon=True).start()

        # 5. Prime ffmpeg stdin with prebuffered frames
        with prebuf_lock:
            prebuf_snapshot = bytes(prebuf)
            prebuf.clear()
        try:
            proc.stdin.write(prebuf_snapshot)
            proc.stdin.flush()
            _LOGGER.info("live bridge [%s]: primed ffmpeg stdin with %d bytes",
                          self._quality_tag, len(prebuf_snapshot))
        except (BrokenPipeError, OSError) as err:
            _LOGGER.warning("live bridge [%s]: failed to prime ffmpeg: %s", self._quality_tag, err)
            self._stop.set()
            return

        # 6. Start stdout pump and accept thread BEFORE marking ready.
        pump_thread = threading.Thread(
            target=self._stdout_pump, args=(proc,),
            name=f"esee-ts-pump-{self.eseeid}", daemon=True,
        )
        pump_thread.start()

        accept_thread = threading.Thread(
            target=self._accept_loop,
            name=f"esee-ts-accept-{self.eseeid}", daemon=True,
        )
        accept_thread.start()

        # 7. Wait until the stdout pump has filled the replay buffer with at
        # least one PAT/PMT packet pair so the first client that connects
        # gets a demuxable TS right away.
        warmup_deadline = time.monotonic() + 5.0
        while time.monotonic() < warmup_deadline:
            if self._stop.is_set():
                break
            with self._buffer_lock:
                if len(self._buffer) >= 2 * 188:  # ≥ 2 TS packets
                    break
            time.sleep(0.05)

        self._ready.set()
        _LOGGER.info("live bridge [%s]: ready on :%d (replay buf=%d bytes)",
                      self._quality_tag, self._port,
                      self._buffer and len(self._buffer) or 0)

        # 8. Wait for feeder or stop
        feeder.join()
        _LOGGER.info("live bridge [%s]: feeder done (proc.poll=%s)", self._quality_tag, proc.poll())

        self._stop.set()
        try: proc.stdin.close()
        except Exception: pass
        try: proc.terminate()
        except Exception: pass
        try: stream.close()
        except Exception: pass
        _LOGGER.info("live bridge [%s]: stopped", self._quality_tag)

    # ------------------------------------------------------------------
    # stdout pump: read MPEG-TS bytes from ffmpeg, broadcast to clients
    # ------------------------------------------------------------------
    def _stdout_pump(self, proc) -> None:
        try:
            while not self._stop.is_set():
                chunk = proc.stdout.read(4096)
                if not chunk:
                    break
                # Append to rolling replay buffer, capped at _REPLAY_BYTES
                with self._buffer_lock:
                    self._buffer.extend(chunk)
                    if len(self._buffer) > self._REPLAY_BYTES:
                        # Drop from head.  MPEG-TS packets are 188B; align
                        # the drop so clients always see packet boundaries.
                        overflow = len(self._buffer) - self._REPLAY_BYTES
                        overflow = ((overflow + 187) // 188) * 188
                        del self._buffer[:overflow]
                # Broadcast to connected clients
                dead: list[_BridgeClient] = []
                with self._clients_lock:
                    clients = list(self._clients)
                for c in clients:
                    try:
                        c.sock.sendall(chunk)
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        dead.append(c)
                if dead:
                    with self._clients_lock:
                        for c in dead:
                            if c in self._clients:
                                self._clients.remove(c)
                            try: c.sock.close()
                            except Exception: pass
                    _LOGGER.info(
                        "live bridge [%s]: %d client(s) disconnected, %d remain",
                        self._quality_tag, len(dead), len(self._clients),
                    )
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("live bridge [%s]: stdout pump error: %s", self._quality_tag, err)
        finally:
            self._stop.set()
            _LOGGER.info("live bridge [%s]: stdout pump done", self._quality_tag)

    # ------------------------------------------------------------------
    # accept loop: receive HA TCP connections, send replay buffer, register
    # ------------------------------------------------------------------
    def _accept_loop(self) -> None:
        srv = self._listen_sock
        if srv is None:
            return
        while not self._stop.is_set():
            try:
                client_sock, addr = srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                client_sock.setsockopt(socket.IPPROTO_TCP,
                                        socket.TCP_NODELAY, 1)
                client_sock.settimeout(5.0)
            except Exception:
                pass
            # Send replay buffer first so HA gets instant data
            with self._buffer_lock:
                replay = bytes(self._buffer)
            try:
                if replay:
                    client_sock.sendall(replay)
            except (BrokenPipeError, ConnectionResetError, OSError) as err:
                _LOGGER.info("live bridge [%s]: client dropped during replay: %s",
                              self._quality_tag, err)
                try: client_sock.close()
                except Exception: pass
                continue
            c = _BridgeClient(sock=client_sock, addr=addr)
            with self._clients_lock:
                self._clients.append(c)
            _LOGGER.info(
                "live bridge [%s]: client %s connected, sent %d bytes replay, "
                "%d client(s) total",
                self._quality_tag, addr, len(replay), len(self._clients),
            )
        _LOGGER.info("live bridge [%s]: accept loop done", self._quality_tag)


# Lightweight holder; keeps the per-client sock + any state we add later
# (metrics, back-pressure, etc.).
class _BridgeClient:
    __slots__ = ("sock", "addr")
    def __init__(self, sock: socket.socket, addr) -> None:
        self.sock = sock
        self.addr = addr


# ---------------------------------------------------------------------------
# JPEG snapshot helper
# ---------------------------------------------------------------------------

def _decode_first_frame_to_jpeg(bitstream: bytes, *, codec: str = "H264") -> bytes | None:
    """Pipe ``bitstream`` into ffmpeg and get back a single JPEG frame."""
    import subprocess

    codec_flag = "hevc" if codec == "H265" else "h264"
    try:
        proc = subprocess.Popen(
            [
                "ffmpeg", "-hide_banner", "-loglevel", "error",
                "-f", codec_flag, "-i", "pipe:0",
                "-frames:v", "1",
                "-f", "image2pipe", "-vcodec", "mjpeg", "-q:v", "4",
                "pipe:1",
            ],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
    except FileNotFoundError:
        _LOGGER.warning("ffmpeg not found - snapshots unavailable")
        return None

    try:
        stdout, stderr = proc.communicate(bitstream, timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
        _LOGGER.warning("ffmpeg timed out on snapshot decode")
        return None

    if proc.returncode != 0:
        _LOGGER.debug("ffmpeg stderr: %s", stderr.decode("utf-8", "replace")[:500])
    if not stdout:
        return None
    return stdout
