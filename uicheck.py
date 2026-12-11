#!/usr/bin/env python3
"""Kiểm giao diện bằng Chrome headless: mở trang, chụp màn hình, gom lỗi console / JS / tài nguyên hỏng.

Dùng làm `verify` cho nhân viên FE hoặc trưởng nhóm tự chạy:
  python3 ~/MyProjects/cc-desk/uicheck.py http://localhost:3000/returns [url2 …] [--wait 3] [--size 1440x900]
      [--expect "Đơn trả"] [--allow "favicon|sockjs"] [--warn-fail]
Exit 0 = không lỗi (và thấy chữ --expect); 1 = có lỗi; 2 = không mở được Chrome / trang.
In ra: đường dẫn ảnh chụp (~/.ccdesk/uicheck/…png, trưởng nhóm Read để xem), danh sách lỗi, `UICHECK: PASS|FAIL`.
Chỉ mở host local (localhost, 127.0.0.1, *.localhost, *.test) trừ khi có --any-host — không đăng nhập hộ, không nhập gì.
Nói chuyện với Chrome qua --remote-debugging-pipe (CDP), chỉ thư viện chuẩn; profile tạm, xoá sau khi chạy.
"""
import argparse
import base64
import fcntl
import json
import os
import pwd
import re
import select
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import urlsplit

OUT_DIR = Path.home() / ".ccdesk" / "uicheck"
CHROME = ["/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
          "/Applications/Chromium.app/Contents/MacOS/Chromium", "google-chrome", "chromium", "chromium-browser"]
LOCAL = re.compile(r"^(localhost|127\.0\.0\.1|\[?::1\]?|0\.0\.0\.0|.+\.localhost|.+\.test)$", re.I)


def find_chrome():
    for c in [os.environ.get("CHROME_BIN", "")] + CHROME:
        if c and (Path(c).exists() or shutil.which(c)):
            return c if Path(c).exists() else shutil.which(c)
    return None


class CDP:
    def __init__(self, chrome, size):
        self.prof = tempfile.mkdtemp(prefix="uicheck-")
        r1, self.w = os.pipe()  # mình → chrome (fd 3)
        self.r, w2 = os.pipe()  # chrome → mình (fd 4)
        # đẩy đầu của chrome lên fd ≥ 10 để dup2 sang 3/4 không đè lên nhau; giữ 3/4 khỏi bị close_fds đóng
        hi = [fcntl.fcntl(fd, fcntl.F_DUPFD, 10) for fd in (r1, w2)]
        os.close(r1)
        os.close(w2)
        r1, w2 = hi

        def child():
            os.dup2(r1, 3)
            os.dup2(w2, 4)

        self.p = subprocess.Popen([chrome, "--headless", "--disable-gpu", "--no-first-run", "--no-default-browser-check",
                                   "--remote-debugging-pipe", f"--user-data-dir={self.prof}", f"--window-size={size}",
                                   "--hide-scrollbars", "--mute-audio", "--use-mock-keychain", "--password-store=basic",
                                   "about:blank"],  # mock keychain: không bật hộp thoại Keychain của macOS
                                  stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                  pass_fds=(3, 4, r1, w2), preexec_fn=child,
                                  env={**os.environ, "HOME": pwd.getpwuid(os.getuid()).pw_dir})  # HOME lạ → Chrome treo lúc mở
        os.close(r1)
        os.close(w2)
        self.buf, self.n, self.events = b"", 0, []

    def send(self, method, params=None, session=None):
        self.n += 1
        msg = {"id": self.n, "method": method, "params": params or {}}
        if session:
            msg["sessionId"] = session
        os.write(self.w, json.dumps(msg).encode() + b"\0")
        return self.n

    def _read(self, timeout):
        rl, _, _ = select.select([self.r], [], [], timeout)
        if not rl:
            return False
        chunk = os.read(self.r, 1 << 20)
        if not chunk:
            raise RuntimeError("Chrome đóng kết nối")
        self.buf += chunk
        while b"\0" in self.buf:
            raw, self.buf = self.buf.split(b"\0", 1)
            if raw:
                self.events.append(json.loads(raw))
        return True

    def call(self, method, params=None, session=None, timeout=20):
        mid = self.send(method, params, session)
        end = time.time() + timeout
        while time.time() < end:
            for i, e in enumerate(self.events):
                if e.get("id") == mid:
                    self.events.pop(i)
                    if "error" in e:
                        raise RuntimeError(f"{method}: {e['error'].get('message')}")
                    return e.get("result") or {}
            self._read(0.2)
        raise TimeoutError(method)

    def pump(self, seconds, until=None):
        end = time.time() + seconds
        while time.time() < end:
            if until and any(until(e) for e in self.events):
                return True
            self._read(0.1)
        return False

    def close(self):
        try:
            self.send("Browser.close")
            self.p.wait(5)
        except Exception:  # noqa: BLE001
            self.p.kill()
        for fd in (self.w, self.r):
            try:
                os.close(fd)
            except OSError:
                pass
        shutil.rmtree(self.prof, ignore_errors=True)


def _args_text(args):
    out = []
    for a in args or []:
        v = a.get("value")
        out.append(str(v) if v is not None else a.get("description") or a.get("type", ""))
    return " ".join(out)


