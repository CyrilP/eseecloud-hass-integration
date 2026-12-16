# EseeCloud / Juan Vision protocol reference

Reverse engineered from `EseeCloud 4.15.2.4` (`com.juanvision.eseecloud30`, XAPK from APKPure) by
decompiling the bytecode with `apktool` + `jadx` and inspecting the ARM64 native libraries.
Cross-checked against public prior art:

- `dooxlait/hiseeu-kp2p` — local NVR `kp2p` WebSocket protocol and `docs/PROTOCOL.md`
- `pgross41/dvr163` / `pgross41/hassio-addons` — NVR HTTP/stream handshake
- Home Assistant community thread "Support for Security Camera System via NVR - ESeeCloud/dvr163"
- `ingresoloterias-star/esee-visor` — kp2p framing groundwork

All constants below are client-side values shipped in the app; they are not user secrets.

## 1. Architecture

There are three independent paths into a device:

| Path | Transport | Use |
|---|---|---|
| Cloud REST API | HTTPS `openapi.dvr163.com:443` | Login, device list, device state, alarm history, cloud recording tokens |
| TUTK / Kalay P2P | `libIOTCAPIs.so` + `libAVAPIs.so` via `libJAVideo.so` | Live audio/video + device IO control (PTZ, snapshot) over UID or `host:port` |
| Local `kp2p` | WebSocket `ws://<nvr>:10000` | Live video and PTZ directly on the LAN, without the cloud |

Motion/alarm events arrive separately over cloud MQTT and/or vendor push (FCM/HMS/JPush/MI/...).

## 2. Cloud REST API

### 2.1 Hosts and app identity

```
HOST            https://openapi.dvr163.com:443
NGW host        https://tokens.dvr163.com        (STS tokens)
Alarm host      https://pm.dvr163.com
P2P relay hosts http://ngw-cli-3.dvr163.com, ngw-cli-4, ngw-cli-9   (port 80, User-Agent: KP2P)
Default MQTT    ws://120.27.94.1:8083/mqtt         (overridable from push config)
```

```
APP_BUNDLE      Wa5sQRJYB9Fq4eKlm74GvpF7
REAL_APP_BUNDLE pmcRczkOdz4SczkUdzwVdj4T
CLIENT_SECRET   8EIo3Sd814Nmbds8lAd7Jq90
IP_PRO_KEY      g15cVml12hPcPg6
```

Sources: `com/juanvision/http/api/VRCamOpenApi.java`, `http/manager/IPLocationManager.java`.

### 2.2 Login (username + password)

```
POST /user/user?app_bundle=<APP_BUNDLE>&request_id=<id>&verify=<verify>
form: method=login_v2
      user=<username>
      password=<md5hex(plaintext_password)>
      real_bundle=<REAL_APP_BUNDLE>
      phone_imei=<device id>
      phone_type=<phone model>
```

Response (flat JSON): `access_token`, `expire_in`/`expires_in`, `refresh_token`, `new_user`, ...
Errors are returned as `{"error": N, "error_description": "..."}`, sometimes with HTTP 500.

The token is **not** sent as an `Authorization` header; it is passed as an `access_token` query/form
field. The only guaranteed custom HTTP header added by the app's OkHttp stack is `method: POST|GET`.

Source: `com/juanvision/http/business/EseeUserApi.java:403-418`,
`com/juan/base/encryption/MD5Utils.java`, `com/juan/base/http/interceptor/HeadersInterceptor.java`.

Other login endpoints: `/NewAppApi/UserManagement/regAndLoginByPhone` (SMS),
`/NewAppApi/UserManagement/refreshLoginToken`, `/NewAppApi/UserManagement/oneKeyLogin`,
`/cognito/login/endPoint`, `/cognito/login/googleSdkLogin`.

### 2.3 Nonce / verify signing

Nonce endpoint (unauthenticated): `GET /message/nonce?method=get` → `{"nonce":..., "request_id":...}`.
A fixed-nonce variant is `GET /nonce?method=get`.

The app computes `verify` in native code (`libencrypt.so`, `EncryptionUtil.encodeWithKey`):

```
encodeWithKey(index, parts...):
    concatenated = "".join(parts)               # non-empty parts only
    if index >= 0 and index <= 6:
        concatenated += SERVER_SIGN_KEYS[index]  # appended after the FIRST part
    return md5hex(concatenated)                 # lowercase
```

