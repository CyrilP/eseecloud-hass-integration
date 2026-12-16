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
        entities.append(EseeCloudLiveCamera(device, entry))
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
# Live cloud-P2P camera
# ---------------------------------------------------------------------------

class EseeCloudLiveCamera(Camera):
    """Live cloud-P2P camera.

    * ``async_camera_image`` opens a stream, grabs the first I-frame and
      transcodes it to JPEG with ffmpeg.  This may take 1-3 seconds.
    * ``stream_source`` returns the URL of an internal MPEG-TS bridge that
      streams live video to HA's ``stream`` component on demand.  The
      bridge spawns on first request and auto-tears down after inactivity.
    """

    _attr_has_entity_name = True
    _attr_name = "Live"
    _attr_supported_features = CameraEntityFeature.STREAM

    def __init__(self, device, entry: ConfigEntry) -> None:
        Camera.__init__(self)
        self._device = device
        self._eseeid = str(device.eseeid)
        self._serial_id = device.serial_id
        self._device_password = device.device_password
        self._device_name = entry.data.get(CONF_DEVICE_NAME, self._eseeid)
        self._attr_unique_id = f"{self._eseeid}_live"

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
                stream.open(channel=0, stream_type=1)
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
        the P2P stream.  Spawns on first call and blocks until the ffmpeg
        TCP listener is actually bound, so HA's stream worker never sees a
        connection-refused.

        If a previous bridge is still alive but its listener has died
        (ffmpeg crashed, P2P stream ended, listener accepted-and-closed),
        tear it down and build a fresh one.
        """
        async with self._bridge_lock:
            # Reuse only if the bridge is both alive AND its TCP listener is
            # still accepting (the "accept-then-close" MPEG-TS listener dies
            # after HA disconnects even once).
            reusable = (
                self._bridge is not None
                and self._bridge.alive
                and await self.hass.async_add_executor_job(
                    self._bridge.listener_is_up
                )
            )
            if not reusable:
                if self._bridge is not None:
                    _LOGGER.info("live bridge: tearing down stale bridge")
                    await self.hass.async_add_executor_job(self._bridge.stop)
                self._bridge = _LiveTsBridge(
                    hass=self.hass,
                    eseeid=self._eseeid,
                    serial_id=self._serial_id,
                    device_password=self._device_password,
                )
                ok = await self.hass.async_add_executor_job(self._bridge.start)
                if not ok:
                    _LOGGER.warning("live bridge failed to start")
                    self._bridge = None
                    return None
            return self._bridge.url


# ---------------------------------------------------------------------------
# Bridge: ffmpeg listens on TCP, HA connects to it directly.
# ---------------------------------------------------------------------------

class _LiveTsBridge:
    """Spawns ffmpeg with ``tcp://127.0.0.1:<port>?listen=1`` as its output.

    HA's stream worker gets the same URL (with ``?listen=0``, i.e. connect).
    ffmpeg listens, HA connects — MPEG-TS flows straight from ffmpeg to HA
    with no proxy work on our side.

    We feed Annex-B H.265 frames into ffmpeg's stdin from the P2P stream.
    """

    def __init__(self, hass: HomeAssistant, *, eseeid: str,
                 serial_id: str, device_password: str) -> None:
        self.hass = hass
        self.eseeid = eseeid
        self.serial_id = serial_id
        self.device_password = device_password
        self._stop = threading.Event()
        self._listener_ready = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._proc = None
        self._port: Optional[int] = None

    @property
    def url(self) -> str:
        if self._port is None:
            raise RuntimeError("bridge not started")
        # HA's stream worker (pyav/ffmpeg) connects to this TCP endpoint.
        # No ``?listen=0`` suffix: that's not a standard libav option and
        # some ffmpeg versions parse it as part of the hostname.
        return f"tcp://127.0.0.1:{self._port}"

    @property
    def alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self, *, ready_timeout: float = 20.0) -> bool:
        """Spawn the background pipeline.

        Blocks until ffmpeg has bound its MPEG-TS TCP listener (or the
        timeout expires).  Returns True on success, False on failure.
        """
        if self.alive and self._listener_ready.is_set():
            return True
        # Reserve a port by briefly binding, then hand the port number to
        # ffmpeg which will re-open its own listener on it.  There's a tiny
        # race if something else grabs the port between our close() and
        # ffmpeg's bind(), but on a loopback-only HA host that's negligible.
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        self._port = s.getsockname()[1]
        s.close()
        _LOGGER.info("live bridge: ffmpeg will listen on 127.0.0.1:%d",
                      self._port)

        self._stop.clear()
        self._listener_ready.clear()
        self._thread = threading.Thread(
            target=self._run, name=f"esee-live-{self.eseeid}", daemon=True,
        )
        self._thread.start()

        # Wait until the TCP listener is actually bound before returning
        if not self._wait_for_port(timeout=ready_timeout):
            _LOGGER.warning("live bridge: ffmpeg did not bind port %d in %.1fs",
                             self._port, ready_timeout)
            self.stop()
            return False
        return True

    def _wait_for_port(self, *, timeout: float) -> bool:
        """Wait for the internal `_listener_ready` event, set by _run()
        after it has fed enough data into ffmpeg to force it to bind the
        output TCP listener."""
        return self._listener_ready.wait(timeout=timeout)

    def _wait_for_bind(self, *, timeout: float) -> bool:
        """Poll until the port is listening.

        Primary check: try to bind the port ourselves — if it fails with
        EADDRINUSE, ffmpeg has it and is listening.  Non-destructive
        (doesn't consume ffmpeg's accept queue slot).  Falls back to
        /proc/net/tcp if available.
        """
        if self._port is None:
            return False
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self._stop.is_set():
                return False

            # Primary: try to re-bind the port.  EADDRINUSE / "address in use"
            # means ffmpeg grabbed it = listener is up.
            probe = socket.socket()
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 0)
            try:
                probe.bind(("127.0.0.1", self._port))
            except OSError as exc:
                probe.close()
                if exc.errno in (98, 48):  # EADDRINUSE (Linux=98, BSD/macOS=48)
                    return True
                # Other error — try /proc path as fallback
            else:
                # We just bound it, so ffmpeg hasn't yet
                probe.close()

            # Secondary: /proc/net/tcp (Linux only, usually readable)
            port_hex = f"{self._port:04X}"
            try:
                with open("/proc/net/tcp", "r") as f:
                    for line in f:
                        parts = line.split()
                        if len(parts) >= 4 and parts[3] == "0A" \
                                and parts[1].endswith(":" + port_hex):
                            return True
            except Exception:
                pass
            time.sleep(0.15)
        return False

    def stop(self) -> None:
        self._stop.set()
        if self._proc is not None:
            try: self._proc.terminate()
            except Exception: pass

    def listener_is_up(self) -> bool:
        """True iff ffmpeg is still LISTENing on our port (not yet accepted,
        or re-listening).  MPEG-TS over ``-listen 1`` only accepts a *single*
        client, so after HA has already connected once, this will return
        False and the bridge needs a rebuild.

        Non-destructive: checks ``/proc/net/tcp`` for socket state
        ``0A`` (TCP_LISTEN) on our port, which does not consume the single
        accept slot that ``-listen 1`` grants.
        """
        if self._port is None or self._proc is None:
            return False
        if self._proc.poll() is not None:
            return False
        port_hex = f"{self._port:04X}"
        try:
            with open("/proc/net/tcp", "r") as f:
                for line in f:
                    parts = line.split()
                    if len(parts) >= 4 and parts[3] == "0A" \
                            and parts[1].endswith(":" + port_hex):
                        return True
        except OSError:
            # /proc not readable (shouldn't happen in HA container).
            # Conservative: assume down so we rebuild.
            return False
        return False

    def _run(self) -> None:
        import subprocess

        # ffmpeg will only open its output after it has seen enough input to
        # parse at least one valid frame (otherwise it errors with "Output
        # file does not contain any stream").  So:
        #   1. open the P2P stream first,
        #   2. wait for the first keyframe (I-frame) + a bit more,
        #   3. THEN spawn ffmpeg and feed everything we have + what comes next.
        # This also nicely ensures the TCP listener is bound as fast as
        # possible after the first byte lands on stdin, which is what HA's
        # stream worker is waiting on.
        prebuf = bytearray()
        prebuf_lock = threading.Lock()
        got_key = threading.Event()
        ready_to_spawn = threading.Event()
        # Collect at least these many frames (one keyframe + N P-frames) before
        # spawning ffmpeg, so the first byte that reaches HA's stream worker
        # is a complete demuxable TS segment, not just a header.
        PREBUF_MIN_FRAMES = 12   # ~0.85 s at 14 fps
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
                    # Still prebuffering?
                    if proc is None:
                        with prebuf_lock:
                            prebuf.extend(frame.data)
                        frames_seen += 1
                        if frames_seen >= PREBUF_MIN_FRAMES:
                            ready_to_spawn.set()
                        continue
                    # ffmpeg is up — write directly to stdin
                    if proc.stdin is not None:
                        try:
                            proc.stdin.write(frame.data)
                            proc.stdin.flush()
                        except (BrokenPipeError, OSError):
                            _LOGGER.info(
                                "live feeder: ffmpeg stdin closed (HA "
                                "disconnected?), exiting",
                            )
                            break
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("live feeder error: %s", err)

        try:
            stream = CloudLiveStream(
                eseeid=self.eseeid, serial_id=self.serial_id,
                device_password=self.device_password,
            )
            stream.open(channel=0, stream_type=1)
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("live bridge open failed: %s", err)
            return

        feeder = threading.Thread(target=_feed_loop,
                                   name=f"esee-feeder-{self.eseeid}",
                                   daemon=True)
        feeder.start()

        # Wait up to 15s for the first keyframe to arrive
        if not got_key.wait(timeout=15.0):
            _LOGGER.warning("live bridge: no keyframe within 15s, aborting")
            self._stop.set()
            try: stream.close()
            except Exception: pass
            return

        # Wait for the prebuffer to accumulate enough P-frames so HA's stream
        # worker gets a demuxable MPEG-TS the moment it connects.  Capped so
        # we don't stall forever on a stalled stream.
        ready_to_spawn.wait(timeout=5.0)
        _LOGGER.info("live bridge: prebuf ready (%d bytes), spawning ffmpeg",
                      len(prebuf))

        # Now spawn ffmpeg — writing the prebuffered keyframe into stdin
        # before and after Popen ensures ffmpeg sees data immediately and
        # opens its output socket.
        # NOTE: ffmpeg 8.x (Lavf63+) refuses to mux MPEG-TS without PTS/DTS;
        # it fails with "first pts and dts value must be set".  Feeding
        # ``-r 14`` on the INPUT side makes libavformat synthesize timestamps
        # from the frame rate, which produces a clean monotonically-increasing
        # TS.  Keep ``-use_wallclock_as_timestamps 1`` as well as a belt-and-
        # braces for live frame arrival.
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
                "-listen", "1",
                "-f", "mpegts",
                f"tcp://127.0.0.1:{self._port}",
            ],
            stdin=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        proc = self._proc

        # CRITICAL: drain ffmpeg stderr in a background thread, otherwise its
        # ~64KB pipe buffer fills up and ffmpeg blocks writing to it, which
        # freezes the whole pipeline.  Log every line at DEBUG and surface
        # errors at WARNING so we actually see them.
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

        with prebuf_lock:
            prebuf_snapshot = bytes(prebuf)
            prebuf.clear()
        try:
            proc.stdin.write(prebuf_snapshot)
            proc.stdin.flush()
            _LOGGER.info("live bridge: primed ffmpeg stdin with %d bytes",
                          len(prebuf_snapshot))
        except (BrokenPipeError, OSError) as err:
            _LOGGER.warning("live bridge: failed to prime ffmpeg stdin: %s", err)

        # Wait for ffmpeg to bind its MPEG-TS TCP listener by polling
        # /proc/net/tcp.  Small spin is fine; ffmpeg typically binds within
        # a few hundred ms once stdin data is available.
        if not self._wait_for_bind(timeout=10.0):
            _LOGGER.warning("live bridge: ffmpeg did not bind TCP listener in 10s")
            if proc.poll() is not None:
                _LOGGER.warning("live bridge: ffmpeg exited early rc=%s",
                                proc.returncode)
            # don't set _listener_ready; start() will time out
        else:
            # Port is open, but ffmpeg hasn't necessarily produced any MPEG-TS
            # bytes yet (it may still be parsing input to establish mux rate /
            # PCR).  HA's stream worker connects instantly and expects data
            # immediately — if ffmpeg accepts the TCP connection but takes
            # 2+ seconds to send its first PAT/PMT, HA throws "Invalid data
            # found when processing input" and gives up.
            #
            # So after the listener is up, pump another ~2 s of input into
            # ffmpeg's stdin to make sure it's "warm" before we tell HA the
            # URL is ready.  The feeder thread is responsible for the pumping;
            # we just wait a short time.
            time.sleep(2.0)
            self._listener_ready.set()
            _LOGGER.info("live bridge: ffmpeg listener ready & warmed on :%d",
                          self._port)

        # Feeder thread continues writing new frames to proc.stdin now.
        # Wait until feeder exits or we're told to stop.
        feeder.join()
        _LOGGER.info("live bridge: feeder done (proc.poll=%s)", proc.poll())

        self._stop.set()
        try: proc.stdin.close()
        except Exception: pass
        try: proc.terminate()
        except Exception: pass
        try: stream.close()
        except Exception: pass
        _LOGGER.info("live bridge: stopped")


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