def check(cdp, url, wait_s, expect, allow, warn_fail):
    tid = cdp.call("Target.createTarget", {"url": "about:blank"})["targetId"]
    sid = cdp.call("Target.attachToTarget", {"targetId": tid, "flatten": True})["sessionId"]
    for m in ("Page.enable", "Runtime.enable", "Log.enable", "Network.enable"):
        cdp.call(m, session=sid)
    cdp.events.clear()
    nav = cdp.call("Page.navigate", {"url": url}, session=sid, timeout=30)
    problems = []
    if nav.get("errorText"):
        problems.append(f"không mở được trang: {nav['errorText']}")
    cdp.pump(30, lambda e: e.get("method") == "Page.loadEventFired" and e.get("sessionId") == sid)
    cdp.pump(wait_s)  # chờ JS / gọi API chạy xong
    status = None
    reqs = {}
    for e in cdp.events:
        if e.get("sessionId") != sid:
            continue
        m, p = e.get("method"), e.get("params") or {}
        if m == "Runtime.consoleAPICalled" and p.get("type") in ("error", "assert") + (("warning",) if warn_fail else ()):
            problems.append(f"console.{p['type']}: {_args_text(p.get('args'))[:300]}")
        elif m == "Runtime.exceptionThrown":
            d = p.get("exceptionDetails") or {}
            problems.append(f"JS exception: {((d.get('exception') or {}).get('description') or d.get('text') or '')[:300]}")
        elif m == "Log.entryAdded" and (p.get("entry") or {}).get("level") == "error":
            en = p["entry"]
            if en.get("source") == "network" and "responded with a status" in en.get("text", ""):
                continue  # đã có dòng HTTP <mã> ở Network.responseReceived
            problems.append(f"{en.get('source', 'log')}: {en.get('text', '')[:200]} {en.get('url', '')}".strip())
        elif m == "Network.requestWillBeSent":
            reqs[p.get("requestId")] = (p.get("request") or {}).get("url")
        elif m == "Network.responseReceived":
            r = p.get("response") or {}
            if p.get("type") == "Document" and r.get("url") == url or status is None and p.get("type") == "Document":
                status = r.get("status")
            if (r.get("status") or 0) >= 400:
                problems.append(f"HTTP {r.get('status')} {r.get('url', '')[:200]}")
        elif m == "Network.loadingFailed" and not p.get("canceled"):
            problems.append(f"tải hỏng ({p.get('errorText')}): {reqs.get(p.get('requestId'), '')[:200]}")
    # bỏ trùng (Log.entryAdded hay lặp lại lỗi network), lọc --allow
    seen, uniq = set(), []
    for x in problems:
        k = re.sub(r"\s+", " ", x)
        if k in seen or (allow and re.search(allow, x, re.I)) or "/favicon.ico" in x:
            continue
        seen.add(k)
        uniq.append(x)
    text = ""
    if expect:
        r = cdp.call("Runtime.evaluate", {"expression": "document.body ? document.body.innerText : ''", "returnByValue": True},
                     session=sid)
        text = ((r.get("result") or {}).get("value") or "")
        if expect not in text:
            uniq.append(f"không thấy chữ mong đợi: {expect!r}")
    shot = cdp.call("Page.captureScreenshot", {"format": "png", "captureBeyondViewport": False}, session=sid, timeout=30)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    name = re.sub(r"[^\w.-]+", "_", urlsplit(url).netloc + urlsplit(url).path).strip("_")[:60] or "page"
    path = OUT_DIR / f"{time.strftime('%Y%m%d-%H%M%S')}-{name}.png"
    path.write_bytes(base64.b64decode(shot["data"]))
    cdp.call("Target.closeTarget", {"targetId": tid})
    return {"url": url, "status": status, "screenshot": str(path), "problems": uniq}


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("urls", nargs="+")
    ap.add_argument("--wait", type=float, default=2.0, help="giây chờ thêm sau khi trang load (mặc định 2)")
    ap.add_argument("--size", default="1440x900")
    ap.add_argument("--expect", default="", help="chữ phải xuất hiện trên trang")
    ap.add_argument("--allow", default="", help="regex lỗi được bỏ qua (vd favicon|hot-update)")
    ap.add_argument("--warn-fail", action="store_true", help="console.warn cũng tính là lỗi")
    ap.add_argument("--any-host", action="store_true", help="cho mở cả host không phải local")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    for u in a.urls:
        h = urlsplit(u).hostname or ""
        if urlsplit(u).scheme not in ("http", "https", "file") or (urlsplit(u).scheme != "file" and not LOCAL.match(h) and not a.any_host):
            print(f"Chỉ mở trang local (localhost/127.0.0.1/*.localhost/*.test); {u} → thêm --any-host nếu thật cần.")
            print("UICHECK: FAIL")
            return 2
    chrome = find_chrome()
    if not chrome:
        print("Không tìm thấy Chrome (đặt CHROME_BIN).")
        print("UICHECK: FAIL")
        return 2
    cdp = CDP(chrome, a.size.replace("x", ","))
    results, rc = [], 0
    try:
        for u in a.urls:
            try:
                results.append(check(cdp, u, a.wait, a.expect, a.allow, a.warn_fail))
            except (RuntimeError, TimeoutError, OSError) as ex:
                results.append({"url": u, "status": None, "screenshot": "", "problems": [f"lỗi chạy Chrome: {ex}"]})
                rc = 2
    finally:
        cdp.close()
    if a.json:
        print(json.dumps(results, ensure_ascii=False, indent=1))
    else:
        for r in results:
            print(f"## {r['url']}  (HTTP {r['status']})")
            if r["screenshot"]:
                print(f"ảnh: {r['screenshot']}")
            for x in r["problems"][:30]:
                print(f"- {x}")
            if len(r["problems"]) > 30:
                print(f"- … và {len(r['problems']) - 30} lỗi nữa")
    bad = any(r["problems"] for r in results)
    print("UICHECK: " + ("FAIL" if bad else "PASS"))
    return rc or (1 if bad else 0)


if __name__ == "__main__":
    sys.exit(main())
