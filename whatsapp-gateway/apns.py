"""
apns.py — Apple alerts for the PhiXtra iPhone app (2 Dec 2026).

iPhones don't get browser (web push) alerts inside an app, so the gateway
sends straight to Apple's notification service for devices the iPhone app
registered (push_devices rows whose endpoint is "apns:<device token>").
Same alerts, same wording, same people as push_notify.py.

Env (gateway .env), from the Apple Developer account › Keys:
  APNS_KEY_ID      the key's 10-character ID
  APNS_TEAM_ID     the developer account's Team ID
  APNS_KEY_FILE    path to the AuthKey_XXXX.p8 file (chmod 600)
  APNS_BUNDLE_IDS  apps this server may alert, comma separated
                   (default com.phixtra.app; dev server: com.phixtra.app.staging)
Nothing is sent until all of these are set.
"""

import json
import os
import threading
import time

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

_HOSTS = {"production": "https://api.push.apple.com",
          "sandbox": "https://api.sandbox.push.apple.com"}
# Apple's answers that mean this device token will never work again.
_GONE = {"BadDeviceToken", "Unregistered", "DeviceTokenNotForTopic", "ExpiredToken"}

_lock = threading.Lock()
_jwt_cache = {"token": "", "made": 0.0}
_client = None


def _cfg():
    return (os.getenv("APNS_KEY_ID", "").strip(), os.getenv("APNS_TEAM_ID", "").strip(),
            os.getenv("APNS_KEY_FILE", "").strip())


def bundle_ids() -> set:
    raw = os.getenv("APNS_BUNDLE_IDS", "com.phixtra.app")
    return {b.strip() for b in raw.split(",") if b.strip()}


def enabled() -> bool:
    key_id, team_id, path = _cfg()
    return bool(key_id and team_id and path and os.path.isfile(path))


def _b64(data: bytes) -> str:
    import base64
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _jwt() -> str:
    """Apple wants a new signed token at most every 60 minutes and at least
    every 20; reuse one for 40 minutes."""
    with _lock:
        if _jwt_cache["token"] and time.time() - _jwt_cache["made"] < 40 * 60:
            return _jwt_cache["token"]
        key_id, team_id, path = _cfg()
        with open(path, "rb") as f:
            key = serialization.load_pem_private_key(f.read(), password=None)
        now = int(time.time())
        head = _b64(json.dumps({"alg": "ES256", "kid": key_id}, separators=(",", ":")).encode())
        body = _b64(json.dumps({"iss": team_id, "iat": now}, separators=(",", ":")).encode())
        der = key.sign(f"{head}.{body}".encode(), ec.ECDSA(hashes.SHA256()))
        r, s = decode_dss_signature(der)
        sig = _b64(r.to_bytes(32, "big") + s.to_bytes(32, "big"))
        _jwt_cache.update(token=f"{head}.{body}.{sig}", made=time.time())
        return _jwt_cache["token"]


def _http() -> httpx.Client:
    global _client
    with _lock:
        if _client is None:
            _client = httpx.Client(http2=True, timeout=10)
        return _client


def token_ok(token: str) -> bool:
    return bool(token) and len(token) <= 200 and all(c in "0123456789abcdefABCDEF" for c in token)


def send(token: str, env: str, bundle_id: str, *, title: str, body: str, url: str,
         thread: str = "", badge=None) -> tuple:
    """One alert to one iPhone. Returns (ok, gone, error). Never raises."""
    if not enabled():
        return False, False, "Apple alerts not set up on this server"
    if not token_ok(token):
        return False, True, "bad device token"
    if bundle_id not in bundle_ids():
        return False, False, f"app {bundle_id} not allowed on this server"
    aps = {"alert": {"title": title, "body": body}, "sound": "default"}
    if thread:
        aps["thread-id"] = thread[:64]          # stacks alerts per chat on the lock screen
    if badge is not None:
        aps["badge"] = max(0, int(badge))       # red number on the app icon
    payload = {"aps": aps, "url": url}
    host = _HOSTS.get(env or "production", _HOSTS["production"])
    try:
        resp = _http().post(
            f"{host}/3/device/{token}",
            content=json.dumps(payload, separators=(",", ":")).encode(),
            headers={"authorization": "bearer " + _jwt(),
                     "apns-topic": bundle_id,
                     "apns-push-type": "alert",
                     "apns-priority": "10",
                     "apns-expiration": str(int(time.time()) + 6 * 3600)})
    except Exception as e:
        return False, False, f"{type(e).__name__}: {e}"[:300]
    if resp.status_code == 200:
        return True, False, ""
    try:
        reason = (resp.json() or {}).get("reason", "")
    except Exception:
        reason = resp.text[:120]
    if reason in ("ExpiredProviderToken", "InvalidProviderToken"):
        with _lock:
            _jwt_cache["token"] = ""
    gone = resp.status_code == 410 or reason in _GONE
    return False, gone, f"{resp.status_code} {reason}"[:300]
