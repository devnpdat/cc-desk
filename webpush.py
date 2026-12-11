"""Web Push cho CC Desk (thay Telegram): VAPID + mã hoá aes128gcm (RFC 8291/8292), chỉ dùng stdlib + cryptography.

Khoá VAPID: ~/.ccdesk/vapid.pem (tạo 1 lần). Danh sách máy nhận: ~/.ccdesk/push-subs.json.
"""
import base64
import hashlib
import hmac
import json
import os
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlparse

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

DIR = Path.home() / ".ccdesk"
KEY_FILE = DIR / "vapid.pem"
SUBS_FILE = DIR / "push-subs.json"
LOG = []  # 20 lần gửi gần nhất
LAST_ERR = [""]
_lock = threading.Lock()


def b64u(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def unb64u(s):
    s = s.strip()
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _raw_pub(pub):
    return pub.public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)


def vapid_key():
    if KEY_FILE.exists():
        return serialization.load_pem_private_key(KEY_FILE.read_bytes(), None)
    k = ec.generate_private_key(ec.SECP256R1())
    DIR.mkdir(parents=True, exist_ok=True)
    KEY_FILE.write_bytes(k.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                         serialization.NoEncryption()))
    os.chmod(KEY_FILE, 0o600)
    return k


def public_key():
    return b64u(_raw_pub(vapid_key().public_key()))


def load_subs():
    try:
        return json.loads(SUBS_FILE.read_text())
    except (OSError, ValueError):
        return []


def save_subs(subs):
    DIR.mkdir(parents=True, exist_ok=True)
    tmp = SUBS_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(subs, ensure_ascii=False, indent=1))
    os.chmod(tmp, 0o600)
    tmp.replace(SUBS_FILE)


def subscribe(sub, ua="", origin=""):
    ep = (sub or {}).get("endpoint", "")
    keys = (sub or {}).get("keys") or {}
    if not ep.startswith("https://") or not keys.get("p256dh") or not keys.get("auth"):
        raise ValueError("subscription không hợp lệ")
    with _lock:
        subs = [s for s in load_subs() if s.get("endpoint") != ep]
        subs.append({"endpoint": ep, "keys": {"p256dh": keys["p256dh"], "auth": keys["auth"]},
                     "ua": ua[:200], "origin": origin, "at": time.time()})
        save_subs(subs[-10:])
    return len(subs[-10:])


def unsubscribe(endpoint):
    with _lock:
        subs = load_subs()
        left = [s for s in subs if s.get("endpoint") != endpoint]
        save_subs(left)
    return len(subs) - len(left)


def _hkdf(salt, ikm, info, n):
    prk = hmac.new(salt, ikm, hashlib.sha256).digest()
    return hmac.new(prk, info + b"\x01", hashlib.sha256).digest()[:n]


def encrypt(payload, p256dh, auth, salt=None, eph=None):
    """RFC 8291 aes128gcm, 1 bản ghi."""
    ua_pub = unb64u(p256dh)
    secret = unb64u(auth)
    eph = eph or ec.generate_private_key(ec.SECP256R1())
    as_pub = _raw_pub(eph.public_key())
    shared = eph.exchange(ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), ua_pub))
    ikm = _hkdf(secret, shared, b"WebPush: info\x00" + ua_pub + as_pub, 32)
    salt = salt or os.urandom(16)
    cek = _hkdf(salt, ikm, b"Content-Encoding: aes128gcm\x00", 16)
    nonce = _hkdf(salt, ikm, b"Content-Encoding: nonce\x00", 12)
    ct = AESGCM(cek).encrypt(nonce, payload + b"\x02", None)
    return salt + (4096).to_bytes(4, "big") + bytes([len(as_pub)]) + as_pub + ct


def vapid_header(endpoint, sub_claim):
    u = urlparse(endpoint)
    head = b64u(json.dumps({"typ": "JWT", "alg": "ES256"}, separators=(",", ":")).encode())
    body = b64u(json.dumps({"aud": f"{u.scheme}://{u.netloc}", "exp": int(time.time()) + 12 * 3600,
                            "sub": sub_claim}, separators=(",", ":")).encode())
    k = vapid_key()
    der = k.sign(f"{head}.{body}".encode(), ec.ECDSA(hashes.SHA256()))
    r, s = decode_dss_signature(der)
    sig = b64u(r.to_bytes(32, "big") + s.to_bytes(32, "big"))
    return f"vapid t={head}.{body}.{sig}, k={b64u(_raw_pub(k.public_key()))}"


