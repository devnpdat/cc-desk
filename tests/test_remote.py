"""Vào CC Desk từ điện thoại qua Tailscale: PIN + cookie, chặn /mcp, PWA (29/11). python3 -m unittest tests.test_remote -v"""
import http.client
import importlib.util
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


class Remote(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ["HOME"] = tempfile.mkdtemp()
        os.environ["CCDESK_TLS_DIR"] = tempfile.mkdtemp()
        spec = importlib.util.spec_from_file_location("ccd_app_remote", ROOT / "app.py")
        a = cls.a = importlib.util.module_from_spec(spec)
        sys.modules["ccd_app_remote"] = a
        spec.loader.exec_module(a)
        a.notify = lambda t: None
        a.CFG["mcp_token"] = "m"
        handler = next(v for v in vars(a).values() if isinstance(v, type) and hasattr(v, "_login") and hasattr(v, "_index"))
        server_cls = next((v for k, v in vars(a).items() if isinstance(v, type) and hasattr(v, "server_bind")
                           and "Thread" in "".join(b.__name__ for b in v.__mro__)), None)
        import http.server
        cls.srv = (server_cls or http.server.ThreadingHTTPServer)(("127.0.0.1", 0), handler)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.port = cls.srv.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def setUp(self):
        self.a._REMOTE_FAIL.update(n=0, until=0.0)
        self.a.REMOTE_PIN_FILE.parent.mkdir(parents=True, exist_ok=True)
        self.a.REMOTE_PIN_FILE.write_text(self.a.hash_pin("2468"))

    def req(self, method, path, host="mac.tail1234.ts.net", body=None, headers=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        h = {"Host": host, **(headers or {})}
        if body is not None:
            h["Content-Type"] = "application/x-www-form-urlencoded"
        c.request(method, path, body=body, headers=h)
        r = c.getresponse()
        return r.status, dict(r.getheaders()), r.read().decode("utf-8", "replace")

    def login(self, pin="2468"):
        return self.req("POST", "/login", body=f"pin={pin}")

    def test_remote_needs_pin_local_does_not(self):
        st, _, html = self.req("GET", "/")
        self.assertEqual(st, 200)
        self.assertIn('action="/login"', html)
        self.assertNotIn(self.a.TOKEN, html)
        st, _, html = self.req("GET", "/", host="localhost")
        self.assertIn(self.a.TOKEN, html)
        st, _, _ = self.req("GET", "/api/sessions", headers={"X-Token": self.a.TOKEN})
        self.assertEqual(st, 401)  # có token mà chưa đăng nhập PIN vẫn không vào được

    def test_login_cookie_opens_app(self):
        st, h, _ = self.login()
        self.assertEqual(st, 303)
        ck = h["Set-Cookie"].split(";", 1)[0]
        self.assertIn("Secure", h["Set-Cookie"])
        self.assertIn("HttpOnly", h["Set-Cookie"])
        st, _, html = self.req("GET", "/", headers={"Cookie": ck})
        self.assertIn(self.a.TOKEN, html)
        self.assertIn("manifest.webmanifest", html)

    def test_wrong_pin_locks_after_5(self):
        for _ in range(5):
            self.assertEqual(self.login("0000")[0], 401)
        st, _, html = self.login()
        self.assertEqual(st, 401)
        self.assertIn("Sai quá nhiều", html)

    def test_forged_cookie_and_proxy_header(self):
        st, _, html = self.req("GET", "/", headers={"Cookie": "ccd_remote=9999999999.abc"})
        self.assertNotIn(self.a.TOKEN, html)
        # Host bị proxy đổi thành localhost nhưng có header của Tailscale → vẫn tính là từ xa
        st, _, html = self.req("GET", "/", host="localhost", headers={"Tailscale-User-Login": "x@y"})
        self.assertNotIn(self.a.TOKEN, html)

    def test_mcp_blocked_from_remote(self):
        ck = self.login()[1]["Set-Cookie"].split(";", 1)[0]
        st, _, _ = self.req("POST", "/mcp", body="{}", headers={"Cookie": ck, "Authorization": "Bearer m"})
        self.assertEqual(st, 403)

    def test_pwa_files_public(self):
        self.assertEqual(self.req("GET", "/manifest.webmanifest")[0], 200)
        self.assertEqual(self.req("GET", "/icon.svg")[0], 200)
        self.assertEqual(self.req("GET", "/apple-touch-icon.png")[0], 200)

    def test_parallel_wrong_pins_limited_to_5_hashes(self):
        a = self.a
        calls = []
        real = a.hash_pin

        def counting(pin, salt=None):
            calls.append(pin)
            import time
            time.sleep(0.05)  # giữ lâu để request song song chen vào nhau
            return "bad$bad"
        a.hash_pin = counting
        try:
            res = []
            ts = [threading.Thread(target=lambda: res.append(a.remote_login("0000"))) for _ in range(20)]
            [t.start() for t in ts]
            [t.join(10) for t in ts]
            self.assertEqual(len(res), 20)
            self.assertLessEqual(len(calls), 5)
            self.assertFalse(any(ok for ok, _ in res))
            n = len(calls)
            self.assertFalse(a.remote_login("2468")[0])  # đang khoá: PIN đúng cũng bị từ chối, không chạy hash
            self.assertEqual(len(calls), n)
        finally:
            a.hash_pin = real

    def test_device_recorded_listed_and_revoked(self):
        a = self.a
        sent = []
        a.notify = sent.append
        try:
            iphone = {"User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 Version/18.0 Mobile/15E148 Safari/604.1",
                      "Cf-Connecting-IP": "1.2.3.4", "Cf-Ipcountry": "VN", "Cf-Ray": "x", "Cf-Access-Authenticated-User-Email": "me@x"}
            h = {**iphone, "Content-Type": "application/x-www-form-urlencoded"}
            st, hd, _ = self.req("POST", "/login", body="pin=2468", headers=h)
            self.assertEqual(st, 303)
            ck1 = hd["Set-Cookie"].split(";", 1)[0]
            self.assertTrue(any("iPhone · Safari" in t and "1.2.3.4" in t for t in sent), sent)
            st, hd, _ = self.req("POST", "/login", body="pin=2468", headers=h)
            ck2 = hd["Set-Cookie"].split(";", 1)[0]
            auth = {"Cookie": ck2, "X-Token": a.TOKEN}
            st, _, body = self.req("GET", "/api/remote/devices", headers=auth)
            self.assertEqual(st, 200)
            import json
            ds = json.loads(body)["devices"]
            self.assertEqual(len(ds), 2)
            self.assertEqual(sum(d["current"] for d in ds), 1)
            self.assertEqual(ds[0]["name"], "iPhone · Safari")
            # đăng xuất các máy khác → cookie 1 chết, cookie 2 còn sống
            c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
            c.request("POST", "/api/remote/devices/revoke", body='{"others": true}',
                      headers={"Host": "mac.tail1234.ts.net", "Content-Type": "application/json", **auth})
            r = c.getresponse(); j = json.loads(r.read())
            self.assertEqual((j["revoked"], j["self"]), (1, False))
            self.assertNotIn(a.TOKEN, self.req("GET", "/", headers={"Cookie": ck1})[2])
            self.assertIn(a.TOKEN, self.req("GET", "/", headers={"Cookie": ck2})[2])
        finally:
            a.notify = lambda t: None

    def test_wrong_pin_notifies_and_old_cookie_format_rejected(self):
        a = self.a
        sent = []
        a.notify = sent.append
        try:
            self.assertEqual(self.req("POST", "/login", body="pin=0000", headers={"Cf-Connecting-IP": "9.9.9.9"})[0], 401)
            self.assertTrue(any("sai PIN" in t and "9.9.9.9" in t for t in sent), sent)
        finally:
            a.notify = lambda t: None
        import hmac, time
        exp = str(int(time.time()) + 999)
        old = exp + "." + hmac.new(a._remote_secret(), exp.encode(), "sha256").hexdigest()
        self.assertNotIn(a.TOKEN, self.req("GET", "/", headers={"Cookie": "ccd_remote=" + old})[2])

    def test_device_name(self):
        n = self.a.device_name
        self.assertEqual(n("Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 Mobile/15E148"), "iPhone · app MH chính")
        self.assertEqual(n("Mozilla/5.0 (Windows NT 10.0) AppleWebKit/537.36 Chrome/130 Safari/537.36 Edg/130"), "Windows · Edge")
        self.assertEqual(n("Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 Chrome/130 Mobile Safari/537.36"), "Android · Chrome")
        self.assertEqual(n("curl/8"), "Máy lạ")

    def test_no_pin_set_refuses_remote(self):
        self.a.REMOTE_PIN_FILE.unlink()
        st, _, html = self.req("GET", "/")
        self.assertEqual(st, 403)
        self.assertIn("set-remote-pin", html)


if __name__ == "__main__":
    unittest.main()
