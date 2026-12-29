"""Encrypted `play/v2` client for MovieBox H5 streams.

The legacy `/subject/play` endpoint returns a ~23s upgrade-notice decoy MP4 for
anonymous clients. The official web player uses `/subject/play/v2`, which
negotiates an ephemeral ECDH P-256 session, signs query parameters with
HMAC-SHA256, and returns an AES-256-GCM encrypted payload containing the real
full-length streams.
"""

import base64
import hashlib
import hmac
import json
import secrets
import struct
import time
from urllib.parse import quote

import httpx

from . import state
from .exceptions import MovieboxError

try:
    from Crypto.Cipher import AES
except ImportError:  # pragma: no cover - depends on environment
    AES = None

# NIST P-256 (secp256r1) domain parameters
_P = 0xFFFFFFFF00000001000000000000000000000000FFFFFFFFFFFFFFFFFFFFFFFF
_A = _P - 3
_GX = 0x6B17D1F2E12C4247F8BCE6E563A440F277037D812DEB33A0F4A13945D898C296
_GY = 0x4FE342E2FE1A7F9B8EE7EB4A7C0F9E162BCE33576B315ECECBB6406837BF51F5
_N = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551

_RETRY_REASONS = {"KEY_MISSING", "KEY_EXPIRED_OR_NOT_FOUND", "IP_MISMATCH"}


def _b64u_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _b64u_decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _hkdf_sha256(ikm: bytes, salt: bytes, info: bytes, length: int = 32) -> bytes:
    prk = hmac.new(salt or b"\x00" * 32, ikm, hashlib.sha256).digest()
    okm = b""
    prev = b""
    counter = 1
    while len(okm) < length:
        prev = hmac.new(prk, prev + info + bytes([counter]), hashlib.sha256).digest()
        okm += prev
        counter += 1
    return okm[:length]


def _u32(n: int) -> bytes:
    return struct.pack(">I", n)


def _lp(text: str) -> bytes:
    raw = text.encode("utf-8")
    return _u32(len(raw)) + raw


def _point_add(p1, p2):
    if p1 is None:
        return p2
    if p2 is None:
        return p1
    x1, y1 = p1
    x2, y2 = p2
    if x1 == x2 and (y1 + y2) % _P == 0:
        return None
    if x1 == x2 and y1 == y2:
        m = ((3 * x1 * x1 + _A) * pow(2 * y1, -1, _P)) % _P
    else:
        m = ((y2 - y1) * pow((x2 - x1) % _P, -1, _P)) % _P
    x3 = (m * m - x1 - x2) % _P
    y3 = (m * (x1 - x3) - y1) % _P
    return (x3, y3)


def _point_mul(k: int, pt):
    result = None
    addend = pt
    while k:
        if k & 1:
            result = _point_add(result, addend)
        addend = _point_add(addend, addend)
        k >>= 1
    return result


class PlaySession:
    def __init__(self, kid: str, site: str, expires_at: float, offset_ms: float, aes_key: bytes, sign_key: bytes):
        self.kid = kid
        self.site = site
        self.expires_at = expires_at
        self.offset_ms = offset_ms
        self.aes_key = aes_key
        self.sign_key = sign_key

    def is_valid(self, margin_seconds: float = 30.0) -> bool:
        return time.time() + margin_seconds < self.expires_at


async def _negotiate_session(client: httpx.AsyncClient, origin: str, headers: dict) -> PlaySession:
    if AES is None:
        raise MovieboxError("pycryptodome is required for play/v2 decryption", status_code=500)

    priv = (int.from_bytes(secrets.token_bytes(32), "big") % (_N - 1)) + 1
    px, py = _point_mul(priv, (_GX, _GY))
    raw_pub = b"\x04" + px.to_bytes(32, "big") + py.to_bytes(32, "big")
    pub_b64u = _b64u_encode(raw_pub)

    url = f"{origin.rstrip('/')}/wefeed-h5api-bff/play/crypto/session"
    req_headers = {**headers, "Accept": "application/json", "Content-Type": "application/json"}
    try:
        resp = await client.post(url, json={"v": 1, "client_public_key": pub_b64u}, headers=req_headers)
        body = resp.json()
    except (httpx.HTTPError, ValueError) as e:
        raise MovieboxError(f"play session negotiation failed: {type(e).__name__}", status_code=502) from e

    crypto = (body.get("crypto") or {}) if isinstance(body, dict) else {}
    if resp.status_code != 200 or body.get("code") != 0 or crypto.get("status") != "ok":
        raise MovieboxError(
            f"play session rejected (HTTP {resp.status_code}): {str(body)[:200]}",
            status_code=502,
        )

    try:
        salt = _b64u_decode(crypto["salt"])
        spub = _b64u_decode(crypto["server_public_key"])
        sx = int.from_bytes(spub[1:33], "big")
        sy = int.from_bytes(spub[33:65], "big")
        shared_x, _ = _point_mul(priv, (sx, sy))
        shared = shared_x.to_bytes(32, "big")

        kid = crypto["kid"]
        site = crypto["site"]
        aes_info = json.dumps(["wefeed-play", 1, kid, site], separators=(",", ":")).encode("utf-8")
        sign_info = json.dumps(["wefeed-play-sign", 1, kid, site], separators=(",", ":")).encode("utf-8")
        aes_key = _hkdf_sha256(shared, salt, aes_info, 32)
        sign_key = _hkdf_sha256(shared, salt, sign_info, 32)

        server_time = float(crypto.get("server_time") or body.get("server_time") or time.time())
        if server_time > 1e11:
            server_time /= 1000.0
        offset_ms = server_time * 1000.0 - time.time() * 1000.0

        expires_at = float(crypto["expires_at"])
        if expires_at > 1e11:
            expires_at /= 1000.0
    except (KeyError, TypeError, ValueError) as e:
        raise MovieboxError("invalid play session crypto payload", status_code=502) from e

    return PlaySession(kid, site, expires_at, offset_ms, aes_key, sign_key)