def send_one(sub, data, ttl=3600, opener=None):
    """Trả về mã HTTP (0 = lỗi mạng)."""
    body = encrypt(json.dumps(data, ensure_ascii=False).encode()[:3000], sub["keys"]["p256dh"], sub["keys"]["auth"])
    claim = sub.get("origin") if (sub.get("origin") or "").startswith("https://") else "https://ccdesk.app"
    req = urllib.request.Request(sub["endpoint"], data=body, method="POST", headers={
        "Content-Encoding": "aes128gcm", "Content-Type": "application/octet-stream", "TTL": str(ttl),
        "Urgency": "high", "Authorization": vapid_header(sub["endpoint"], claim)})
    try:
        if opener:
            cm = opener(req, timeout=15)
        else:  # Python python.org không có CA sẵn → dùng CA certifi/keychain như providers
            import providers
            cm = urllib.request.urlopen(req, timeout=15, context=providers.ssl_context())
        with cm as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code
    except OSError as e:
        LAST_ERR[0] = str(e)[:200]
        return 0


def push_all(data, opener=None, wait=False):
    """Gửi tới mọi máy đã đăng ký (luồng riêng); máy hết hạn (404/410) bị gỡ."""
    if opener is None and os.environ.get("CCDESK_NO_PUSH"):  # chạy test: không đẩy thật về điện thoại
        return 0
    subs = load_subs()
    if not subs:
        return 0

    def go():
        dead = []
        for s in subs:
            code = send_one(s, data, opener=opener)
            LOG.append({"at": time.time(), "code": code, "err": LAST_ERR[0] if code == 0 else "", "host": urlparse(s["endpoint"]).netloc, "title": data.get("title")})
            del LOG[:-20]
            if code in (404, 410):
                dead.append(s["endpoint"])
        for ep in dead:
            unsubscribe(ep)

    t = threading.Thread(target=go, daemon=True)
    t.start()
    if wait:
        t.join(30)
    return len(subs)


SW_JS = r"""// CC Desk service worker: nhận Web Push, bấm thông báo mở đúng phiên
self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", e => e.waitUntil(self.clients.claim()));
self.addEventListener("push", e => {
  let d = {};
  try { d = e.data ? e.data.json() : {}; } catch { d = {body: e.data && e.data.text()}; }
  const jobs = [self.registration.showNotification(d.title || "CC Desk", {
    body: d.body || "", tag: d.tag || undefined, renotify: !!d.tag, data: {url: d.url || "/"},
    icon: "/icon-192.png", badge: "/icon-192.png"})];
  if (self.navigator && navigator.setAppBadge && d.badge != null) jobs.push(navigator.setAppBadge(d.badge).catch(() => {}));
  e.waitUntil(Promise.all(jobs));
});
self.addEventListener("notificationclick", e => {
  e.notification.close();
  const url = new URL((e.notification.data && e.notification.data.url) || "/", self.location.origin).href;
  e.waitUntil((async () => {
    const all = await self.clients.matchAll({type: "window", includeUncontrolled: true});
    for (const c of all) {
      if (new URL(c.url).origin === self.location.origin) {
        c.postMessage({open: url});
        return c.focus();
      }
    }
    return self.clients.openWindow(url);
  })());
});
"""


PREFS_FILE = DIR / "push-prefs.json"


def prefs():
    try:
        return json.loads(PREFS_FILE.read_text())
    except (OSError, ValueError):
        return {}


def set_pref(k, v):
    d = prefs()
    d[k] = v
    DIR.mkdir(parents=True, exist_ok=True)
    tmp = PREFS_FILE.with_name(f".{PREFS_FILE.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        tmp.write_text(json.dumps(d))
        try:
            if PREFS_FILE.stat().st_mode & 0o777 == 0o600:
                os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, PREFS_FILE)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    return d