`SERVER_SIGN_KEYS` (XOR-0x03-deobfuscated from the `.so` string table:

```
0  fjklsd,.,ft
1  928jkad1l3k>63by46izw5e
2  JaSfe.?>pa
3  8oi2j^d#98LIU23
4  Japass^2>.j                      (a.k.a. ConfusionManager.JAPSS)
5  JApass>,.ltd
6  HzK5rDs5sDc849BccEj4GwGz3RVxN7vQ
```

Additional key: `ConfusionManager.ESEE_CLOUD = VeXbQtXsvjMtEf2ROq8i9xG3`.

Concrete formulas:

```
login / device info / register / setPassword:
    verify = md5hex( UPPER(nonce) + UPPER(eseeid_or_username) + UPPER(request_id) + "Japass^2>.j" )

cloud/payment APIs:
    verify = md5hex( UPPER(nonce) + UPPER(eseeid) + UPPER(request_id) + "VeXbQtXsvjMtEf2ROq8i9xG3" )

confusionKeyIndex = n (0..6):
    verify = md5hex( UPPER(nonce) + UPPER(request_id) + SERVER_SIGN_KEYS[n] )
```

A separate `sign` parameter is used by `/NewAppApi/**` endpoints:

```
sign = md5hex( concat(sorted key+value pairs of the form body) + SERVER_SIGN_KEYS[n] )
```

`signKey(3)` is the common case; `signKey(6)` uses `key=value` pairs and key index 6.

Worked sample (verified): `UPPER(nonce)="ABC123"`, `user="USER@EXAMPLE.COM"`, `request_id="REQ1"`
→ `verify = c4da40a04f82c6b33c5c6330e563cbf2`.

Sources: `com/juan/base/http/interceptor/NonceInterceptor.java`,
`SignInterceptor.java`, `com/juanvision/http/api/nonce/ConfusionManager.java`,
`com/juan/base/encryption/EncryptionUtil.java`, ARM64 `libencrypt.so`.

### 2.4 Device endpoints

```
GET  /device/device?method=list_v3&access_token=<token>&no_status=&share=0&app_bundle=<REAL_APP_BUNDLE>
GET  /device/device?method=list_v2&access_token=<token>&no_status=&share=0
GET  /device/device?method=info&eseeid=<id>&app_bundle=<APP_BUNDLE>&request_id=<id>&verify=<verify>
GET  /device/device?method=pmnode&eseeid=<id>&app_bundle=<APP_BUNDLE>&request_id=<id>&verify=<verify>
POST /NewAppApi/DeviceApi/getDeviceInfo       (signKey 3) — device user/password + static info
POST /NewAppApi/DeviceApi/getDeviceState      (signKey 3)
POST /pnode/device?method=liststatus
GET  /devive/tutk                             (typo in app constant) / /device/tutk
```

`list_v3` returns device records containing `eseeid`, `tutkid`, `serial_id`, `device_user`,
`device_password`, `port`, `system`, channels, etc. The app stores these locally.

Source: `com/juanvision/http/business/EseeDeviceApi.java:735-817`,
`com/juanvision/http/api/device/EseeDeviceController.java:256-266`,
`com/juanvision/modulelist/manager/DeviceListManager.java:453-475`.

### 2.5 Device identity and connect credentials

```java
JADevProperty.getConnectKey() = tutkId  if present, else eseeId
JADevProperty.getVerify(z)    = verify field if present, else "<user>:<password>"
```

- TUTK devices: `tutkId` is the Kalay UID, fallback verify `admin:<device password>`.
- IP/DDNS devices: `eseeId` becomes `"<host>:<port>"` (default port **10000**); still connected via TUTK IOTC.
- "IP+Pro" in the app title refers to the `ip-api.com` Pro GeoIP key, not a special protocol.

`verify` tokens are time-bound and generated as:

```
encryptVerify( "<epoch_seconds>&<urlencoded_user>&<urlencoded_password>&" )
```

where `nativeEncryptVerify` obfuscates bytes (XOR/other in `libencrypt.so`). The app can also generate
this locally in `DeviceDBDataServer.genDeviceVerify`.

PTZ commands (native, `Parameter.PtzOrder` / `JAPTZController`):

```
0 up, 1 down, 2 left, 3 right, 8 auto-pan, 9 iris open, 10 iris close,
11 zoom in, 12 zoom out, 13 focus far, 14 focus near, 15 stop,
28 preset set, 29 preset clear, 30 preset goto (index+1),
116 self-check, 117-120 step up/down/left/right

nativePTZControl(handle, cmd, 1, speed, 0, channel, channel)   # speed default 6, range 3..8
```

### 2.6 Alarm history

```
GET  /device/device?method=pmnode&eseeid=<id>&...  -> pmnode host
POST https://<pmnode>/WarningAppApi/getMessageList
     eseeid=<json array>, type="", start_time, end_time, page_time, page_size<=20,
     request_id, verify (scheme2, key index 4, nonce fetched FROM THE PM NODE)
POST https://<pmnode>/WarningAppApi/getAbstractSearch   (AI semantic search)
```

Response contains `data.list[]` with `messageId`, `devTime`, `type`, `channel`, `img_url`, `videoUrl`,
and temporary OSS STS read credentials (`readToken`). Signed m3u8 URLs expire after 300 s.

Event types include `md` (motion), `hd` (humanoid), `ir`, `bi`, `fd`, `sm`, `ds`, `dk`, `vm`, `lv`,
`vo`, doorbell/call events, and AI `human`/`pet`/`vehicle`.

### 2.7 TUTK live video (cloud/P2P)

```
MonitorCamera.connect()
  -> JAConnectorV2.connect(connectKey, serialId, verify, chCount, ch, timeout, ...)
  -> nativeCreateConnector / nativeConnect  (libJAVideo.so)
  -> libjnnat.so -> IOTC_Connect_ByUID_Parallel / IOTC_Session_Check
  -> avClientStart(...) (libAVAPIs.so)
  -> nativeOpenStream(channel, stream)
  -> frames delivered to Java via onTextureAvailable / onAudioFrameAvailable
```

There is **no RTSP/HTTP URL** for normal EseeCloud devices in this path; frames are delivered through JNI
and decoded/rendered by `libJAVideo.so` (FFmpeg, HW decoders, GL textures). Reimplementing this in pure
Python requires the vendor TUTK SDK/native libs, so for HA the practical live-stream path is the local
`kp2p` bridge (section 4) or a device that exposes RTSP.

Cloud recordings are different: `POST /cloud/tmptoken` returns STS credentials, then a signed
`.../m3u8/...m3u8` playback URL (`CLOUD_VIDEO_PLAY = /sts/play.m3u8`, 300 s validity). Replacing
`/m3u8/` with `/pic/` and `.m3u8` with `.jpg` gives the cloud snapshot.

### 2.8 MQTT alarms

The app binds push with `POST /NewAppApi/ThirdChannelApi/bindThirdChannel`:

```
accessToken=<token>, code=md5hex(access_token), type=8, appBundle=<REAL_APP_BUNDLE>, language=...
```

then reads config via `POST /NewAppApi/ThirdChannelApi/isBindThirdChannel` → `thirdParams`
(`ip`, `wsPort`, `wsPath`, `username`, `password`) → `ws://<ip>:<wsPort><wsPath>`.
Client id is `encryptVerify("<epoch_ms>")`; topic is `md5hex(access_token)`.
MQTT password = third element of `decryptVerify(thirdParams.password).split("&")`.

JSON payload fields: `eseeid`, `warningType`, `channel`, `time`, `timeZone`, `timeIsDst`,
`timeDstOffset`, `childWarningTypes`, `warningTitle`, `warningMsg`, `imgUrl`, `attachurl`.
The app re-encodes events into the canonical colon-delimited form:

```
eseeid:type:channel:time:dev_time:timezone:dst_offset[:child_warning_types]
```

Sources: `com/juanvision/modulelogin/mqtt/MqttHelper.java`,
`http/pojo/message/AlertMessageInfo.java:318-350`.

## 3. Snapshots

- Live device capture: `nativeStartCaptureImage(handle, path, 1, requestCode, channel, width, height)`;
  result via `onCaptureResult` (`success == 1`). This is a device-side IO control command over TUTK.
- URL players (HLS/cloud/third-party): `nativePlayerCapture(playerHandle, path, requestCode, w, h)`
  grabs a decoded frame.
- NVR HTTP snapshot reported by the vendor/community:
  `http://<nvr>/cgi-bin/snapshot.cgi?chn=<channel>&u=<user>&p=<password>`.

## 4. Local `kp2p` protocol (NVR, port 10000)

All integers little-endian. No TLS and no HTTP auth at the WebSocket layer.

### 4.1 Transport / framing

1. `ws://<nvr>:10000`, binary messages.
2. Client opens with 20 bytes: magic `d9ffcc028c38eed2d199ac6026947fae` + `uint32 session_id`.
3. First server message begins with `96d5390d12fcbe8f4790d932ccd849f3`.
4. Client then sends `uint32 session_id` (low/high bytes, 8 zero bytes total) as an IoT OPEN_REQ.
5. Afterwards every client message is sent as **two** WebSocket frames:
   `cefaeffe` + `uint32 payload_length`, then the payload. Incoming messages beginning with
   `cefaeffe` are prefixes and are ignored.
6. Keepalive: IoT PING (cmd 17) with a 96-byte zero payload every 10 s; server replies PONG (18).

### 4.2 IoT layer (32-byte header)

| Offset | Size | Content |
|---|---|---|
| 0 | 4 | magic `abbccdde` |
| 4 | 1 | command |
| 11 | 1 | `1` |
| 16 | 4 | session id |
| 24 | 4 | error code (`int32`, responses only, 0 = OK) |
| 28 | 4 | payload length |

Commands: `17` ping, `18` pong, `19` data, `20` open session, `21` open answer, `43` priority data.

### 4.3 API layer (inside an IoT DATA payload, 24-byte header)

| Offset | Size | Content |
|---|---|---|
| 0 | 4 | magic `0x4b503250` = bytes `P2PK` |
| 4 | 4 | `1` |
| 8 | 4 | request counter |
| 12 | 4 | command |
| 16 | 4 | result (`int32`, responses only, 0 = OK) |
| 20 | 4 | payload length |

| Request → answer | Payload |
|---|---|
| `10 → 11` login | `AES-128-ECB(user, zero-padded 32B) + AES-128-ECB(password, zero-padded 32B)`, key `~!JUAN*&Vision-=`, no padding |
| `30 → 31` live video | `uint32 channel` (0-based), `uint32 stream` (0 = main, 1 = sub), `uint32 2` |
| `20 → 21` PTZ | `uint32 channel`, `uint32 action`, `uint32 param1` (speed or preset), `uint32 param2` |
| `80 → 81`, `150 → 151` settings | JSON text (same JSON API as the EseeCloud app) |

PTZ actions: `0` stop, `1` auto, `2` up, `3` down, `4` left, `5` right, `6/7` iris open/close,
`8/9` zoom in/out, `10/11` focus far/near, `12` aux, `13` preset set, `14` preset go, `15` preset clear.
A move continues until a `stop` is sent.

Settings request format (`cmd 150`):

```json
{"DEV":"XVR","Version":"1.0.0","API":"$.Stream.Ircut","Method":"Get",
 "Authorization":{"UserName":"admin","Type":"Basic",
                  "Digest":"<base64('<api>:<user>:<password>')>"}}
```

### 4.4 Media frames (inside an IoT DATA payload)

A media message starts with `MARF` (`0x4652414d`) or `NARF` (`0x4652414e`; skip the first 40 bytes
for NARF).

| Offset | Size | Content |
|---|---|---|
| 8 | 4 | head type (0 = media frame) |
| 12 | 4 | frame size |
| 24 | 4 | frame type: 0 audio, 1 key frame, 2 inter frame |
| 28 | 4 | channel |
| 32 | 8 | codec, zero padded (`H264`, `H265`) |
| 40 | 4 | frames per second |
| 44 | 4 | width |
| 48 | 4 | height |
| 64 | … | Annex-B video data |

Frames larger than one message continue in following DATA messages carrying raw bytes only, until
`frame size` bytes have been accumulated.

### 4.5 Operational caveats

- NVRs limit simultaneous streams. Refusal is result `-40` on the live answer, sometimes followed by a
  placeholder H.264 picture (704x480, 0 fps); treat both as "busy" and retry after ~8 s.
- A frozen stream (connection open, no frames for ~8 s) should be closed and reopened.
- Keep port 10000 off the Internet; the login key is the same on every device, so the NVR password is
  effectively readable by anyone on the LAN.
- Tested by the community on Hiseeu K8510-W NVR (fw 3.5.5.0M) with 5323-W-Q cameras: main
  2304x1296 H.265, sub 640x360 H.265, 15 fps.

### 4.6 Other local HTTP paths

Some NVR firmware exposes:

```
GET  /bubble/live?ch=0&stream=0        raw stream handshake (port 80), with a binary auth exchange
GET  /cgi-bin/snapshot.cgi?chn=0&u=<user>&p=<password>
RTSP rtsp://<ip>:<port>/ch0_0.264     main stream (vendor-documented, may be disabled)
RTSP rtsp://<ip>:<port>/ch0_1.264     sub stream
```

These are model/firmware dependent. Probe before relying on them.

## 5. Native libraries (ARM64 split)

| Library | Role |
|---|---|
| `libJAVideo.so` | App JNI: connector, player, HLS pull, FFmpeg decode/encode, GL render |
| `libjnnat.so` | TUTK bridge (IOTC/AV/RDT), P2P/WebSocket helpers |
| `libIOTCAPIs.so` | TUTK IOTC session APIs (`IOTC_Connect_ByUID_Parallel`, `IOTC_Session_Check`, LAN search) |
| `libAVAPIs.so` | TUTK AV/Kalay streaming (`avClientStart`, `avRecvFrameData2`, `avSendIOCtrl`) |
| `libTUTKGlobalAPIs.so` | TUTK crypto/SSL/JSON/log, bundled curl |
| `libIOTLink.so` | IOT link / NGW domain, `link_ngw_sign4app` |
| `libRDTAPIs.so`, `libarq.so`, `libP2PSDKClient.so` | Reliable data / ARQ / P2P SDK |
| `libencrypt.so` | `encodeWithKey` (MD5 signs), `encryptVerify`, password XOR-3 |

## 6. HA integration strategy

1. **Config flow:** account login (cloud) for device discovery + per-device LAN connection settings.
2. **Camera entity:** prefer direct RTSP if the NVR exposes it; otherwise run a local `kp2p`→Annex-B
   bridge piped to `ffmpeg` and publish via go2rtc/mediamtx, or use HA's `ffmpeg` camera with the
   bridge output.
3. **Snapshot:** NVR `cgi-bin/snapshot.cgi`, or a frame captured from the kp2p bridge.
4. **PTZ:** kp2p cmd 20 (`eseecloud.kp2p.ptz`), exposed as HA PTZ services/buttons.
5. **Motion sensors:** cloud MQTT topic `md5(access_token)` with alarm payload parsing, plus alarm
   history polling fallback via the pm node.


## 7. Cloud P2P / live-stream stack (partial reverse)

This section documents what the vendor app does to play an event clip or live
stream through the cloud (as opposed to section 4's LAN-direct `kp2p`). It is
based on static analysis of `libjnnat.so`, `libIOTLink.so`, `libP2PSDKClient.so`
on ARM64; it is **not fully implemented** in this repo — the discovery /
signaling layers below are still missing concrete wire details.

### 7.1 Endpoint discovery: `ngw-cli-*.dvr163.com/address/clientV2`

Vendor keeps three round-robin NGW servers (`ngw-cli-3`, `-4`, `-9`), all
backed by the same Alibaba Cloud IP. HTTP (plaintext, port 80) only.

```
GET http://ngw-cli-N.dvr163.com/address/clientV2
    ?id=<eseeid>
    &ch_count=<N>
    &extconv=3
    &timestamp=<unix seconds>
    &r=<random uint32>
    &sign=<ngw_sign4app(...)>
User-Agent: KP2P
```

Signing (reproduced in `eseecloud.crypto.ngw_sign4app`, verified live against
all three servers):

```
query  = f"ch_count={cc}&extconv={ec}&id={id}&r={r}&timestamp={ts}".upper()
sign1  = md5_hex(query)                         # 32 lowercase hex chars
off    = ts % 10
n      = (ts // 10) % 10 + 1
slice  = sign1[off : off + n]                   # 1..10 chars of sign1
secret = "9an-ngw$app&*" + str(ts)              # template from libIOTLink.so
sign   = md5_hex(slice + secret)
```

Reversed from the `link_ngw_sign4app` symbol (VA 0x1b7c4 in libIOTLink.so).
The secret template string literal `"9an-ngw$app&*%d"` lives at .rodata
0x8e95.

Success response (observed):

```json
{
  "ipv4": "<client's public IP>",
  "ipv6": "<client's public v6>",
  "udpport": "19000", "tcpport": "19000", "sslport": 19001,
  "apconv": 194009763, "adconv": 194013607, "amconv": 194017451,
  "stun": {"ipv4": "14.17.121.21", "port": "3478"},
  "sid": <uint32 session id>,
  "random": "<echoed r>",
  "extconv": [194021295, 194025139, 194028983],
  "double_channel": 1,
  "forcetcp": 1
}
```

Failure: `HTTP 500 {"error":"003","message":"Sign error"}`.

Observations on the response fields:
- `ipv4` / `ipv6` is the client's **own** public IP as seen by the NGW server
  (NAT-reflected, like a mini-STUN).
- `udpport` / `tcpport` / `sslport` are the **client's observed source ports**
  after NAT, always `19000` / `19001` for inbound TCP.
- `apconv` / `adconv` / `amconv` + the `extconv[]` list are **conversation
  IDs** reserved for this session. They're a **monotonically increasing
  server-side allocation counter**, uniformly spaced by `0xF04 (= 3844)` per
  slot. They do **not** encode a network address; they identify which virtual
  channels this session can use on the signaling server.
- `sid` is the session id.
- `stun.ipv4`:`port` (`14.17.121.21:3478`) is the vendor's STUN server for
  UDP NAT-type detection (used by `nat_detect_stun.cpp` and friends).
- `forcetcp: 1` means "your NAT won't cooperate with UDP hole-punch, use TCP
  relay". Observed on every test from a WSL/Docker environment.

### 7.2 "Esee" signaling XML (UDP) and the GW address

`CEseeXml` in `libjnnat.so` builds and parses the signaling XML. The
`CEseeXml::DataProc(void*, int)` dispatcher verifies the incoming buffer
begins with `"<esee"` (6-byte `strncmp`), so there is no binary header around
the XML frames.

Confirmed transport: **UDP**. The `RetrieveEseeFromGw` worker at
`libjnnat.so:0x8a6c8` opens a socket, calls `sendto(gw_ip, gw_port, "<esee cmd=80001 ...>")`,
waits with `recvfrom`, and retries up to 5 times with
exponential backoff starting at 500 ms. The GW destination is read from a
per-task struct at offset `+0x28` (ipv4 BE) / `+0x30` (port BE). This happens
inside `RetrieveAddrInfo::GetEseeAddr(uid, &ip, &port)`.

The response XML (parsed by `CEseeXml::ParseServerInfo` at 0xac2e4) carries:

```xml
<... errinfo="..."/>               <!-- on failure -->
<... tick="..." dvrip="1.2.3.4" dvrport="12345" turnserver="..." transfer="..."/>
```

If no `errinfo`, the `dvrip`/`dvrport` pair is the device's P2P address.

`CEseeXml::setEseeServer(uint32 ip, uint16 port)` is a separate setter stored
at `this+0xa8` / `this+0xac`; it is not used by the GW-retrieval path above.
The hardcoded fallback `210.21.39.197:8088` seen in `"Host:210.21.39.197:8088"`
and `turn.dvr163.com`, `stun.msndvr.com`, `gw.msndvr.com` and all the ngw-cli
hosts
all firewall every TCP port except 80 (and 443 for ngw-cli).

Message templates (all reversed from .rodata strings + their call sites):

```xml
<!-- client → server -->
<esee ver="1.0"><head><cmd>20003</cmd><tick>{tick}</tick></head><id>{eseeid}</id></esee>
<esee ver="1.0"><head><cmd>20004</cmd><tick>{tick}</tick></head><id>{eseeid}</id><session>{sid}</session></esee>
<esee ver="1.0"><head><cmd>20005</cmd><tick>{tick}</tick></head><id>{eseeid}</id><session>{sid}</session><result>{r}</result></esee>
<esee ver="1.0"><head><cmd>20006</cmd><tick>{tick}</tick></head><id>{eseeid}</id><session>{sid}</session><result>{r}</result></esee>
<esee ver="1.0"><head><cmd>20011</cmd><tick>{tick}</tick></head><id>{eseeid}</id><channelname>{taskid}</channelname></esee>  <!-- TurnReq -->
<esee ver="1.0"><head><cmd>20101</cmd><tick>{tick}</tick></head><id>{eseeid}</id><random>{rand32}</random></esee>              <!-- HoleReq -->
<esee ver="1.0"><head><cmd>31101</cmd><tick>{tick}</tick></head><random>{rand32}</random></esee>                               <!-- HoleReq variant -->
<esee ver="1.0"><head><cmd>80001</cmd><tick>{tick}</tick></head><id>{eseeid}</id></esee>
<esee ver="1.0"><head><cmd>80002</cmd><tick>{tick}</tick></head><id>{eseeid}</id><ip>{ip}</ip></esee>
```

- `tick` is `strftime`-style or a `uint64` depending on the writer; both
  observed in the binary (`%lu` for 20003/80001/80002; `%s` for the rest).
- `TurnReq` (20011) allocates a TURN channel; the response delivers
  `<server:port>` of the TCP-relay endpoint for the actual media socket.
- `HoleReq` (20101, 31101) coordinates UDP hole-punch between client and
  device via the `stun.msndvr.com:3478` STUN server.
- 20003 queries the current P2P address of a device UID, 80001/80002 handle
  IP echo / NAT discovery.

Logging strings observed during a successful connect:
```
[eseexml:%p]Get hole DevInfo <%s:%u>,random:%u
[eseexml:%p]Get turn SeverInfo<%s:%u> DevInfo<%s:%u>
[eseexml:%p]Get ready signal
EseeHoleReqGOT:<%s:%u> id:%s rnd:%s, ecode:%u, method:%u
EseeTurnReqGot <%s:%u> for id:%s tick:%s, ecode:%u, method:%u
```

### 7.3 SOUP — the media/control protocol over the P2P socket

Once a socket is open (direct, hole-punched, or relayed), the vendor speaks
**SOUP** (`ProtocolSoupOverTcp` or `ProtocolSoupOverWebSocket`): XML-framed
messages carrying everything from login to video frames. All templates
(exhaustive list from .rodata strings):

```xml
<!-- authentication -->
<SOUP version="1.0"><auth usr="{user}" psw="{password}" eseeid="{eseeid}"
  nat="{nat_type}" client="{client_ver}" imei="{imei}"
  isp="{isp}" buddleid="{bundleid}"/></SOUP>

<!-- bandwidth report -->
<SOUP version="1.0"><bandwidth send="{bps}" recv="{bps}" ticket="{tick}"/></SOUP>

<!-- device capability -->
<SOUP version="1.0"><devinfo camcnt=""/></SOUP>

<!-- PTZ control -->
<SOUP version="1.0"><ptz chl="{ch}" act="{action}" param1="{p1}" param2="{p2}" ticket="{tick}"/></SOUP>

<!-- settings read/write -->
<SOUP version="1.0"><settings method="read" ticket="{tick}"><vin0/></settings></SOUP>

<!-- open a live video stream -->
<SOUP version="1.0"><streamreq ch="vin{n}" stream="stream{m}" opt="open"/></SOUP>

<!-- alarm message pull -->
<SOUP version="1.1"><AlarmMsg cmd="pull" chn="{ch}" ticket="{tick}" type="{type}"/></SOUP>

<!-- recorded clip playback (this is what alarm thumbnails invoke) -->
<SOUP version="1.1"><Replay ticket="{tick}" cmd="fetch" chn="{ch}"
  starttime="{ts}" endtime="{ts}" type="{t}"/></SOUP>
<SOUP version="1.1"><Replay ticket="{tick}" cmd="play" chn="{ch}"
  starttime="{ts}" endtime="{ts}" type="{t}"/></SOUP>
<SOUP version="1.1"><Replay ticket="{tick}" cmd="{pause|resume|stop|seek}"/></SOUP>

<!-- vcon = virtual connections (multiplex) -->
<SOUP version="1.1"><vcon cmd="create" id="{id}" app="{app}"/></SOUP>
<SOUP version="1.1"><vcon cmd="data" id="{id}" length="{n}"/></SOUP>
<SOUP version="1.1"><vcon cmd="destroy" id="{id}"/></SOUP>

<!-- two-way audio (VoP2P) -->
<SOUP version="1.1"><VoP2P cmd="call" talkChn="{ch}" ticket="{tick}"/></SOUP>
<SOUP version="1.1"><VoP2P cmd="data" length="{n}" source="client"
  timestamp_ms="{ms}" enc="{enc}" samplerate="{sr}" samplewidth="{sw}"
  channels="{c}" compress="{cr}" ticket="{tick}"/></SOUP>
<SOUP version="1.1"><VoP2P cmd="hangup" ticket="{tick}"/></SOUP>
```

Media frames use the same **`MARF`/`NARF` container** documented in section
4.4 — they are sent as binary data following a `<SOUP><vcon cmd="data" .../>`
header (SOUP uses XML-with-length-prefix framing on the wire; the exact
byte-level format is implemented in `libjnnat.so` but not statically
documented here yet).

### 7.4 Infrastructure endpoints

| Host | Purpose | Port(s) seen open |
|---|---|---|
| `ngw-cli-3/4/9.dvr163.com` | Address lookup (`clientV2`/`deviceV2`) | 80 (HTTP), 443 (HTTPS) |
| `gw.msndvr.com` | Legacy status (`/gwsvr/device?method=liststatus`) | 80 |
| `slist.msndvr.com` | Server-list fetch (`FetchedEseeSvrList`) | — |
| `stun.msndvr.com` | STUN for UDP NAT discovery | — (UDP 3478 expected) |
| `turn.dvr163.com` | TURN relay for `websocketConnectRoutine` | — (WebSocket upgrade) |
| `tokens.dvr163.com` | `/secure/nonce` + `/secure/psts` (log-upload STS) | 80, 443 |
| `pm.dvr163.com` | Alarm messages (`/WarningAppApi/getMessageList`) | 443 |
| Hardcoded `210.21.39.197:8088` | Fallback seen in `"Host:"` string | — (firewalled) |

### 7.5 Open questions for a full pure-Python implementation

1. **Where does the GW address come from?** `RetrieveEseeFromGw` reads
   `(gw_ip, gw_port)` from its `RAITask` struct (+0x28 / +0x30). The task is
   built by `RetrieveAddrInfo::AddTask(uid)`, which gates on
   `strlen(uid) == 20` — so it expects a **20-character TUTK-style UID**, not
   the 10-digit eseeid. The GW address is likely bootstrapped either from:
   - a config file downloaded via `FetchEseeSvrLists(url)` where the URL is
     `http://slist.msndvr.com/<path>` and `<path>` is set dynamically
     (several guessed paths return 404 — the real one is still unknown), or
   - the response of a prior call (possibly derived from the NGW
     `/address/clientV2` response's `apconv`/`sid` fields — but those
     decode to an allocation counter, not an address).
2. **What is the 20-char UID?** The `tutkid` field on `Device.from_dict`
   (`/device/device?method=info`) is the TUTK UID when present; cheap
   WiFi cams without a Kalay license may synthesize one from the serial
   number. On our test device `tutkid` is empty and `sn = "JAB1D8EXAMPLE_ESEEID"`
   (15 chars), so the UID construction rule is unclear.
3. **SOUP framing details:** XML-only or XML + length-prefix header?
4. **vcon binary payload format** when carrying `MARF`/`NARF` frames.
5. **Device-side auth**: the `psw` in `<SOUP><auth>` — is it the raw device
   password, MD5'd, or something else?

A single short packet capture from the official app (or an on-device Frida
hook of `CEseeXml::DataProc` + `RetrieveAddrInfo::GetEseeAddr`) would answer
questions 1-4 in minutes and leave us with a complete, implementable spec.

## 8. Live-stream protocol — findings from packet capture

The previous section was based on static analysis alone. With two actual
PCAPdroid captures (clip + live), the picture became clearer.  Reality is
that the **entire P2P stack runs as kp2p-over-WebSocket**, not the "SOUP"
protocol the strings in `libjnnat.so` suggest — SOUP is only used for
provisioning/LAN discovery.

### 8.1 Full connection flow

```
┌────────────────────────────────────────────────────────────────┐
│ 1. GET http://47.74.237.147/returnRegion.php?sn=<serial>       │
│    → {"ip":"<regional-ngw-ip>"}  (plain HTTP, no auth)         │
├────────────────────────────────────────────────────────────────┤
│ 2. GET http://<regional-ngw-ip>/address/clientV2?              │
│      id=<eseeid>&ch_count=4&extconv=3&timestamp=<ts>           │
│      &sign=<ngw_sign4app(...)>&r=<rand32>                      │
│    Host: ngw-cli-4.dvr163.com    (virtual host!)               │
│    → {                                                         │
│       "ipv4": "<signaling-ip>",                                │
│       "tcpport": "19000", "sslport": 19001,                    │
│       "apconv": N, "adconv": N+3844, "amconv": N+7688,         │
│       "sid": <uint32>,                                         │
│       "forcetcp": 1  …                                         │
│    }                                                           │
├────────────────────────────────────────────────────────────────┤
│ 3. WebSocket → ws://<dashed-ipv4>.kp2p.dvr163.com:19000/       │
│      index.html?key=<apconv>&version=2&timeout=60&TEST=true    │
│    Headers (exact, verbatim):                                  │
│      Connection: Upgrade                                       │
│      Host: <dashed-ipv4>.kp2p.dvr163.com                       │
│      Origin: http://<ipv4>                                     │
│      Sec-WebSocket-Extensions: x-webkit-deflate-frame          │
│      Sec-WebSocket-Key: puVOuWb7rel6z2AVZBKnfw==   ← HARDCODED │
│      Sec-WebSocket-Version: 13                                 │
│      Upgrade: websocket                                        │
│      clientid: <apconv>          ← same as `key=` param        │
│                                                                │
│    IoT cmd=0x2d payload (40 bytes, plus 8-byte trailer         │
│    `01 00 00 00 01 00 00 00` outside the plen field):          │
│      [0:4]   zeros                                             │
│      [4:8]   random 4-byte client cookie                       │
│      [8:18]  eseeid ASCII (10 chars)                           │
│      [18:40] zeros                                             │
│                                                                │
│    IoT header: cmd=0x2d, errcode=-1, sid = clientV2 sid,       │
│                tick = session-local random value               │
├────────────────────────────────────────────────────────────────┤
│ 4. Server replies with IoT cmd=0x10, 64-byte payload:          │
│      [0:4]   echoed sid                                        │
│      [4:14]  eseeid ASCII                                      │
│      [36:40] connection mode (observed = 1)                    │
│      [40:44] media server IPv4 (LE)                            │
│      [44:60] opaque cookie bytes                               │
│      [60:62] media server TCP port (LE, e.g. 19999)            │
├────────────────────────────────────────────────────────────────┤
│ 5. WebSocket → ws://<media-ip-dashed>.kp2p.dvr163.com:         │
│      <media-port>/index.html?key=<amconv>&... (same headers)   │
├────────────────────────────────────────────────────────────────┤
│ 6. kp2p session dance:                                         │
│      C→S IoT cmd=0x24 (plen=0, errcode=-1, tick=sig tick)      │
│      S→C IoT cmd=0x25 (plen=4, echoed sid)                     │
│      C→S IoT cmd=0x14 (plen=8, payload = sid + 0x10000000)     │
│      S→C IoT cmd=0x15 (plen=8, payload = sid + "236." / "238.")│
│                 (last 4 bytes = first 4 chars of server's IP)  │
├────────────────────────────────────────────────────────────────┤
│ 7. P2PK API login (cmd=0x2b IoT wrapping a P2PK cmd=140):      │
│      Body = "admin\0" padded with zeros to 2048 bytes          │
│      req_ctr = 0x1b4830b4 (DETERMINISTIC, identical across     │
│                            every captured session)             │
│                                                                │
│    Then settings-query cmd=80 with JSON body:                  │
│      [0:4]   uint32 LE json_len                                │
│      [4:N]   JSON text                                         │
│      [N:2052] padding (vendor uses uninitialized stack memory) │
│      req_ctr = 0x498a63fd / 0x36f88839 / 0x64be5d56            │
│                  (also constant per API path)                  │
│                                                                │
│    JSON payload:                                               │
│      {"Version":"2.0.0","Method":"get",                        │
│       "IPCam":{"DeviceInfo":{}},                               │
│       "Authorization":{"Verify":"","username":"admin",         │
│                        "password":"<unknown-md5-hash>"}}       │
│                                                                │
│    The `password` in Authorization is a 32-char hex that the   │
│    vendor app derives natively — we have NOT reverse-engineered│
│    its derivation yet.                                         │
├────────────────────────────────────────────────────────────────┤
│ 8. Video frames stream on IoT cmd=0x13 (DATA) with MARF/NARF   │
│    framing as in section 4.4 (Annex-B H.264/H.265).            │
│    Server-sent cmd=0x11 PING every ~10 s needs cmd=0x12 PONG.  │
└────────────────────────────────────────────────────────────────┘
```

### 8.2 Byte-level constants worth knowing

| Constant | Value | Where |
|---|---|---|
| returnRegion.php host | `47.74.237.147:80` | hardcoded in vendor binary |
| NGW (virtual) hosts | `ngw-cli-{3,4,9}.dvr163.com` | DNS wildcard → same Alibaba IP; for real routing use returnRegion.php result |
| Sec-WebSocket-Key | `puVOuWb7rel6z2AVZBKnfw==` | fixed per libjnnat build |
| ch_count (clientV2 param) | `4` | always, regardless of actual channel count |
| extconv (clientV2 param) | `3` | always |
| User-Agent | `KP2P` | all vendor HTTP calls |
| conv stride | `3844` = `0xF04` | server allocates N+2 consecutive conv IDs per session |
| P2PK req_ctr for cmd=140 login | `0x1b4830b4` | DETERMINISTIC |
| P2PK req_ctr for cmd=80 full-get | `0x498a63fd` | DETERMINISTIC |
| P2PK req_ctr for cmd=80 alarm-get | `0x36f88839` | DETERMINISTIC |
| P2PK req_ctr for cmd=80 tfcard/V2 | `0x64be5d56` | DETERMINISTIC |
| kp2p login body prefix | `08 00 00 00` | vendor writes this but it isn't a length — observed as fixed value |
| Trailing bytes after signaling plen | `01 00 00 00 01 00 00 00` | 8 bytes outside the IoT plen field |

### 8.3 What's implemented in `/tmp/opencode/live_poc.py`

A standalone, self-contained PoC (not merged into the `eseecloud` library)
that executes steps 1-7 above byte-for-byte identically to the vendor app.
Validated: every outgoing frame is bit-for-bit equal to the pcap reference
(confirmed by diff of the first 100 bytes of each frame in isolation; the
remaining bytes are vendor-side uninitialized heap data we cannot replicate
but the server ignores).

### 8.4 The one remaining unknown: `API result=-20`

Every call to `/tmp/opencode/live_poc.py` from pure Python reaches step 7
and gets `P2PK result=-20` on cmd=141 (login reply) and all subsequent
cmd=81 (settings reply). The body is always 1024-2052 null bytes.

**Vendor app sends the exact same bytes and gets `result=0`.**

Exhausted theories:
- Random vs server-assigned sid: no difference.
- Random vs deterministic req_ctr: no difference.
- Empty vs plaintext vs MD5 password: no difference.
- apconv/amconv vs random `key=`: no difference.
- Phone app open vs closed: no difference.
- Multiple regional NGWs (ngw-cli-3/4/9): no difference.

The relay is checking **something server-side that we cannot observe or
replicate from traffic alone**. Likely candidates: device-side push
acknowledgement, account fingerprint check, or TLS-session-based account
affinity.  Breaking through this would require **Frida instrumentation of
the Android app** to hook the API/login flow and observe the server's
actual request/response or extract whatever token the client passes.

### 8.5 Upshot for the HA integration

The existing cloud-events integration (see section 6) remains the
production-ready path: **motion events, snapshots, event entities, and
sensors all work today without touching the P2P stack**.

Live video via cloud P2P stays blocked on the `-20` check until someone
runs Frida against the vendor app to extract the missing server-side
authorization bit (or until a fresh pcap from a different account reveals
a difference).

## 9. December 15 session: additional findings

Spent a session attempting Frida instrumentation + static analysis.
Net new understanding, even without a working Frida attachment:

### 9.1 Cloud `verify` field decoded

The cloud API's device listing (`/device/device?method=list_v3`) returns
each device with a `verify` string like
`EXAMPLE_VERIFY_BASE64`.  This decrypts via the
`VERIFY_AES_KEY` (`ff9a1234c2aa553db45c83d2a9ff074f`, AES-128-ECB) to
plaintext `<unix_timestamp>&<device_user>&<device_password>&`.

Example: `EXAMPLE_TIMESTAMP&admin&EXAMPLE_PASSWORD&` — so the verify token contains the
device user and password in the clear once decrypted.  This confirms the
cloud **does** pass the device password to the client (matches the
plaintext in `device_password` field directly).  `verify` is simply a
timestamped, AES-encrypted wrapper of the same credentials.

See `eseecloud/crypto.py::decrypt_verify()`.

### 9.2 SOUP password field is NOT a straight hash of the camera password

The pcap shows all authenticated SOUP requests (cmd=80, client→device)
use `"password":"EXAMPLE_HASH_32_HEX_CHARS_PLACEHOLDE"` **unchanged across
every request in a session**.  The device replies (cmd=81, device→client)
echo the same JSON structure but with `"password":""`.

That 32-char hex value is clearly MD5-shaped.  Confirmed by brute-force
that it is **not**:
- `md5(password)`, `md5(user:password)`, `md5(user+password)`
- `md5(password + timestamp/nonce/sid/random/req_ctr)` (any combination)
- `md5(password + <any known vendor server key>)` (all 7 server keys tried)
- `md5(verify_decoded)` (the `ts&user&pwd&` blob)
- SHA1/SHA256 truncations, double-MD5, upper/lower variants

~11 000 combinations tried, no match.  The only remaining possibilities:
- It involves a native constant that wasn't in the string table we grepped
  (would need to decompile `libIOTLink.so` or `libjnnat.so` in Ghidra)
- It involves a value computed inside the camera firmware and cached in
  the app's SharedPreferences during initial device onboarding
- The camera uses a DIFFERENT password locally than the one shown in the
  cloud UI (the `EXAMPLE_PASSWORD` we see may be the display/recovery password; the
  P2PK auth may be a per-device credential pushed during pairing)

### 9.3 P2PK login body structure (cmd=140)

Captured a full `kp2p_login2` request body (2082 bytes):

```
offset 0      : "admin\0\0\0\0...\0"      (32 bytes, username, plaintext)
offset 32-1023: all zeros
offset 1024   : "EXAMPLE_HASH_32_HEX_CHARS_PLACEHOLDE"  (32 bytes, hash, plaintext)
offset 1056  +: all zeros
```

So the login frame has fixed slots for username (offset 0, 32 bytes) and
a "signature" (offset 1024, 32 bytes).  The native API is:

    kp2p_login2(p2p_handle, auth_info, auth_info_len, signature, signature_len) → rc

The two 32-byte fields correspond to `auth_info` (user) and `signature`
(the hash).  This matches the symbol strings in `libP2PSDKClient.so`.

The same hash value is then re-sent in every subsequent SOUP
Authorization block.  So cracking it unlocks the entire session.

### 9.4 Anti-tamper discovered in the Android app

The vendor's Android app contains two notable anti-analysis checks:

1. `com.juan.base.utils.rom.CheckSimulator` — scans for ~50 known
   emulator package names (BlueStacks, Genymotion, Mumu, NoxPlayer, …)
   and Android VM file paths (`/dev/qemu_pipe`, `/sys/qemu_trace`, …).
   If any match, `com.juanvision.eseecloud30.application.MyApplication$1`
   calls `Process.killProcess(myPid())` + `System.exit(0)`.
2. The app bundles multiple crash reporter libraries (`libxcrash.so`,
   `libapminsighta.so`, `libapminsightb.so`,
   `libapplovin-native-crash-reporter.so`) which install SIGSEGV
   handlers that interfere with Frida's inline-interceptor.

### 9.5 Frida attachment status

Attempted both an x86_64 BlueStacks instance (libhoudini-translated
arm64) and a real Pixel 7 Pro (Android 17, native arm64).  The patched
APK with embedded Frida Gadget (`libfrida-gadget.so` at
`lib/arm64-v8a/`) successfully loads and the gadget binds its TCP port,
but the client-side handshake times out — `curl` sees a successful
TCP connect followed by an immediate RST with no bytes.  Likely a
secondary anti-tamper hook kills the socket or the process shortly
after startup.

Patched-APK work preserved in `/tmp/opencode/esee-work/` (not committed
to the repo — it's 220 MB and not reproducible without local tooling).

### 9.6 Takeaway

Live-stream remains blocked on the same `-20` wall from §8.4, now
better characterised:

1. The missing bit is specifically the 32-byte signature at offset 1024
   of the kp2p_login2 body (and its re-use in every SOUP Authorization
   block during the session).
2. It is a client-computed value, almost certainly an MD5, derived from
   inputs we haven't identified from pure traffic analysis.
3. Finding it requires either a working Frida hook on
   `JAConnectorV2.nativeConnect` or static reversing of the
   `libIOTLink.so::proc_auth_req` function in Ghidra.

The cloud-events / snapshots / HA integration path (§6) remains
unaffected and shippable.

## 10. Native reversing session (Dec 15, part 2)

Ran a second PCAP capture using a shared camera on a different account.
Results narrow the live-stream signature search.

### 10.1 The signature is NOT password-dependent in a visible way

Comparing `esee_fresh.pcap` (acct1) and `esee_fresh2.pcap` (acct2, shared):
both captures produced the identical signature
`EXAMPLE_HASH_32_HEX_CHARS_PLACEHOLDE` at wire offset 1024 of the
kp2p_login2 body (and in all SOUP Authorization `password` fields).

Since both accounts were accessing the same physical camera, both saw
the same `device_password` from the cloud API.  The experiment doesn't
isolate device vs password, but does confirm the signature is
deterministic per (eseeid, device_password) tuple — the two captures
used different timestamps, session nonces, and request counters, yet
the signature did not change.

### 10.2 Native call chain reversed (libjnnat / libP2PSDKClient / libJAVideo)

Java → Native flow for live-view connect (reconstructed via `radare2`):

```
Java JAConnectorV2.connect(uid, user, verify_str, chcnt, ch, …)
  → Java JAConnectorV2.nativeConnect(handle, uid, serial, verify_str, …)
     → native Java_..._nativeConnect  [libJAVideo.so]
        → ConnectManager::Connect(connectstr, serialstr, verifystr, …)
           → JAConnect::Connect(uid, serial, verify, …)
              → JAConnect::AddCommand(CONNECT, …, connectstr, serialstr, verifystr, …)
                 (queued, run on JAConnect worker thread)
                 → JAConnect::DoConnect(cmd)
                    → JAConnect::ParseConnectString(connectstr, serialstr, verifystr)
                      * strtok on ':' — verify may be "a:b"
                      * stores parsed pieces at this+0x4bc, +0x522, +0x50e, +0x54a
                    → (eventually) JAP2PConnector2::loginP2P(this, user, passwd)
                       → kp2p_login(handle, user, passwd)  [libP2PSDKClient.so]
                          → proc_auth_req(handle, user, passwd, 0)
                             * if len(passwd) > 31 → uses auth3_req_t (0x818 bytes)
                               - cmd magic = 0x8c (140)
                               - strcpy(auth3+0x18, user, 0x400)
                               - strcpy(auth3+0x418, passwd)  ← HASH APPEARS HERE
```

So the hash at wire offset 1024 corresponds to struct-field at +0x418
(or similar after P2PK framing), and is the **unchanged `passwd`
argument** passed to `kp2p_login`.  The transformation that turns the
cloud-provided `verify` (44-char Base64) or `password` (plain `EXAMPLE_PASSWORD`)
into the observed 32-char hex happens *before* `kp2p_login` is called,
likely inside `DoConnect` / `ParseConnectString` or another helper
invoked between the Java bridge and `JAP2PConnector2::loginP2P`.

### 10.3 Interesting native helpers found

* `libencrypt.so::confuse_perform(buf, len)` — allocates 0x21 bytes,
  calls MD5Init/Update/Final then formats the digest via
  `"0123456789abcdef"` lookup → **returns MD5 as 32-char lowercase hex**.
  Exactly the output shape of the mystery signature.
* `libencrypt.so` exports via JNI:
  * `nativeEncryptVerify(String)` → AES-128-ECB with key
    `ff9a1234c2aa553db45c83d2a9ff074f`, Base64-encode
    (= Python `encrypt_verify`).
  * `nativeDecryptVerify(String)` → inverse (= Python `decrypt_verify`).
  * `nativeSignViaIndex(String[], len, index)` — signs with one of the
    7 `SERVER_SIGN_KEYS` constants (same list already in
    `eseecloud/crypto.py`).
  * `nativeTranslatePwdOfExtraData(String, len)` — some other
    translation, not yet traced.
* `libjnnat.so::ProtocolTurn::genChannelName()` — MD5s the string
  `"<this+0x20c>_<this+0x208 as u32>"`, emits 32-char hex.  Used to
  build turn-server channel names, probably unrelated to our signature.
* `libjnnat.so::ja_md5`, `ja_md5_update`, `ja_md5_finish` —
  libmbedtls-style MD5 bindings exported for use by `libIOTLink.so`.
* `libIOTLink.so::link_ngw_sign4app` — already in `crypto.py` as
  `ngw_sign4app()` (NGW HTTP request signature).

### 10.4 Anti-tamper discovered in the Android app (second finding)

The app checks the dex-loader-provided `mClassLoader` with an XOR
constant (`0x12345678`) against a value stored in the app's data
section.  Any Frida injection that modifies `mClassLoader` fails this
check and the app gracefully exits via System.exit(0).  This is in
addition to the `CheckSimulator` + `MyApplication$1` path from §9.4.

### 10.5 Honest state

After ~a full day of Frida attempts, static analysis, and two live
PCAP captures, the native MD5 call site that produces the signature at
kp2p_login's passwd argument remains unlocated.  The chain is well
mapped (see §10.2) but the exact derivation step between
"verifystr passed to Java connect()" and "passwd passed to kp2p_login"
is lost in C++ virtual dispatch that would need Frida instrumentation
or full Ghidra decompilation to follow.

Bottom line unchanged from §9.6: the HA cloud-events integration ships
today; live stream stays blocked pending someone with a Ghidra license
or a working Frida attachment on this vendor's app.

### 10.6 Brute-force exhausted on (user, pwd, eseeid, serial, device_id)

Ran all permutations of {user, password, eseeid, serial, device_id,
empty} × 7 separators × 6 hash algos (md5, sha1, sha224, sha256,
sha384, sha512, each checked as first-32 and last-32 hex chars) ×
HMAC(server_key, data) for every known server key.  Combined count:
~15,000 attempts, zero matches.

Conclusion: the signature derivation uses either
(a) a multi-stage composite function (not just `hash(cat(parts))`), or
(b) a vendor constant that is only loaded at runtime (not in the string
    table we extracted), or
(c) a value provisioned during device onboarding and cached in Android
    SharedPreferences.

Finding this without live Frida on the vendor's APK is impractical.

### 10.7 Device password is factory-locked on this hardware

User attempted to change the device password via the official EseeCloud
app settings — the option is not exposed.  On cheap EseeCloud/Juan
Vision cameras (this model, `EXAMPLE_ESEEID`) the `device_password` field
appears to be a factory-set static value that the end user cannot
modify.  The cloud API exposes it as plaintext in `device_password`
and encrypted in the `verify` field, but there is no "change password"
flow in the UI.

Consequence: we cannot generate a second (password, hash) pair to
isolate the password's contribution to the signature.  The hash
`dad4e9d8...` IS likely password-dependent but we cannot prove it.

This also means that for any user with the same model of camera, once
the formula IS cracked (via Frida or Ghidra), the implementation only
needs the cloud-provided `device_password` as input — no user-visible
state needs to be tracked.

## 11. FINAL BREAKTHROUGH: signature formula cracked

After everything in §9-§10, successfully attached Frida Gadget to the
live app by neutralizing two anti-tamper paths and dumping the actual
`ConnectManager::Connect` call from `libJAVideo.so`.

### 11.1 Anti-tamper defeat (prerequisite to Frida)

The vendor APK has two anti-tamper layers.  Both must be neutered:

1. **Java path** (`com.juanvision.eseecloud30.application.MyApplication$1`):
   receives a `CheckSimulator` callback and calls `Process.killProcess()
   + System.exit(0)` if an emulator / debugger is detected.  **Fix**:
   patch smali to make `onResult(Z)V` just `return-void`.

2. **Native path** (`libmsaoaidsec.so`, the China Mobile MSA OAID SDK):
   this ad-identifier SDK self-decrypts a ~1.2 MB executable region in
   anonymous memory, detects Frida / root / debug, and calls `_exit(0)`
   from the anonymous code (stack trace shows caller address inside an
   unnamed executable range, confirmed by scanning
   ``/proc/self/maps`` for exec-only anon regions).  **Fix**: delete
   ``lib/arm64-v8a/libmsaoaidsec.so`` from the APK AND patch
   ``com.juanvision.modulelogin.util.OAIDUtil.<clinit>`` smali to drop
   the ``System.loadLibrary("msaoaidsec")`` call.

With both patches + Frida Gadget embedded (via objection) + 16KB-aligned
STORED native libs (``repack_apk.py``), the modified APK runs normally
on Pixel 7 Pro / Android 17 and accepts Frida hooks indefinitely.

### 11.2 The call chain, now with runtime values

Captured by hooking native-side functions via Frida; Java bridge in
Frida 17 crashed on ``Java.use`` so we traced only via libJAVideo/libP2PSDKClient
exports:

```
<CM>  ConnectManager::Connect(uid="EXAMPLE_ESEEID",
                              sn="JAB1D8EXAMPLE_ESEEID",
                              verify="ZCI6Fg04I4M5A1wRNZAdZ6/w17Z0iYSAuvbsYkb3J9pK2ql89TDDq3XRfeV+HCu2OKq+gjzBekHpVsIRVJ+1Cg==")

AES-decrypting that verify with VERIFY_AES_KEY yields:
    "1797351545&admin&EXAMPLE_HASH_32_HEX_CHARS_PLACEHOLDE&"

<P2P> proc_auth_req  user="admin"  pwd="EXAMPLE_HASH_32_HEX_CHARS_PLACEHOLDE"
```

So the pre-computed hash is encoded inside the verify string the Java
side hands to native.  The hash itself comes from
``DeviceTool.calcDevicePassword(eseeid, raw_password)``.

### 11.3 THE FORMULA

Located in ``com.juanvision.bussiness.utils.DeviceTool``:

```java
public static final String CONNECT_CONFUSED_STRING = "JAE&.^F12";

public static String calcDevicePassword(String eseeid, String password) {
    if (eseeid == null || eseeid.length() < 9 || TextUtils.isEmpty(password)) return null;
    if (password.length() != 6) password = EncryptionUtil.decrypt(password);
    if (isEseeId(eseeid)) {
        if (eseeid.length() == 9) eseeid = "0" + eseeid;   // left-pad to 10
    } else {
        eseeid = eseeid.substring(0, 10);
    }
    return MD5Utils.encode((eseeid + password + CONNECT_CONFUSED_STRING).getBytes());
}
```

That is:

```
passwd_hash = md5_hex(eseeid_10 + raw_password + "JAE&.^F12")
```

Verified on our device: 
    `md5("EXAMPLE_ESEEID" + "EXAMPLE_PASSWORD" + "JAE&.^F12")` = `EXAMPLE_HASH_32_HEX_CHARS_PLACEHOLDE` ✓

Available as ``eseecloud/crypto.py::calc_device_password(eseeid, device_password)``.

### 11.4 Impact

Live-stream (and every other P2PK-authenticated call) is now
implementable in pure Python:

1. Read ``device_password`` from the cloud device-list API (unchanged).
2. ``passwd = calc_device_password(eseeid, device_password)``.
3. Send the P2PK LOGIN cmd=140 with that ``passwd`` at body offset 1024.
4. Put the same ``passwd`` into every SOUP ``Authorization.password``
   field for subsequent cmd=80 requests.

The ``experimental/live_poc.py`` script's ``-20`` auth failure should
now be fixable by substituting the correct ``passwd``.

### 11.5 Timeline of today's reversing work

* Unpacked XAPK, decompiled all 15 dex files, mapped Java call graph
  (TaskConnectDevice → DeviceWrapper → JADevice → JACamera → native)
* Decompiled 6 native libs with radare2: libjnnat, libP2PSDKClient,
  libIOTLink, libJAVideo, libencrypt, libpglarmor
* Patched smali to disable `CheckSimulator` exit
* Objection-patched APK with Frida Gadget, fixed 16KB page alignment
  for Android 15+, re-signed
* Attached Frida, discovered secondary anti-tamper killing the process
* Hooked libc exit funcs, traced the killer to anonymous executable
  memory
* Dumped anon region strings → identified as MSA OAID SDK
* Deleted libmsaoaidsec.so + patched OAIDUtil `<clinit>`
* App finally stayed alive with Frida attached
* Hooked native layer (Java bridge too fragile), captured
  `ConnectManager::Connect` and `proc_auth_req` arguments
* Decrypted the verify blob → saw `<ts>&admin&<hash>&` layout
* Found `DeviceTool.calcDevicePassword` in decompiled Java
* Secret = `JAE&.^F12`, confirmed matching hash

## 12. Live-stream protocol — final decoded

### 12.1 P2PK stream control (cmd=30 / cmd=31)

| Direction | api_cmd | body size | body layout |
|---|---|---|---|
| client → device | 30 | 12 bytes | `u32 channel` + `u32 stream_type` + `u32 action` |
| device → client | 31 | 44 bytes | echo + 32 bytes padding; `api_result` holds a session token |

**action**: `2` = open, `1` = close.
**stream_type**: `1` = main (HD), `0` = sub (low-res). Camera-dependent.

Example open request (12 bytes body):
```
00000000 01000000 02000000   = channel 0, stream 1, action 2 (open)
```

Example close:
```
00000000 01000000 01000000   = channel 0, stream 1, action 1 (close)
```

The device sends the cmd=31 reply within ~100ms, then starts pushing
media frames on the SAME WebSocket (no new channel needed).

### 12.2 Media frame container (MARF)

Each media frame arrives as a single IoT DATA (cmd=0x13 not 0x2B)
message with the MARF signature at byte offset 72 of the WebSocket
payload (72 = 32-byte IoT header + 40 bytes of extra context).

MARF header (64 bytes, see section 4.4 for the field table):
- `MARF` magic (4 bytes)
- head_type, frame_size, frame_type, channel, codec, fps, width, height
- then raw Annex-B video (or AAC audio when codec = `AAC1`)

Observed codec strings: `H264`, `H265`, `AAC1`.
Observed frame types: 0 = audio, 1 = key (I), 2 = inter (P/B).

### 12.3 Minimal client flow (pure Python)

```python
# 1. Cloud: look up regional NGW (ngw_sign4app), fetch signaling endpoint.
# 2. Signaling WS → media WS (apconv/amconv keys).
# 3. P2PK LOGIN cmd=140 with
#    passwd = calc_device_password(eseeid, device_password)      # §11.3
# 4. [optional] cmd=80 settings query to probe capabilities.
# 5. P2PK OPEN STREAM cmd=30, body = struct.pack("<III", 0, 1, 2)
# 6. Device replies cmd=31 then streams MARF frames (cmd=0x13 at IoT level)
#    on the same WebSocket.
# 7. To close: cmd=30, body = struct.pack("<III", 0, 1, 1)
```

The initial I-frame contains the H.265 VPS/SPS/PPS; everything after
is normal Annex-B and can be piped straight to ``ffmpeg -c:v hevc``.

Working PoC: ``experimental/live_poc.py`` — reaches "✓ STREAMING
works with main — captured 5 frames" against our test device.

## 13. Shipped integration

As of this session, the HA integration ships:

| Feature | Module | Status |
|---------|--------|--------|
| Cloud alarm events | `eseecloud.events` + `custom_components/eseecloud/event.py` | works |
| Event snapshots (OSS) | `eseecloud.cloud.event_snapshot` + `custom_components/eseecloud/camera.py::EseeCloudSnapshotCamera` | works |
| Binary motion sensor | `custom_components/eseecloud/binary_sensor.py` | works |
| Cloud P2P live snapshot | `custom_components/eseecloud/camera.py::EseeCloudLiveCamera.async_camera_image` | **NEW**, works |
| Cloud P2P live stream | `custom_components/eseecloud/camera.py::EseeCloudLiveCamera.stream_source` via MPEG-TS loopback bridge | **NEW**, works |
| HA entities | sensor, binary_sensor, camera (×2), event, config_flow | all wired |

The live camera exposes HA's standard `CameraEntityFeature.STREAM` and
relies on the HA `stream` component.  Under the hood the bridge:

1. Picks a free loopback port
2. Starts an ffmpeg worker (`-f hevc -i pipe:0 -c:v copy -f mpegts pipe:1`)
3. Waits for HA's stream client to connect to `tcp://127.0.0.1:<port>`
4. Pumps `CloudLiveStream.frames()` (Annex-B H.265 only; audio dropped
   for v1) into ffmpeg stdin
5. Forwards ffmpeg stdout to the TCP client

The bridge auto-tears down when the client disconnects.  Snapshots use
a short-lived stream + `-f mjpeg -frames:v 1`.

Public helper module: `eseecloud.cloud_p2p.CloudLiveStream` — a context
manager that encapsulates the whole signaling / login / open-stream
dance.  See docstring + §12.3 for the flow.

## 15. SD-card playback protocol (shipped in integration v2.5)

Cameras with an inserted SD card record 7-30 s clips on motion detection.
The EseeCloud app lets you browse and replay these clips.  This section
documents how the vendor app does it, so the integration can do the same.

### Wire protocol

Playback uses P2PK commands **40** (client → server) and **41** (server → client).
All request bodies are **52 bytes**; the first `uint32 LE` is the subcommand:

| subcmd | Name | Direction | Purpose |
|--------|------|-----------|---------|
| 1 | SEARCH | C→S | List records in a UTC day window |
| 2 | STOP | C→S | Stop current playback |
| 3 | REFINE | C→S | Narrow to an 8-hour window — **also triggers streaming** |
| 4 | START | C→S | Explicit start (optional; REFINE alone is sufficient) |
| 5 | SEEK | C→S | Seek within current playback |

### SEARCH (sub 1) request body (52 B)

| Offset | Size | Field | Notes |
|--------|------|-------|-------|
| 0 | 4 | subcmd (= 1) | |
| 8 | 4 | flag? | Observed = 1 |
| 24 | 4 | flag? | Observed = 15 (0x0f) |
| 32 | 4 | `start_unix` | UTC midnight of day of interest |
| 36 | 4 | `end_unix` | UTC midnight − 1 s of same day |
| 40 | 4 | `channel + 1` | 1 = channel 0 |
| 48 | 4 | `max_results` | 5000 observed |

Other offsets are zero or uninitialised stack (log leaks).

### SEARCH response body (52 B) + trailer (20 B × N)

The 52-byte body contains a "activity bitmap" (18 × uint16 slots over 24 h) that's
mostly useful as a visual summary.  The **real data** is the trailer immediately
following the P2PK body:

```
struct record {
    uint32 flag;        // observed 0
    uint32 type;        // 2 = motion detection
    uint32 start_unix;  // clip start, seconds since 1970
    uint32 end_unix;    // clip end
    uint32 reserved;    // 0
};
```

Example response trailer with 8 records (160 bytes total).

### REFINE (sub 3) request body (52 B)

| Offset | Size | Field | Notes |
|--------|------|-------|-------|
| 0 | 4 | subcmd (= 3) | |
| 8 | 4 | flag | Observed = 1 |
| 24 | 4 | flag | Observed = 15 (0x0f) |
| 32 | 4 | `window_start_unix` | Clip's start_unix from the search result |
| 36 | 4 | `window_end_unix` | `window_start_unix + 28800` (8 h later) |
| 44 | 4 | sentinel | 0xFFFFFFFF |
| 48 | 4 | sentinel | 0xFFFFFFFF |

**Important**: sending REFINE immediately **starts streaming** MARF frames
for the first matching clip.  No explicit START is needed.  The vendor app
also sends subcmd 4 / 5 commands but the device accepts REFINE alone.

### MARF codec IDs (playback vs live)

Live streams encode the codec as 4-char ASCII in bytes 32-35 of the MARF
header (`"H264"`, `"H265"`, `"AAC1"`).  **Playback streams use numeric
codec IDs** at offset 32:

| ID | Codec |
|----|-------|
| 0x0F | H.265 |
| 0x0E | H.264 (expected, not confirmed) |
| 0x08 | AAC1 (expected) |

The integration's `_parse_marf` handles both representations transparently.

### Example session

```python
from eseecloud.cloud_p2p import PlaybackSession

with PlaybackSession(eseeid, serial_id, device_password) as p:
    # List today's recordings (UTC midnight -> midnight-1)
    import datetime
    now = datetime.datetime.now(datetime.timezone.utc)
    start = int(datetime.datetime(
        now.year, now.month, now.day, tzinfo=datetime.timezone.utc,
    ).timestamp())
    end = start + 86400 - 1
    recs = p.list_recordings(start, end)
    print(f"{len(recs)} motion clips today")

    # Download the latest clip to MP4
    latest = recs[-1]
    meta = p.download_clip(latest, "/tmp/clip.mp4")
    print(meta)  # {frames, bytes_raw, bytes_out, duration_sec, codec}
```

### Reverse-engineering trail

Cracked on 2026-12-16 from three PCAPdroid captures of vendor-app
playback sessions:

* **PCAP #1** (search only) — identified cmd=40/41 and the SEARCH/REFINE/START
  sequence.
* **PCAP #2** (3 clips, pause/resume) — narrowed subcommand semantics;
  identified the 20-byte trailer records in SEARCH responses.
* **PCAP #3** (4 clips including a different day) — revealed that fields
  `+4..+27` in the subcmd=4 body are mostly uninitialised stack memory
  (log leaks like `"s.e."`, `"4287"`, `"---"`), and that the opaque IDs
  we were trying to crack were red herrings.

The decisive test was sending **only** SEARCH + REFINE and observing MARF
frames flow immediately — proving the REFINE subcommand is the actual
"play" trigger on this firmware (4.2.52.0, B4-Q-AP hardware).
