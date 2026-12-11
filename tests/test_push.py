"""Web Push: mã hoá aes128gcm giải ngược được, JWT VAPID ký đúng, gỡ máy hết hạn, tin báo → payload."""
import base64
import hashlib
import hmac
import json
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import webpush  # noqa: E402
from cryptography.hazmat.primitives import hashes, serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import ec  # noqa: E402
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature  # noqa: E402
from cryptography.hazmat.primitives.ciphers.aead import AESGCM  # noqa: E402


def hk(salt, ikm, info, n):
    prk = hmac.new(salt, ikm, hashlib.sha256).digest()
    return hmac.new(prk, info + b"\x01", hashlib.sha256).digest()[:n]


def decrypt(blob, ua_priv, auth):
    salt, idlen = blob[:16], blob[20]
    as_pub = blob[21:21 + idlen]
    ct = blob[21 + idlen:]
    ua_pub = ua_priv.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    shared = ua_priv.exchange(ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), as_pub))
    ikm = hk(auth, shared, b"WebPush: info\x00" + ua_pub + as_pub, 32)
    cek = hk(salt, ikm, b"Content-Encoding: aes128gcm\x00", 16)
    nonce = hk(salt, ikm, b"Content-Encoding: nonce\x00", 12)
    pt = AESGCM(cek).decrypt(nonce, ct, None)
    assert pt.endswith(b"\x02")
    return pt[:-1]


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        self.old = (webpush.DIR, webpush.KEY_FILE, webpush.SUBS_FILE, webpush.PREFS_FILE)
        webpush.DIR, webpush.KEY_FILE, webpush.SUBS_FILE, webpush.PREFS_FILE = d, d / "v.pem", d / "s.json", d / "p.json"
        self.ua = ec.generate_private_key(ec.SECP256R1())
        self.auth = b"0123456789abcdef"
        pub = self.ua.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
        self.sub = {"endpoint": "https://web.push.apple.com/abc", "keys": {"p256dh": webpush.b64u(pub), "auth": webpush.b64u(self.auth)}}

    def tearDown(self):
        webpush.DIR, webpush.KEY_FILE, webpush.SUBS_FILE, webpush.PREFS_FILE = self.old
        self.tmp.cleanup()


class TestCrypto(Base):
    def test_roundtrip(self):
        blob = webpush.encrypt("xin chào ✓".encode(), self.sub["keys"]["p256dh"], self.sub["keys"]["auth"])
        self.assertEqual(decrypt(blob, self.ua, self.auth).decode(), "xin chào ✓")
        self.assertEqual(int.from_bytes(blob[16:20], "big"), 4096)

    def test_vapid_jwt_valid(self):
        h = webpush.vapid_header("https://web.push.apple.com/x/y", "https://phone.ts.net:8443")
        t, k = h[len("vapid t="):].split(", k=")
        head, body, sig = t.split(".")
        claims = json.loads(webpush.unb64u(body))
        self.assertEqual(claims["aud"], "https://web.push.apple.com")
        self.assertTrue(claims["sub"].startswith("https://"))
        raw = webpush.unb64u(sig)
        pub = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), webpush.unb64u(k))
        pub.verify(encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big")),
                   f"{head}.{body}".encode(), ec.ECDSA(hashes.SHA256()))
        self.assertEqual(k, webpush.public_key())  # khoá giữ nguyên giữa các lần
        self.assertEqual(webpush.KEY_FILE.stat().st_mode & 0o777, 0o600)


class TestSubs(Base):
    def test_subscribe_dedupe_and_invalid(self):
        webpush.subscribe(self.sub)
        self.assertEqual(webpush.subscribe(self.sub, origin="https://a.ts.net:8443"), 1)
        with self.assertRaises(ValueError):
            webpush.subscribe({"endpoint": "http://x", "keys": {}})
        self.assertEqual(webpush.unsubscribe(self.sub["endpoint"]), 1)
        self.assertEqual(webpush.load_subs(), [])

    def test_push_sends_and_drops_gone(self):
        webpush.subscribe(self.sub)
        gone = dict(self.sub, endpoint="https://fcm.googleapis.com/gone")
        webpush.subscribe(gone)
        seen = []

        class R:
            status = 201
            def __enter__(s): return s
            def __exit__(s, *a): return False

        def opener(req, timeout=0):
            seen.append(req)
            if "gone" in req.full_url:
                raise urllib.error.HTTPError(req.full_url, 410, "Gone", {}, None)
            return R()

        self.assertEqual(webpush.push_all({"title": "T", "body": "B"}, opener=opener, wait=True), 2)
        self.assertEqual(len(seen), 2)
        r = seen[0]
        self.assertEqual(r.get_header("Content-encoding"), "aes128gcm")
        self.assertTrue(r.get_header("Authorization").startswith("vapid t="))
        self.assertEqual(json.loads(decrypt(r.data, self.ua, self.auth)), {"title": "T", "body": "B"})
        self.assertEqual([s["endpoint"] for s in webpush.load_subs()], [self.sub["endpoint"]])

    def test_prefs(self):
        self.assertEqual(webpush.prefs(), {})
        webpush.set_pref("telegram", False)
        self.assertIs(webpush.prefs()["telegram"], False)


class TestAppPayload(Base):
    @classmethod
    def setUpClass(cls):
        import importlib.util
        spec = importlib.util.spec_from_file_location("ccd_app_push", ROOT / "app.py")
        cls.app = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.app)

    def test_done_payload_opens_session(self):
        a = self.app
        a.CODES["ab12"] = {"kind": "reply", "session_id": "sid-1", "at": 0}
        p = a.push_payload("✅ [ccd:ab12] cc-desk xong (12s):\nĐã sửa xong.\n\n↩ Nhắn tiếp ở đây là làm tiếp phiên này.")
        self.assertEqual(p["title"], "✅ cc-desk xong (12s):")
        self.assertEqual(p["body"], "Đã sửa xong.")
        self.assertEqual(p["url"], "/?s=sid-1")
        self.assertEqual(p["tag"], "ccd-sid-1")

    def test_notify_push_only_when_telegram_off(self):
        a = self.app
        webpush.set_pref("telegram", False)
        sent = []
        old = webpush.push_all
        webpush.push_all = lambda data, **k: sent.append(data) or 1
        try:
            e = a.notify("🔐 [ccd:ef99] repo · Bash: ls")
        finally:
            webpush.push_all = old
        self.assertEqual(e["via"], "push")
        self.assertEqual(sent[0]["title"], "🔐 repo · Bash: ls")


if __name__ == "__main__":
    unittest.main()