async def _get_session(client: httpx.AsyncClient, origin: str, headers: dict, force_new: bool) -> PlaySession:
    async with state.play_session_lock:
        cached = state.play_sessions.get(origin)
        if not force_new and cached is not None and cached.is_valid():
            return cached
        session = await _negotiate_session(client, origin, headers)
        state.play_sessions[origin] = session
        return session


def _build_fingerprint(page_url: str) -> str:
    payload = {
        "v": 1,
        "d": {
            "h": 8, "m": 8, "s": [1920, 1080], "t": "Asia/Colombo",
            "l": ["en-US", "en"], "p": "Win32", "w": False,
        },
        "e": {"c": "u", "g": "u", "a": "u"},
        "url": page_url,
        "pId": "ssr-movieboxId",
    }
    return _b64u_encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))


async def fetch_play_v2(
    client: httpx.AsyncClient,
    origin: str,
    entries: list[tuple[str, str]],
    headers: dict,
) -> tuple[int, dict]:
    """Call `/subject/play/v2` and return `(http_status, parsed_body)`.

    On success, `parsed_body` is `{"code": 0, "data": <decrypted dict>}`.
    """
    params = list(entries)
    if not any(k == "streamSignType" for k, _ in params):
        params.append(("streamSignType", "1"))

    safe_chars = "-_.!~*'()"
    query = "&".join(
        f"{quote(str(k), safe=safe_chars)}={quote(str(v), safe=safe_chars)}"
        for k, v in params
    )
    url = f"{origin.rstrip('/')}/wefeed-h5api-bff/subject/play/v2?{query}"

    last_reason = None
    for attempt in range(2):
        session = await _get_session(client, origin, headers, force_new=(attempt > 0))

        req_id = _b64u_encode(secrets.token_bytes(16))
        ts = str(int((time.time() * 1000.0 + session.offset_ms) // 1000))
        sorted_entries = sorted(params, key=lambda kv: kv[0])
        buf = b"wefeed-play-sign-v1" + _u32(len(sorted_entries))
        for k, v in sorted_entries:
            buf += _lp(str(k)) + _lp(str(v))
        buf += _lp(session.kid) + _lp(req_id) + _lp("1") + _lp(ts)
        sig = _b64u_encode(hmac.new(session.sign_key, buf, hashlib.sha256).digest())

        req_headers = {
            **headers,
            "X-Play-Fingerprint": _build_fingerprint(headers.get("Referer", origin)),
            "X-Play-Key-Id": session.kid,
            "X-Play-Request-Id": req_id,
            "X-Play-Sign-Version": "1",
            "X-Play-Timestamp": ts,
            "X-Play-Signature": sig,
        }

        try:
            resp = await client.get(url, headers=req_headers)
        except httpx.HTTPError as e:
            raise MovieboxError(f"play/v2 request failed: {type(e).__name__}", status_code=502) from e

        try:
            body = resp.json()
        except ValueError as e:
            raise MovieboxError(f"play/v2 non-JSON response (HTTP {resp.status_code})", status_code=502) from e

        if not isinstance(body, dict):
            return resp.status_code, {"code": -1}

        reason = body.get("reason") or body.get("message")
        if attempt == 0 and reason in _RETRY_REASONS:
            last_reason = reason
            continue

        if resp.status_code < 200 or resp.status_code >= 300 or body.get("code") != 0:
            return resp.status_code, body

        enc = body.get("data")
        if isinstance(enc, dict) and enc.get("iv") and enc.get("ciphertext"):
            if AES is None:
                raise MovieboxError("pycryptodome is required for play/v2 decryption", status_code=500)
            try:
                iv = _b64u_decode(enc["iv"])
                ct_full = _b64u_decode(enc["ciphertext"])
                aad = json.dumps([1, session.kid, session.site, req_id], separators=(",", ":")).encode("utf-8")
                cipher = AES.new(session.aes_key, AES.MODE_GCM, nonce=iv)
                cipher.update(aad)
                plain = cipher.decrypt_and_verify(ct_full[:-16], ct_full[-16:])
                return resp.status_code, {"code": body["code"], "data": json.loads(plain.decode("utf-8"))}
            except (ValueError, KeyError, TypeError) as e:
                if attempt == 0:
                    last_reason = "DECRYPT_FAILED"
                    continue
                raise MovieboxError("play/v2 response decryption failed", status_code=502) from e

        return resp.status_code, body

    return 502, {"code": -1, "message": last_reason or "play/v2 failed"}
