import base64
import hashlib

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

JAPSS = "Japass^2>.j"
ESEE_CLOUD = "VeXbQtXsvjMtEf2ROq8i9xG3"
APP_BUNDLE = "Wa5sQRJYB9Fq4eKlm74GvpF7"
REAL_APP_BUNDLE = "pmcRczkOdz4SczkUdzwVdj4T"
CLIENT_SECRET = "8EIo3Sd814Nmbds8lAd7Jq90"

SERVER_SIGN_KEYS = (
    "fjklsd,.,ft",
    "928jkad1l3k>63by46izw5e",
    "JaSfe.?>pa",
    "8oi2j^d#98LIU23",
    "Japass^2>.j",
    "JApass>,.ltd",
    "HzK5rDs5sDc849BccEj4GwGz3RVxN7vQ",
)

KP2P_AES_KEY = b"~!JUAN*&Vision-="
VERIFY_AES_KEY = bytes.fromhex("ff9a1234c2aa553db45c83d2a9ff074f")

# Secret used by ``DeviceTool.calcDevicePassword`` to hash the 6-char
# factory device password before it's sent to the device over P2PK.  See
# docstring of ``calc_device_password()`` below.
CONNECT_CONFUSED_STRING = "JAE&.^F12"

# Secret used by link_ngw_sign4app (libIOTLink.so).  See docstring of
# ngw_sign4app() below.
NGW_SIGN_TEMPLATE = "9an-ngw$app&*{ts}"


def md5_hex(value: str) -> str:
    return hashlib.md5(value.encode("utf-8")).hexdigest()


def encode_with_key(index: int, *parts: str) -> str:
    buffer: list[str] = []
    appended = False
    for part in parts:
        if not part:
            continue
        buffer.append(part)
        if not appended and 0 <= index < len(SERVER_SIGN_KEYS):
            buffer.append(SERVER_SIGN_KEYS[index])
        appended = True
    return md5_hex("".join(buffer))


def verify_password_login(nonce: str, request_id: str, user: str) -> str:
    return encode_with_key(
        -1, nonce.upper(), user.upper(), request_id.upper(), JAPSS
    )


def verify_cloud(nonce: str, request_id: str, eseeid: str) -> str:
    return encode_with_key(
        -1, nonce.upper(), eseeid.upper(), request_id.upper(), ESEE_CLOUD
    )


def verify_indexed(nonce: str, request_id: str, index: int) -> str:
    return encode_with_key(index, nonce.upper(), request_id.upper())


def sign_params(params: dict, index: int, include_equals: bool = False) -> str:
    parts = []
    for key in sorted(params):
        value = "" if params[key] is None else str(params[key])
        parts.append(f"{key}={value}" if include_equals else f"{key}{value}")
    return encode_with_key(index, "".join(parts))


def aes_ecb_encrypt(data: bytes, key: bytes) -> bytes:
    encryptor = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
    return encryptor.update(data) + encryptor.finalize()


def aes_ecb_decrypt(data: bytes, key: bytes) -> bytes:
    decryptor = Cipher(algorithms.AES(key), modes.ECB()).decryptor()
    return decryptor.update(data) + decryptor.finalize()


def kp2p_login_field(value: str) -> bytes:
    plain = value.encode("utf-8")[:31].ljust(32, b"\x00")
    return aes_ecb_encrypt(plain, KP2P_AES_KEY)


def calc_device_password(eseeid: str, device_password: str) -> str:
    """Compute the P2PK ``passwd`` field from the factory device password.

    The 6-char ``device_password`` the cloud API returns (e.g. ``"EXAMPLE_PASSWORD"``)
    is NOT what gets sent to the camera.  The app runs it through
    ``com.juanvision.bussiness.utils.DeviceTool.calcDevicePassword`` first:

        passwd = md5(eseeid_10 + device_password + "JAE&.^F12")

    where ``eseeid_10`` is the eseeid left-padded to 10 chars with a
    leading ``'0'`` if it's only 9 chars.  This 32-char hex string is what
    the Android client passes as ``str2`` (password) to
    ``JAConnectorV2.nativeConnect`` and that ultimately shows up on the
    wire at offset 1024 of the kp2p_login2 body AND inside every SOUP
    ``Authorization.password`` field.

    Reversed by Frida-hooking ``ConnectManager::Connect`` on a real device
    after stripping ``libmsaoaidsec.so`` (the MSA OAID SDK) and patching
    ``MyApplication$1.onResult`` to defeat the anti-tamper checks that
    prevented Frida Gadget injection on the Play Store APK.
    """
    if len(eseeid) == 9:
        eseeid = "0" + eseeid
    return md5_hex(eseeid + device_password + CONNECT_CONFUSED_STRING)


def encrypt_verify(value: str) -> str:
    plain = value.encode("utf-8")
    size = 64 if len(plain) > 32 else 32
    return base64.b64encode(
        aes_ecb_encrypt(plain.ljust(size, b"\x00"), VERIFY_AES_KEY)
    ).decode("ascii")


def decrypt_verify(value: str) -> str:
    """Decrypt a cloud ``verify`` field (base64 AES-128-ECB) to plaintext.

    The cloud device listing returns each device with a ``verify`` string
    such as ``EXAMPLE_VERIFY_BASE64``.  Decrypting
    it with ``VERIFY_AES_KEY`` yields ``"<unix_ts>&<user>&<password>&"``,
    e.g. ``"EXAMPLE_TIMESTAMP&admin&EXAMPLE_PASSWORD&"``.  Reversed from the vendor app's
    ``VerifyDecode`` native routine.
    """
    plain = aes_ecb_decrypt(base64.b64decode(value), VERIFY_AES_KEY)
    return plain.rstrip(b"\x00").decode("utf-8", errors="replace")


def ngw_sign4app(
    *,
    ch_count: int,
    extconv: int,
    id_str: str,
    r: int,
    timestamp: int,
) -> str:
    """Reproduce ``link_ngw_sign4app`` from ``libIOTLink.so``.

    Required by ``ngw-cli-*.dvr163.com/address/clientV2``.  Reverse-engineered
    from the ARM64 symbol at VA 0x1b7c4; the two-round MD5 construction is
    unique to this vendor so there's no published reference.

    Algorithm (reproduces the native implementation exactly):

      1. ``query = f"ch_count={ch_count}&extconv={extconv}&id={id}&r={r}&timestamp={timestamp}".upper()``
      2. ``sign1 = md5_hex(query)``  (32 lowercase hex chars)
      3. ``slice = sign1[timestamp % 10 : timestamp % 10 + (timestamp // 10) % 10 + 1]``
      4. ``salted = slice + "9an-ngw$app&*" + str(timestamp)``
      5. ``sign = md5_hex(salted)``

    The secret string template and slice offsets are both baked into the
    binary; pass the same (ch_count, extconv, id_str, r, timestamp) you put
    on the wire or the server rejects with ``{"error":"003","message":"Sign error"}``.
    """
    query = (
        f"ch_count={ch_count}&extconv={extconv}&id={id_str}"
        f"&r={r}&timestamp={timestamp}"
    ).upper()
    sign1 = md5_hex(query)
    off = timestamp % 10
    n = (timestamp // 10) % 10 + 1
    salted = sign1[off : off + n] + NGW_SIGN_TEMPLATE.format(ts=timestamp)
    return md5_hex(salted)
