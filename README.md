# EseeCloud Home Assistant Integration

Home Assistant integration for cameras and NVRs that use the
**EseeCloud / Juan Vision** cloud (the `IP Pro`, `VR Cam`, and various
white-labeled apps published by _Guangzhou Juan IOT Technology_).

Works entirely from the cloud — no port-forwarding, no LAN presence on the
camera network. Pure-Python implementation of the vendor's proprietary
P2PK / SOUP protocol stack (reverse-engineered, see
[`PROTOCOL.md`](./PROTOCOL.md) in this repo).

## Features

* **Live camera view, HD + SD** — two entities per device (`Live HD` and `Live SD`), matching the two qualities the EseeCloud app offers. Both qualities can be opened simultaneously by different dashboards.
  H.265 is piped through `ffmpeg` into an MPEG-TS bridge that HA's `stream` component consumes.
* **Live snapshots** (JPEG, grabbed from the P2P stream on demand, at the entity's quality).
* **Last-event snapshot** camera (thumbnail of the most recent cloud alarm).
* **Motion / humanoid / vehicle / pet / package event entities**
  from the cloud alarm feed.
* **Binary sensor** that flips `on` when a new motion alarm arrives.
* **Diagnostic sensor** for the newest event metadata.
* **PTZ control** (pan / tilt / zoom / presets) for camera models that
  support it — exposed as button entities and the `eseecloud.ptz_move`
  service.  PTZ entities only appear when the device reports PTZ support
  on first setup.
* **SD-card playback** — read motion-triggered recordings stored on the
  camera's SD card:
  * `Last motion clip` camera entity that auto-downloads the clip for
    the newest motion event and exposes its MP4 path as an attribute.
  * `eseecloud.list_recordings` service — enumerate clips for any day.
  * `eseecloud.download_clip` service — save a specific clip as an MP4.

Tested on a Juan Vision B4-Q-AP (firmware 4.2.52) H.265 WiFi camera.

## Requirements

* Home Assistant 2024.1 or newer.
* `ffmpeg` available on the HA host (bundled in HA OS and HA Container).
* An active EseeCloud / IP Pro account with at least one camera paired to it.
* Outbound HTTPS to `*.dvr163.com`, `47.74.237.147`, and a regional NGW IP
  (allocated per-serial — see [Networking](#networking) below).

## Installation

### HACS (recommended)

1. HACS → Integrations → ⋯ → Custom repositories
2. Add `https://github.com/CyrilP/eseecloud-hass-integration` as an
   **Integration**.
3. Install the "EseeCloud" entry that appears.
4. Restart Home Assistant.
5. Settings → Devices & services → Add Integration → "EseeCloud".

### Manual

Copy `custom_components/eseecloud/` into your Home Assistant
`/config/custom_components/` directory and restart HA.

## Configuration

The config flow asks for:

1. Your EseeCloud / IP Pro **account email + password**.
2. Which camera to add (picked from the list returned by the cloud API).

Each camera becomes its own HA device with:

* `camera.<name>_live` — live cloud P2P stream
* `camera.<name>_last_event_snapshot` — last-alarm thumbnail
* `binary_sensor.<name>_motion` — on when a new alarm arrives
* `event.<name>_alarm` — every raw alarm event
* `sensor.<name>_last_event` — diagnostic sensor with full event metadata

## Networking

The integration uses three outbound TCP flows from the HA host:

| Host | Port | Purpose |
|---|---|---|
| `aa-openapi.dvr163.com` / regional API hosts | 443 | REST (login, device list, alarm history, OSS snapshots) |
| `47.74.237.147` (`returnRegion.php`) + regional NGW IP | 80 | Signaling endpoint discovery |
| `<regional>.kp2p.dvr163.com` | 19000 / 19999 | Signaling and media WebSockets |

If your HA is in a container with restricted outbound access, make sure
all three can reach the public internet; the P2P WebSockets are the most
sensitive to NAT traversal issues.

## Known limitations

* **Video codec**: H.265 only in v2.1.  H.264 cameras will fail at the
  `-f hevc` flag in ffmpeg; drop an issue if you have one and want
  auto-detection.
* **Audio**: dropped in the live stream (video-only MPEG-TS).
* **PTZ / two-way talk**: not implemented yet, protocol is documented though.
* **Multiple cameras per NVR**: the integration adds each as a separate
  config entry; pick different channels in the setup flow.

## Credits

Full protocol reversing notes are in [`PROTOCOL.md`](./PROTOCOL.md)
(~1200 lines).  Highlights:

* P2PK login signature: `md5(eseeid + device_password + "JAE&.^F12")`
  (constant from `com.juanvision.bussiness.utils.DeviceTool`).
* Verify token: AES-128-ECB with key `ff9a1234c2aa553db45c83d2a9ff074f`,
  plaintext `<ts>&<user>&<password>&`.
* Stream open: P2PK `cmd=30`, body `(channel, stream_type, action=2)`.

The reverse engineering required defeating two anti-tamper layers in the
vendor Android APK (one Java `CheckSimulator` → `System.exit(0)`, one
native `libmsaoaidsec.so` self-decrypting `_exit`) to attach Frida and
hook the password-derivation function.

## License

MIT — see `LICENSE`.
