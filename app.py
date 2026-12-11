#!/usr/bin/env python3
"""CC Desk: giao diện web nhẹ cho Claude Code, chạy local.

- Chỉ dùng thư viện chuẩn Python 3.9+ (không cần pip install).
- Gọi lệnh `claude` đã đăng nhập sẵn trên máy, nên dùng đúng gói tài khoản hiện tại.
- AI phụ trợ (TTS / STT / kịch bản video) đi qua providers.py: Gemini, 9router hoặc mọi endpoint kiểu OpenAI.
  Mỗi tác vụ chọn provider + model riêng trong config.json (hoặc nút ⚙ trên giao diện).

Chạy:  python3 app.py            (mở trình duyệt tự động)
       python3 app.py --no-open
"""
import base64
import hashlib
import io
import json
import os
import re
import secrets
import shlex
import shutil
import socket
import socketserver
import sqlite3
import ssl
import subprocess
import sys
import threading
import time
import unicodedata
import wave
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

import extras
import pipeline
import evals
import sandbox
import providers
import webpush

MAX_BODY = 60 * 1024 * 1024  # Content-Length tối đa cho POST (upload hiện tại < 60 MB)


class BodyTooLarge(Exception):
    pass


# Đọc file theo đường dẫn tuyệt đối (/raw, /api/ls, /api/stat): chỉ cho vài gốc, chặn khu vực nhạy cảm (sau khi resolve symlink)
def _raw_roots():
    return [Path.home(), Path("/tmp"), Path("/private/tmp"), Path("/private/var/folders"), Path("/Volumes")]


def _raw_blocked_dirs():
    h = Path.home()
    return [h / ".ssh", h / ".gnupg", h / ".aws", h / ".ccdesk", h / ".9router", h / ".kiri",
            h / "Library" / "Keychains"]


_RAW_ALLOW_UNDER_CCDESK = ("merges", "reviews", "uploads", "verify")
_RAW_BLOCKED_NAMES = (".env", ".env.*", "*.pem", "*.key", "id_rsa*", "id_ed25519*", "credentials*", "remote-pin", "remote-secret",
                      "*.token")


def _under(p, root):
    try:
        p.relative_to(root)
        return True
    except ValueError:
        return False


def path_readable(p):
    """True nếu đường dẫn (đã resolve) nằm trong gốc cho phép và không thuộc khu vực / tên file nhạy cảm."""
    import fnmatch
    try:
        r = Path(p).expanduser().resolve()
    except (OSError, RuntimeError, ValueError, TypeError):
        return False
    roots = [x.resolve() for x in _raw_roots()]
    if not any(_under(r, x) for x in roots):
        return False
    for b in _raw_blocked_dirs():
        b = b.resolve()
        if _under(r, b):
            if b.name == ".ccdesk" and any(_under(r, b / s) for s in _RAW_ALLOW_UNDER_CCDESK):
                break
            return False
    name = r.name.lower()
    return not any(fnmatch.fnmatchcase(name, pat) for pat in _RAW_BLOCKED_NAMES)


def atomic_write_json(path, obj, **dump_kw):
    """Ghi JSON qua file tạm cùng thư mục rồi os.replace (không bao giờ để file nửa vời). Giữ quyền 0600 nếu file cũ là 0600."""
    path = Path(path)
    text = json.dumps(obj, **dump_kw)  # lỗi serialize thì chưa đụng tới file
    mode = None
    try:
        mode = path.stat().st_mode & 0o777
    except OSError:
        pass
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        tmp.write_text(text, "utf-8")
        if mode == 0o600:
            os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


APP_DIR = Path(__file__).resolve().parent
CONFIG_PATH = Path(os.environ.get("CCDESK_CONFIG") or APP_DIR / "config.json")  # CCDESK_CONFIG: dùng cho test
CLAUDE_PROJECTS = Path.home() / ".claude" / "projects"
PORT = int(os.environ.get("CCDESK_PORT", "8765"))
# *.localhost luôn trỏ về máy mình (Chrome, Firefox, Safari mới), không cần sửa /etc/hosts, và vẫn là "secure context"
# nên micro / clipboard chạy như 127.0.0.1. Đổi tên bằng CCDESK_HOST, vd CCDESK_HOST=cc.localhost
# HTTPS: scripts/setup-https.sh tạo chứng chỉ ở ~/.ccdesk/tls (+ dòng /etc/hosts); có thư mục này thì chạy https://<tên>/
TLS_DIR = Path(os.environ.get("CCDESK_TLS_DIR") or Path.home() / ".ccdesk" / "tls")
TLS = (TLS_DIR / "cert.pem").is_file() and (TLS_DIR / "key.pem").is_file()
TLS_NAME = ((TLS_DIR / "name").read_text("utf-8").strip().lower() if TLS and (TLS_DIR / "name").is_file() else "")
HTTPS_PORT = int(os.environ.get("CCDESK_HTTPS_PORT", "443"))
HOSTNAME = (os.environ.get("CCDESK_HOST") or TLS_NAME or "myclaudecode.localhost").strip().lower()
ALLOWED_HOSTS = {"127.0.0.1", "localhost", "[::1]", HOSTNAME, HOSTNAME.removesuffix(".localhost")} | ({TLS_NAME} - {""})
# port 443/80 trên macOS chỉ bind được vào mọi địa chỉ (::), nên server tự từ chối mọi kết nối không đến từ chính máy này
LOOPBACK = {"127.0.0.1", "::1", "::ffff:127.0.0.1"}

# ---------------------------------------------------------------- vào từ điện thoại (Tailscale) — 29/11/2026
# `tailscale serve --bg 8765` proxy https://<máy>.<tailnet>.ts.net → 127.0.0.1:8765. Chỉ thiết bị trong tailnet của anh
# tới được; thêm 1 lớp PIN (băm pbkdf2, khoá 15 phút sau 5 lần sai), cookie ký HMAC sống REMOTE_DAYS ngày.
REMOTE_PIN_FILE = Path.home() / ".ccdesk" / "remote-pin"
REMOTE_SECRET_FILE = Path.home() / ".ccdesk" / "remote-secret"  # xoá file = đăng xuất mọi điện thoại
REMOTE_COOKIE = "ccd_remote"
REMOTE_DAYS = 30
_REMOTE_FAIL = {"n": 0, "until": 0.0}
_REMOTE_LOCK = threading.Lock()


def is_remote_host(host):
    extra = {str(h).lower() for h in (CFG.get("remote_hosts") or [])}
    return bool(host) and host not in ALLOWED_HOSTS and (host.endswith(".ts.net") or host in extra)


def remote_pin_set():
    return REMOTE_PIN_FILE.is_file()


def _remote_secret():
    try:
        k = REMOTE_SECRET_FILE.read_bytes()
        if len(k) >= 32:
            return k
    except OSError:
        pass
    k = secrets.token_bytes(32)
    REMOTE_SECRET_FILE.parent.mkdir(parents=True, exist_ok=True)
    REMOTE_SECRET_FILE.write_bytes(k)
    REMOTE_SECRET_FILE.chmod(0o600)
    return k


# Mỗi lần nhập PIN đúng = 1 thiết bị (id riêng trong cookie). Danh sách ở remote-devices.json: xem / đăng xuất từng máy
# trong menu ⋯ → Thiết bị. Đăng xuất = đánh dấu revoked_at → cookie của máy đó hết hiệu lực ngay. (11/12/2026)
REMOTE_DEVICES_FILE = Path.home() / ".ccdesk" / "remote-devices.json"
_DEV_LOCK = threading.Lock()
_DEV_SEEN = {}  # did → lần ghi last_seen gần nhất (ghi file tối đa 5 phút/lần)


def load_devices():
    try:
        d = json.loads(REMOTE_DEVICES_FILE.read_text())
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def save_devices(devs):
    cut = time.time() - 90 * 86400  # bỏ máy đã đăng xuất / không dùng quá 90 ngày
    devs = {k: v for k, v in devs.items() if max(v.get("last") or 0, v.get("revoked_at") or 0) > cut}
    REMOTE_DEVICES_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = REMOTE_DEVICES_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(devs, ensure_ascii=False, indent=1))
    tmp.chmod(0o600)
    tmp.replace(REMOTE_DEVICES_FILE)


def device_name(ua):
    ua = ua or ""
    os_ = next((n for k, n in (("iPhone", "iPhone"), ("iPad", "iPad"), ("Android", "Android"), ("Windows", "Windows"),
                               ("Macintosh", "Mac"), ("CrOS", "ChromeOS"), ("Linux", "Linux")) if k in ua), "Máy lạ")
    br = next((n for k, n in (("EdgiOS", "Edge"), ("Edg/", "Edge"), ("CriOS", "Chrome"), ("FxiOS", "Firefox"),
                              ("Firefox/", "Firefox"), ("Chrome/", "Chrome"), ("Safari/", "Safari")) if k in ua), "")
    if os_ in ("iPhone", "iPad") and not br and "AppleWebKit" in ua:
        br = "app MH chính"  # PWA mở từ màn hình chính không có chữ Safari/ trong UA
    return f"{os_} · {br}" if br else os_


def describe_client(info):
    loc = " · ".join(x for x in (info.get("ip"), (info.get("country") or "").upper()) if x)
    return device_name(info.get("ua")) + (f" · {loc}" if loc else "")


def add_device(info):
    did = secrets.token_hex(8)
    now = time.time()
    name = device_name(info.get("ua"))
    with _DEV_LOCK:
        devs = load_devices()
        known = any(d.get("name") == name for d in devs.values())
        devs[did] = {"name": name, "ua": info.get("ua", ""), "ip": info.get("ip", ""), "country": info.get("country", ""),
                     "email": info.get("email", ""), "via": info.get("via", ""), "first": now, "last": now,
                     "last_ip": info.get("ip", "")}
        save_devices(devs)
    return did, known


def revoke_devices(ids):
    now, n = time.time(), 0
    with _DEV_LOCK:
        devs = load_devices()
        for i in ids:
            if i in devs and not devs[i].get("revoked_at"):
                devs[i]["revoked_at"] = now
                n += 1
        if n:
            save_devices(devs)
    return n


def make_remote_session(did=""):
    import hmac
    payload = str(int(time.time()) + REMOTE_DAYS * 86400) + "." + did
    return payload + "." + hmac.new(_remote_secret(), payload.encode(), "sha256").hexdigest()


def remote_session_device(cookie_header, ip=""):
    """Cookie hợp lệ + thiết bị chưa bị đăng xuất → trả id thiết bị, không thì "". Cookie kiểu cũ (exp.sig) không còn hợp lệ."""
    import hmac
    from http.cookies import SimpleCookie
    try:
        c = SimpleCookie(cookie_header)
        val = c[REMOTE_COOKIE].value if REMOTE_COOKIE in c else ""
        exp, did, sig = val.split(".", 2)
        good = hmac.new(_remote_secret(), f"{exp}.{did}".encode(), "sha256").hexdigest()
        if not (did and hmac.compare_digest(sig, good) and int(exp) > time.time()):
            return ""
    except Exception:  # noqa: BLE001 - cookie rác → coi như chưa đăng nhập
        return ""
    with _DEV_LOCK:
        devs = load_devices()
        d = devs.get(did)
        if not d or d.get("revoked_at"):
            return ""
        now = time.time()
        if now - _DEV_SEEN.get(did, 0) > 300 or (ip and ip != d.get("last_ip")):
            _DEV_SEEN[did] = now
            d["last"] = now
            if ip:
                d["last_ip"] = ip
            try:
                save_devices(devs)
            except OSError:
                pass
    return did


def remote_session_ok(cookie_header):
    return bool(remote_session_device(cookie_header))


def devices_view(current=""):
    out = [{"id": i, "name": d.get("name"), "ip": d.get("last_ip") or d.get("ip"), "first_ip": d.get("ip"),
            "country": d.get("country"), "email": d.get("email"), "via": d.get("via"), "first": d.get("first"),
            "last": d.get("last"), "revoked_at": d.get("revoked_at"), "current": i == current, "ua": d.get("ua")}
           for i, d in load_devices().items()]
    out.sort(key=lambda x: (bool(x["revoked_at"]), -(x["last"] or 0)))
    return out


def hash_pin(pin, salt=None):
    import hashlib
    salt = salt or secrets.token_hex(16)
    return salt + "$" + hashlib.pbkdf2_hmac("sha256", pin.encode(), salt.encode(), 300_000).hex()


def remote_login(pin, who=""):
    import hmac
    try:
        stored = REMOTE_PIN_FILE.read_text().strip()
        salt, _ = stored.split("$", 1)
    except (OSError, ValueError):
        return False, "Chưa đặt PIN trên máy."
    # Giữ chỗ 1 lần thử TRƯỚC khi chạy pbkdf2 (trong lock), nên request song song không vượt được số lần cho phép.
    with _REMOTE_LOCK:
        now = time.time()
        if now < _REMOTE_FAIL["until"]:
            return False, f"Sai quá nhiều lần, thử lại sau {int((_REMOTE_FAIL['until'] - now) // 60) + 1} phút."
        _REMOTE_FAIL["n"] += 1
        locked = _REMOTE_FAIL["n"] >= 5
        if locked:
            _REMOTE_FAIL.update(n=0, until=now + 900)
    ok = bool(pin) and hmac.compare_digest(hash_pin(str(pin).strip(), salt), stored)
    if ok:
        with _REMOTE_LOCK:
            _REMOTE_FAIL.update(n=0, until=0.0)
        return True, ""
    tail = f"\n{who}" if who else ""
    if locked:
        notify("⚠️ CC Desk: nhập sai PIN 5 lần từ xa, đã khoá đăng nhập 15 phút." + tail)
    else:
        notify("⚠️ CC Desk: có người nhập sai PIN." + tail)
    return False, "Sai PIN."


ICON_SVG = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512"><rect width="512" height="512" rx="112" '
            'fill="#c96442"/><text x="256" y="330" font-size="230" text-anchor="middle" fill="#fff" '
            'font-family="-apple-system,Helvetica,Arial" font-weight="700">CC</text></svg>')
PWA_MANIFEST = {"name": "CC Desk", "short_name": "CC Desk", "start_url": "/", "scope": "/", "display": "standalone",
                "background_color": "#f5f4ef", "theme_color": "#c96442",
                "icons": [{"src": "/icon.svg", "sizes": "any", "type": "image/svg+xml"},
                          {"src": "/icon-192.png", "sizes": "192x192", "type": "image/png"},
                          {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png"}]}
LOGIN_HTML = """<!doctype html><html lang="vi"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="apple-mobile-web-app-capable" content="yes"><meta name="apple-mobile-web-app-title" content="CC Desk">
<meta name="apple-mobile-web-app-status-bar-style" content="default"><meta name="theme-color" content="#c96442">
<link rel="manifest" href="/manifest.webmanifest"><link rel="apple-touch-icon" href="/apple-touch-icon.png">
<title>CC Desk</title><style>
body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;background:#f5f4ef;
font-family:-apple-system,system-ui,sans-serif;color:#2b2a27}
@media (prefers-color-scheme:dark){body{background:#1a1a19;color:#ecebe6}input{background:#222221;color:#ecebe6}}
form{width:min(320px,86vw);text-align:center}h1{font-size:22px;margin:0 0 18px}
input{width:100%;box-sizing:border-box;font-size:28px;letter-spacing:8px;text-align:center;padding:14px;border:1px solid #ccc;
border-radius:14px;margin-bottom:12px}button{width:100%;font-size:18px;padding:14px;border:0;border-radius:14px;
background:#c96442;color:#fff}.m{color:#c0392b;min-height:22px;margin-bottom:8px}</style></head><body>
<form method="post" action="/login"><h1>CC Desk</h1><div class="m">__MSG__</div>
<input name="pin" type="password" inputmode="numeric" autocomplete="current-password" placeholder="PIN" autofocus required>
<button>Mở</button></form></body></html>"""
def _web_token():
    """Token web giữ qua các lần khởi động lại (tab đang mở không bị 'unauthorized'). Xoá file để đổi token."""
    f = Path.home() / ".ccdesk" / "web-token"
    try:
        t = f.read_text().strip()
        if len(t) >= 24:
            return t
    except OSError:
        pass
    t = secrets.token_urlsafe(24)
    try:
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(t)
        f.chmod(0o600)
    except OSError:
        pass
    return t


TOKEN = _web_token()
RUNS = {}  # run_id -> Popen (chỉ lượt đang chạy)
JOBS = {}  # run_id -> Job: lượt chạy kèm bộ đệm sự kiện, giữ lại một lúc sau khi xong để tab mở lại / Hermes hỏi trạng thái
ACTIVE = {}  # run_id -> session_id đang chạy (không cho xoá)
START_LOCK = threading.Lock()  # bảo vệ bước kiểm + đặt chỗ ACTIVE trong start_run
# hỏi quyền như terminal: claude gửi control_request can_use_tool qua stdout, UI trả lời qua /api/permission
PENDING = {}  # run_id -> {"lock": Lock, "stdin": file, "asks": {request_id: request}}

API_VERSION = 12  # tăng khi đổi API; index.html so sánh để báo khi server đang chạy là bản cũ
TASKS = ("text", "stt", "tts")  # text = viết kịch bản video, stt = nói→chữ, tts = chữ→giọng đọc
KEEP_KEY = "__KEEP__"          # UI gửi giá trị này khi không đổi API key đã lưu

DEFAULT_CFG = {
    "providers": {
        "gemini": {"type": "gemini", "api_key": "", "api_key_env": "GEMINI_API_KEY"},
        "9router": {"type": "openai", "base_url": "http://localhost:20128/v1", "api_key": ""},
    },
    "tasks": {
        "text": {"provider": "gemini", "model": "gemini-flash-latest"},
        "stt": {"provider": "gemini", "model": "gemini-flash-latest"},
        "tts": {"provider": "gemini", "model": "gemini-3.1-flash-tts-preview", "voice": "Kore"},
    },
    "allowed_tools": [],  # vd: ["Bash(git:*)", "Bash(dotnet build:*)"]
}


class CfgCorrupt(RuntimeError):
    pass


def read_cfg_file(strict=False):
    """File không có → {}. File có nhưng JSON hỏng → strict thì raise CfgCorrupt, không thì in cảnh báo và trả {}."""
    if not CONFIG_PATH.exists():
        return {}
    try:
        d = json.loads(CONFIG_PATH.read_text("utf-8"))
        if not isinstance(d, dict):
            raise ValueError("gốc không phải object")
        return d
    except Exception as e:  # noqa: BLE001
        print("⚠ config.json lỗi:", e)
        if strict:
            raise CfgCorrupt(f"config.json hỏng, sửa tay trước ({e})") from e
        return {}


def migrate_v1(data):
    """config.json bản đầu chỉ có gemini_api_key / tts_model / text_model / voice."""
    if "providers" in data or not any(k in data for k in ("gemini_api_key", "tts_model", "text_model", "voice")):
        return data
    d = json.loads(json.dumps(DEFAULT_CFG))
    d["providers"]["gemini"]["api_key"] = data.pop("gemini_api_key", "")
    tm = data.pop("text_model", None)
    if tm:
        d["tasks"]["text"]["model"] = d["tasks"]["stt"]["model"] = tm
    if data.get("tts_model"):
        d["tasks"]["tts"]["model"] = data.pop("tts_model")
    if data.get("voice"):
        d["tasks"]["tts"]["voice"] = data.pop("voice")
    data.update(providers=d["providers"], tasks=d["tasks"])
    return data


def load_cfg():
    return load_cfg_from(migrate_v1(read_cfg_file()))


def load_cfg_from(data):
    cfg = json.loads(json.dumps(DEFAULT_CFG))
    if "providers" in data:  # file có providers thì dùng nguyên danh sách của anh
        cfg["providers"] = data["providers"]
    for t, v in (data.get("tasks") or {}).items():
        cfg["tasks"][t] = {**cfg["tasks"].get(t, {}), **v}
    for k, v in data.items():
        if k not in ("providers", "tasks"):
            cfg[k] = v
    return cfg


CFG = load_cfg()


def cfg_mtime():
    try:
        return CONFIG_PATH.stat().st_mtime_ns
    except OSError:
        return None


_cfg_mtime = cfg_mtime()


def reload_cfg_if_changed():
    """Sửa config.json bằng tay (hoặc tool khác) thì server tự đọc lại, khỏi phải khởi động lại.
    Không có bước này, hộp ⚙ sẽ hiện giá trị cũ trong bộ nhớ và bấm Lưu sẽ ghi đè mất bản vừa sửa."""
    global _cfg_mtime
    m = cfg_mtime()
    if m != _cfg_mtime:
        _cfg_mtime = m
        try:
            data = migrate_v1(read_cfg_file(strict=True))
        except CfgCorrupt:
            return  # giữ CFG cũ trong bộ nhớ
        new = load_cfg_from(data)
        for k in [k for k in CFG if k not in new]:
            CFG.pop(k, None)
        CFG.update(new)


def write_cfg_file(data):
    atomic_write_json(CONFIG_PATH, data, ensure_ascii=False, indent=2)
    try:
        os.chmod(CONFIG_PATH, 0o600)
    except OSError:
        pass


def merge_providers(new):
    """Giữ API key cũ khi UI gửi KEEP_KEY (UI không bao giờ nhận lại key thật)."""
    out = {}
    for name, conf in (new or {}).items():
        name = str(name).strip()
        if not name or not isinstance(conf, dict):
            continue
        if conf.get("type") not in providers.PROVIDER_TYPES:
            raise RuntimeError(f"Provider '{name}': type phải là một trong {list(providers.PROVIDER_TYPES)}")
        conf = {k: v for k, v in conf.items() if v not in (None, "")}
        old = CFG["providers"].get(conf.pop("_from", None) or name, {})  # _from: tên cũ khi đổi tên
        if conf.get("api_key") == KEEP_KEY:
            conf.pop("api_key")
            if old.get("api_key"):
                conf["api_key"] = old["api_key"]
        for k in ("api_key_env", "headers", "stt_language"):  # trường chỉ sửa trong file
            if k in old and k not in conf:
                conf[k] = old[k]
        out[name] = conf
    return out


def save_cfg(body):
    data = migrate_v1(read_cfg_file(strict=True))  # hỏng → CfgCorrupt, không ghi đè
    if "providers" in body:
        data["providers"] = merge_providers(body["providers"])
    if "chrome" in body:
        data["chrome"] = bool(body["chrome"])
    if "tasks" in body:
        # giữ cả số (vd chunk_chars), bỏ bool vì bool cũng là int
        data["tasks"] = {t: {k: v for k, v in (body["tasks"].get(t) or {}).items()
                             if isinstance(v, (str, int, float)) and not isinstance(v, bool)}
                         for t in TASKS}
    write_cfg_file(data)
    CFG.clear()
    CFG.update(load_cfg())
    global _cfg_mtime
    _cfg_mtime = cfg_mtime()


def provider_by_name(name):
    conf = CFG["providers"].get(name)
    if not conf:
        raise RuntimeError(f"Không có provider '{name}' (bấm ⚙ để cấu hình)")
    return providers.make(name, conf)


def task_provider(task):
    reload_cfg_if_changed()
    t = CFG["tasks"].get(task) or {}
    if not t.get("provider") or not t.get("model"):
        raise RuntimeError(f"Tác vụ '{task}' chưa chọn provider/model (bấm ⚙)")
    return provider_by_name(t["provider"]), t


def ai_ready():
    out = {}
    for task in TASKS:
        try:
            p, _ = task_provider(task)
            out[task] = p.ready()
        except Exception:  # noqa: BLE001
            out[task] = False
    return out


def public_cfg():
    reload_cfg_if_changed()
    """Cấu hình gửi xuống trình duyệt: không bao giờ kèm API key."""
    provs = {}
    for name, c in CFG["providers"].items():
        p = {k: v for k, v in c.items() if k not in ("api_key", "headers")}
        p["has_key"] = bool(c.get("api_key") or (c.get("api_key_env") and os.environ.get(c["api_key_env"])))
        provs[name] = p
    return {"providers": provs, "tasks": CFG["tasks"], "types": list(providers.PROVIDER_TYPES), "ready": ai_ready(),
            "chrome": CFG.get("chrome", True)}


# ---------------------------------------------------------------- Claude Code history

NOISE = ("<command-", "<local-command", "Caveat:", "<system-reminder", "[Request interrupted")


def text_of(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(b.get("text", "") for b in content
                         if isinstance(b, dict) and b.get("type") == "text")
    return ""


def is_real_user(e):
    if e.get("type") != "user" or e.get("isMeta") or e.get("isSidechain"):
        return False
    t = text_of((e.get("message") or {}).get("content")).strip()
    return bool(t) and not t.startswith(NOISE)


def tool_summary(inp):
    inp = inp or {}
    for k in ("file_path", "notebook_path", "command", "pattern", "url", "query", "path", "description", "prompt"):
        if inp.get(k):
            return re.sub(r"\s+", " ", str(inp[k]))[:160]
    return ""


def session_files():
    if not CLAUDE_PROJECTS.is_dir():
        return []
    return [f for f in CLAUDE_PROJECTS.glob("*/*.jsonl") if not f.name.startswith("agent-")]


_meta_cache = {}


def session_meta(f):
    st = f.stat()
    key = (str(f), st.st_mtime, st.st_size)
    if key in _meta_cache:
        return _meta_cache[key]
    title = summary = cwd = None
    with open(f, encoding="utf-8", errors="replace") as fh:
        for i, line in enumerate(fh):
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if e.get("type") == "summary" and not summary:
                summary = e.get("summary")
            if not cwd and e.get("cwd"):
                cwd = e["cwd"]
            if not title and is_real_user(e):
                title = text_of(e["message"]["content"]).strip()
            if (title and cwd) or i > 3000:
                break
    meta = None
    if title or summary:
        meta = {"id": f.stem, "cwd": cwd or "", "title": re.sub(r"\s+", " ", summary or title)[:140],
                "mtime": st.st_mtime, "size": st.st_size}
    _meta_cache[key] = meta
    return meta


EVAL_RUNS = str(Path.home() / ".ccdesk" / "evals" / "runs")


def list_sessions():
    files = sorted(session_files(), key=lambda f: f.stat().st_mtime, reverse=True)[:400]
    out = []
    for f in files:
        try:
            m = session_meta(f)
        except OSError:
            continue
        if m:
            kind = "eval" if m["cwd"].startswith(EVAL_RUNS) else "worker" if m["id"] in WORKER_SESSIONS else ""
            out.append({**m, "kind": kind} if kind else m)  # UI ẩn phiên eval / nhân viên Kiro mặc định
    return out


def session_detail(sid):
    if not re.fullmatch(r"[\w-]+", sid or ""):
        raise RuntimeError("session id không hợp lệ")
    found = list(CLAUDE_PROJECTS.glob(f"*/{sid}.jsonl"))
    if not found:
        raise RuntimeError("Không tìm thấy phiên")
    f = found[0]
    msgs, touched, cwd, ctx = [], [], "", 0
    with open(f, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if e.get("isSidechain"):
                continue
            cwd = e.get("cwd") or cwd
            t = e.get("type")
            if t == "user" and is_real_user(e):
                msgs.append({"role": "user", "text": text_of(e["message"]["content"])})
            elif t == "system" and e.get("subtype") == "compact_boundary":  # /compact xong: ngữ cảnh còn postTokens
                ctx = (e.get("compactMetadata") or {}).get("postTokens") or 0
            elif t == "assistant":
                u = (e.get("message") or {}).get("usage") or {}
                if u:  # ngữ cảnh claude phải đọc lại mỗi lượt = input + cache đọc + cache ghi
                    ctx = (u.get("input_tokens") or 0) + (u.get("cache_read_input_tokens") or 0) + (u.get("cache_creation_input_tokens") or 0)
                content = (e.get("message") or {}).get("content") or []
                if isinstance(content, str):
                    content = [{"type": "text", "text": content}]
                for b in content:
                    if b.get("type") == "text" and b.get("text", "").strip():
                        msgs.append({"role": "assistant", "text": b["text"]})
                    elif b.get("type") == "tool_use":
                        inp = b.get("input") or {}
                        msgs.append({"role": "tool", "name": b.get("name"), "summary": tool_summary(inp)})
                        fp = inp.get("file_path") or inp.get("notebook_path")
                        if fp and b.get("name") in ("Write", "Edit", "MultiEdit", "NotebookEdit"):
                            if fp in touched:
                                touched.remove(fp)
                            touched.insert(0, fp)
    meta = session_meta(f) or {}
    limit = 500
    return {"id": sid, "cwd": cwd, "title": meta.get("title", sid), "messages": msgs[-limit:],
            "truncated": len(msgs) > limit, "touched": [p for p in touched if os.path.exists(p)], "context_tokens": ctx}


def stat_paths(paths):
    """Viewer hỏi file nào còn tồn tại (Claude có thể xoá/đổi tên bằng Bash, không qua Write/Edit)."""
    out = {}
    for p in list(paths or [])[:1000]:
        try:
            if not path_readable(p):
                out[str(p)] = {"exists": False}
                continue
            st = os.stat(p)
            out[p] = {"exists": True, "mtime": st.st_mtime, "dir": os.path.isdir(p)}
        except (OSError, TypeError, ValueError):
            out[str(p)] = {"exists": False}
    return out


# Thùng rác của macOS: xoá được hẳn hoặc khôi phục bằng Finder / nút Hoàn tác. Tên riêng để không lẫn với thư mục khác.
TRASH = Path.home() / ".Trash" / "CC Desk - phiên đã xoá"
SID_RE = re.compile(r"[0-9a-fA-F][0-9a-fA-F-]{7,63}")


def session_paths(sid):
    """Mọi thứ Claude Code lưu cho một phiên: lịch sử, thư mục subagent, file-history, session-env."""
    if not SID_RE.fullmatch(sid or ""):
        raise RuntimeError(f"session id không hợp lệ: {sid}")
    found = list(CLAUDE_PROJECTS.glob(f"*/{sid}.jsonl"))
    if not found:
        raise RuntimeError(f"Không tìm thấy phiên {sid}")
    main = found[0]
    extra = [main.with_suffix(""), Path.home() / ".claude" / "file-history" / sid, Path.home() / ".claude" / "session-env" / sid]
    return main, [p for p in extra if p.exists()]


def delete_sessions(ids):
    """Chuyển phiên vào Thùng rác (không xoá hẳn). Trả về danh sách để Hoàn tác."""
    busy = set(ACTIVE.values())
    plan = []
    for sid in ids:
        main, extra = session_paths(sid)
        if sid in busy or time.time() - main.stat().st_mtime < 15:  # đang chạy (kể cả từ terminal) thì không đụng
            raise RuntimeError(f"Phiên {sid[:8]} đang chạy hoặc vừa ghi xong, đợi chạy xong rồi xoá")
        plan.append((sid, [main, *extra]))
    batch = TRASH / (time.strftime("%Y%m%d-%H%M%S-") + secrets.token_hex(2))
    moved = []
    for sid, paths in plan:
        for src in paths:
            dst = batch / sid / src.relative_to(Path.home()).as_posix().replace("/", "__")
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(src), str(dst))
            moved.append({"from": str(src), "to": str(dst)})
        _meta_cache.pop(next((k for k in _meta_cache if k[0] == str(paths[0])), None), None)
    return {"deleted": [sid for sid, _ in plan], "moved": moved}


def restore_sessions(moved):
    """Hoàn tác xoá: chỉ chuyển ngược những gì nằm trong Thùng rác của CC Desk về đúng chỗ cũ trong ~/.claude."""
    root, claude = TRASH.resolve(), (Path.home() / ".claude").resolve()
    n = 0
    for m in moved or []:
        src, dst = Path(m.get("to", "")).resolve(), Path(m.get("from", ""))
        if root not in src.parents or claude not in dst.resolve().parents:
            raise RuntimeError("Đường dẫn khôi phục không hợp lệ")
        if src.exists() and not dst.exists():
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(src), str(dst))
            n += 1
    return {"restored": n}


MERGE_BUDGET = 150000  # ký tự hội thoại gửi cho model (chia đều các phiên)


def transcript(sid, budget):
    d = session_detail(sid)
    lines = [("Anh: " if m["role"] == "user" else "Claude: ") + m["text"].strip()
             for m in d["messages"] if m["role"] in ("user", "assistant") and m.get("text", "").strip()]
    text = "\n\n".join(lines)
    if len(text) > budget:  # giữ đầu (bối cảnh) + đoạn cuối (kết quả mới nhất)
        head = int(budget * 0.35)
        text = text[:head] + "\n\n…(lược bớt phần giữa)…\n\n" + text[-(budget - head):]
    return d, text


def merge_sessions(ids):
    """Tóm tắt chung nhiều phiên cùng chủ đề; khác chủ đề thì báo lỗi kèm chủ đề từng phiên."""
    ids = list(dict.fromkeys(ids or []))
    if not 1 <= len(ids) <= 5:
        raise RuntimeError("Chọn từ 2 đến 5 phiên để gộp")
    single = len(ids) == 1  # tóm tắt 1 phiên dài để mở phiên mới: không cần kiểm tra cùng chủ đề
    prov, t = task_provider("text")
    parts, metas = [], []
    for i, sid in enumerate(ids, 1):
        d, text = transcript(sid, MERGE_BUDGET // len(ids))
        metas.append({"id": sid, "title": d["title"], "cwd": d["cwd"]})
        parts.append(f"===== PHIÊN [{i}] · thư mục {d['cwd']} · {d['title']}\n{text}")
    prompt = f"""Dưới đây là {len(ids)} cuộc trò chuyện giữa anh (người dùng) và Claude Code.
{"Phiên này rất dài, cần tóm tắt để làm tiếp trong một phiên mới (same_topic luôn true). Ghi rõ trạng thái cuối cùng, quyết định của anh, việc đang dở và bước tiếp theo cụ thể." if single else ""}
Việc 1: xác định chủ đề chính của từng phiên, rồi quyết định chúng có CÙNG một chủ đề/công việc không
(cùng dự án, cùng tính năng/ticket/bug, hoặc phiên sau tiếp nối phiên trước). Chỉ khác cách diễn đạt vẫn tính là cùng.
Việc 2: nếu cùng chủ đề, viết bản tóm tắt gộp bằng tiếng Việt, markdown, gồm các mục:
## Bối cảnh  ## Ý chính & quyết định  ## Việc đã làm (file, lệnh, kết quả)  ## Vấn đề còn mở / bước tiếp theo
Ghi nguồn bằng [1], [2]… theo số phiên. Gộp ý trùng, ưu tiên kết luận mới nhất khi các phiên mâu thuẫn. Thuật ngữ kỹ thuật giữ nguyên.
Trả về JSON đúng dạng:
{{"same_topic": true, "topics": ["chủ đề phiên 1", "chủ đề phiên 2"], "reason": "vì sao cùng/khác chủ đề (1 câu)",
  "title": "tiêu đề ngắn cho bản tóm tắt", "summary": "markdown, để trống nếu khác chủ đề"}}

{chr(10).join(parts)}"""
    data = parse_json_loose(prov.text(t["model"], prompt, want_json=True))
    topics = [str(x) for x in data.get("topics") or []]
    if not data.get("same_topic") and not single:
        detail = "; ".join(f"[{i}] {x}" for i, x in enumerate(topics, 1)) or "không rõ"
        raise RuntimeError(f"Các phiên khác chủ đề, không gộp được. {data.get('reason') or ''} Chủ đề: {detail}".strip())
    title = str(data.get("title") or "Tóm tắt gộp").strip()
    summary = str(data.get("summary") or "").strip()
    if not summary:
        raise RuntimeError("Model không trả về nội dung tóm tắt, thử lại")
    src = "\n".join(f"{i}. {m['title']} · `{m['cwd']}` · `{m['id']}`" for i, m in enumerate(metas, 1))
    doc = f"# {title}\n\n> Gộp từ {len(ids)} phiên Claude Code · {time.strftime('%Y-%m-%d %H:%M')}\n\n{summary}\n\n---\n**Nguồn**\n\n{src}\n"
    out_dir = Path.home() / ".ccdesk" / "merges"
    out_dir.mkdir(parents=True, exist_ok=True)
    ascii_title = unicodedata.normalize("NFKD", title.replace("đ", "d").replace("Đ", "D")).encode("ascii", "ignore").decode()
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_title.lower()).strip("-")[:50] or "tom-tat"
    f = out_dir / f"{time.strftime('%Y%m%d-%H%M')}-{slug}.md"
    f.write_text(doc, "utf-8")
    return {"title": title, "topics": topics, "reason": data.get("reason", ""), "markdown": doc, "path": str(f), "sources": metas}


def snippet(text, pos, n, width=70):
    s = max(0, pos - width)
    out = re.sub(r"\s+", " ", text[s:pos + n + width]).strip()
    return ("…" if s else "") + out + ("…" if pos + n + width < len(text) else "")


def search_sessions(q, limit=60):
    """Tìm trong nội dung hội thoại (prompt của anh + câu trả lời), không chỉ tiêu đề.

    Lọc nhanh bằng chuỗi con trên dòng thô rồi mới parse JSON, nên quét ~200MB lịch sử vẫn nhanh.
    """
    q = (q or "").strip().lower()
    if len(q) < 2:
        return []
    out = []
    for f in sorted(session_files(), key=lambda f: f.stat().st_mtime, reverse=True)[:400]:
        hits, snip = 0, ""
        try:
            with open(f, encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    if q not in line.lower():
                        continue
                    try:
                        e = json.loads(line)
                    except ValueError:
                        continue
                    if e.get("isSidechain"):
                        continue
                    if e.get("type") == "user" and is_real_user(e):
                        text = text_of(e["message"]["content"])
                    elif e.get("type") == "assistant":
                        text = text_of((e.get("message") or {}).get("content"))
                    else:
                        continue
                    i = text.lower().find(q)
                    if i < 0:
                        continue
                    hits += 1
                    if not snip:
                        snip = snippet(text, i, len(q))
            meta = session_meta(f) if hits else None
        except OSError:
            continue
        if meta:
            out.append({**meta, "snippet": snip, "hits": hits})
            if len(out) >= limit:
                break
    return out


# ---------------------------------------------------------------- files

SKIP_DIRS = {"node_modules", "__pycache__", "bin", "obj", "venv", ".venv"}
TEXT_EXT = {".md", ".markdown", ".mdx", ".txt", ".log", ".json", ".yml", ".yaml", ".toml", ".ini", ".env",
            ".cs", ".csproj", ".sln", ".py", ".js", ".ts", ".tsx", ".jsx", ".css", ".scss", ".sql", ".sh",
            ".xml", ".java", ".go", ".rs", ".kt", ".swift", ".csv", ".tsv", ".mmd", ".http"}


def list_dir(p):
    d = Path(p or Path.home()).expanduser().resolve()
    if d.is_file():
        d = d.parent
    if not d.is_dir():
        raise RuntimeError(f"Không mở được thư mục: {d}")
    if not path_readable(d):
        raise RuntimeError(f"Thư mục bị chặn: {d}")
    out = []
    for c in d.iterdir():
        if c.name.startswith(".") or c.name in SKIP_DIRS:
            continue
        try:
            st = c.stat()
            is_dir = c.is_dir()
        except OSError:
            continue
        out.append({"name": c.name, "dir": is_dir, "size": st.st_size, "mtime": st.st_mtime})
    # thư mục theo tên, file mới sửa lên đầu
    out.sort(key=lambda e: (0, e["name"].lower(), 0) if e["dir"] else (1, "", -e["mtime"]))
    return {"path": str(d), "parent": str(d.parent), "entries": out[:3000]}


# ---------------------------------------------------------------- gợi ý @file và /lệnh trong ô nhập

WALK_SKIP = SKIP_DIRS | {"dist", "build", "target", "out", "coverage", "Pods", "DerivedData"}
_file_cache = {}  # cwd -> (time, [đường dẫn tương đối])


def project_files(cwd, limit=30000):
    d = Path(cwd or Path.home()).expanduser().resolve()
    hit = _file_cache.get(str(d))
    if hit and time.time() - hit[0] < 30:
        return d, hit[1]
    out = []
    for root, dirs, files in os.walk(d):
        dirs[:] = sorted(x for x in dirs if not x.startswith(".") and x not in WALK_SKIP)
        rel = os.path.relpath(root, d)
        rel = "" if rel == "." else rel + "/"
        out.extend(rel + x + "/" for x in dirs)
        out.extend(rel + f for f in sorted(files) if not f.startswith("."))
        if len(out) >= limit or (d == Path.home() and rel.count("/") >= 2):
            dirs[:] = []  # thư mục home rất lớn: chỉ đi 3 cấp
        if len(out) >= limit:
            break
    _file_cache[str(d)] = (time.time(), out)
    return d, out


def complete_files(cwd, q, n=40):
    """@ trong ô nhập: khớp tên file trước, rồi đường dẫn, rồi khớp rời từng ký tự (fuzzy)."""
    _, files = project_files(cwd)
    q = (q or "").lower()
    scored = []
    for f in files:
        fl = f.lower()
        base = fl.rstrip("/").rsplit("/", 1)[-1]
        if not q:
            score = fl.count("/")
        elif base.startswith(q):
            score = 0
        elif q in base:
            score = 1
        elif q in fl:
            score = 2
        else:
            it = iter(fl)
            if not all(c in it for c in q):
                continue
            score = 3
        scored.append((score, len(f), f))
    return [f for *_, f in sorted(scored)[:n]]


INIT_CACHE = CONFIG_PATH.with_name(".init-cache.json")  # để lần mở app sau vẫn có gợi ý / trước khi chạy claude
try:
    LAST_INIT = json.loads(INIT_CACHE.read_text("utf-8"))  # slash_commands / skills / agents từ init gần nhất
except (OSError, ValueError):
    LAST_INIT = {}
BUILTIN_DESC = {
    "clear": "Bắt đầu phiên mới cùng thư mục (xử lý trong CC Desk)",
    "compact": "Nén hội thoại để giảm context", "context": "Xem context đang dùng bao nhiêu token",
    "init": "Tạo CLAUDE.md cho dự án", "usage": "Xem hạn mức sử dụng", "model": "Đổi model (dùng ô chọn model bên dưới)",
    "mcp": "Trạng thái MCP server", "agents": "Danh sách subagent", "code-review": "Review code thay đổi",
    "security-review": "Review bảo mật thay đổi đang chờ", "simplify": "Dọn gọn code vừa đổi", "recap": "Tóm tắt phiên",
    "rename": "Đổi tên phiên", "insights": "Phân tích các phiên gần đây", "debug": "Hỗ trợ debug",
}


def frontmatter(path):
    try:
        text = Path(path).read_text("utf-8", errors="replace")[:4000]
    except OSError:
        return {}, ""
    meta, body = {}, text
    m = re.match(r"^---\s*\n(.*?)\n---\s*\n?(.*)", text, flags=re.S)
    if m:
        body = m.group(2)
        key = None
        for line in m.group(1).splitlines():
            if key and (line.startswith((" ", "\t")) or not line.strip()):  # dòng tiếp của "key: >-" hoặc "key: |"
                meta[key] = (meta[key] + " " + line.strip()).strip()
                continue
            k, _, v = line.partition(":")
            key = None
            v = v.strip()
            if v in (">", ">-", ">+", "|", "|-", "|+"):
                key, meta[k.strip()] = k.strip(), ""
            elif v:
                meta[k.strip()] = v.strip("'\"")
    first = next((l.strip("# ").strip() for l in body.splitlines() if l.strip()), "")
    return meta, first


def list_commands(cwd):
    """Lệnh / cho ô nhập: lệnh + skill của dự án và của user (có mô tả), cộng danh sách claude báo ở init."""
    cmds, descs = {}, {}  # descs: tên skill trần → mô tả, để gắn cho tên claude báo kiểu "plugin:tên"
    proj, user = Path(cwd or Path.home()).expanduser().resolve() / ".claude", (Path.home() / ".claude").resolve()
    roots = ([("dự án", proj)] if proj != user else []) + [("user", user)]
    for src, base in roots:
        for f in sorted((base / "commands").glob("**/*.md")):
            name = str(f.relative_to(base / "commands"))[:-3].replace(os.sep, ":")
            meta, first = frontmatter(f)
            cmds.setdefault(name, {"name": name, "desc": meta.get("description") or first, "src": src})
        # skill lồng nhau (vd skills/synced/<id>/docs) là skill đồng bộ/plugin: claude đặt tên có tiền tố, chỉ lấy mô tả
        for f in sorted((base / "skills").glob("**/SKILL.md")):
            meta, first = frontmatter(f)
            name, desc = meta.get("name") or f.parent.name, meta.get("description") or first
            descs.setdefault(name, desc)
            if f.parent.parent == base / "skills":
                cmds.setdefault(name, {"name": name, "desc": desc, "src": "skill " + src})
    for f in sorted((Path.home() / ".claude" / "plugins").glob("**/skills/*/SKILL.md"))[:500]:
        meta, first = frontmatter(f)
        descs.setdefault(meta.get("name") or f.parent.name, meta.get("description") or first)
    hidden = set(LAST_INIT.get("terminal_slash_commands") or [])
    skills = set(LAST_INIT.get("skills") or [])
    for name in [*(LAST_INIT.get("slash_commands") or []), *skills]:
        if name not in hidden and not name.startswith("__"):
            bare = name.rsplit(":", 1)[-1]
            cmds.setdefault(name, {"name": name, "desc": BUILTIN_DESC.get(name) or descs.get(name) or descs.get(bare, ""),
                                   "src": "skill" if name in skills else "claude"})
    for name, desc in BUILTIN_DESC.items():
        cmds.setdefault(name, {"name": name, "desc": desc, "src": "claude"})
    for c in cmds.values():
        c["desc"] = re.sub(r"\s+", " ", c["desc"] or "")[:160]
    return sorted(cmds.values(), key=lambda c: c["name"])


# ---------------------------------------------------------------- hạn mức gói Claude (phiên 5 giờ / tuần)

USAGE = {"windows": {}, "at": 0, "source": "", "refreshing": False}  # windows: tên → {used: %, resetsAt: epoch}
USAGE_LOCK = threading.Lock()
USAGE_STALE = 600  # dữ liệu cũ hơn 10 phút thì hỏi lại claude khi UI cần


ACCOUNT_USAGE_PATH = CONFIG_PATH.with_name(".account-usage.json")  # hạn mức gần nhất của từng tài khoản ("" = đăng nhập chính)
try:
    ACCOUNT_USAGE = json.loads(ACCOUNT_USAGE_PATH.read_text("utf-8"))
except (OSError, ValueError):
    ACCOUNT_USAGE = {}


def remember_account_usage(aid, wins):
    ACCOUNT_USAGE[aid or ""] = {"windows": {**(ACCOUNT_USAGE.get(aid or "") or {}).get("windows", {}), **wins}, "at": time.time()}
    try:
        atomic_write_json(ACCOUNT_USAGE_PATH, {k: dict(v) if isinstance(v, dict) else v for k, v in list(ACCOUNT_USAGE.items())})
    except Exception as e:  # noqa: BLE001
        print("⚠ không lưu được account-usage:", e)


def usage_from_event(info, aid=None):
    """rate_limit_event trong stream-json: có sẵn % đã dùng + giờ làm mới của từng cửa sổ."""
    wins = {k: {"used": round(float(v.get("utilization") or 0) * 100), "resetsAt": int(v.get("resetsAt") or 0)}
            for k, v in (info.get("unifiedWindows") or {}).items() if isinstance(v, dict)}
    if wins:
        USAGE.update(windows={**USAGE["windows"], **wins}, at=time.time(), source="stream", status=info.get("status"),
                     overage=bool(info.get("isUsingOverage")))
        remember_account_usage((CFG.get("account") or "") if aid is None else aid, wins)


def parse_reset(text, now=None):
    """'Oct 9 at 1:09pm (Asia/Saigon)' / '1:09pm (Asia/Saigon)' → epoch; không đọc được thì None."""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    m = re.match(r"\s*(.+?)\s*(?:\(([^)]+)\))?\s*$", text or "")
    when, tzname = (m.group(1), m.group(2)) if m else (text, None)
    try:
        tz = ZoneInfo(tzname) if tzname else None
    except Exception:  # noqa: BLE001
        tz = None
    now = now or datetime.now(tz)
    when = when.replace(" at ", " ").strip()
    for fmt in ("%b %d %I:%M%p", "%b %d %I%p", "%b %d", "%I:%M%p", "%I%p"):
        try:
            d = datetime.strptime(when, fmt)
        except ValueError:
            continue
        if "%b" in fmt:
            d = d.replace(year=now.year, tzinfo=tz)
            if d.timestamp() < now.timestamp() - 86400:  # "Jan 2" khi đang tháng 12 → năm sau
                d = d.replace(year=now.year + 1)
        else:
            d = now.replace(hour=d.hour, minute=d.minute, second=0, microsecond=0)
            if d.timestamp() < now.timestamp():
                d = d.fromtimestamp(d.timestamp() + 86400, tz)
        return int(d.timestamp())
    return None


def usage_from_text(text):
    """Kết quả lệnh /usage (dạng chữ) → windows. 'Current session' = cửa sổ 5 giờ, 'Current week (all models)' = 7 ngày."""
    wins = {}
    for line in (text or "").splitlines():
        m = re.match(r"\s*Current (session|week(?: \(([^)]+)\))?):\s*(\d+)% used(?:\s*·\s*resets (.+))?", line)
        if not m:
            continue
        kind, scope, used, reset = m.groups()
        if kind == "session":
            key = "five_hour"
        elif not scope or scope.lower() == "all models":
            key = "seven_day"
        else:
            key = "seven_day_" + re.sub(r"[^a-z0-9]+", "_", scope.lower()).strip("_")
        wins[key] = {"used": int(used), "resetsAt": parse_reset(reset) if reset else None,
                     **({"label": scope} if scope and key != "seven_day" else {})}
    return wins


def claude_usage_probe():
    """Chạy `claude -p /usage` (lệnh nội bộ: không gọi model, không tốn token, không lưu phiên).
    Một lần chạy lấy được cả init (danh sách lệnh / skill cho gợi ý /) lẫn hạn mức."""
    exe = claude_bin()
    if not exe or os.environ.get("CCDESK_NO_WARMUP"):
        return
    with USAGE_LOCK:
        if USAGE["refreshing"]:
            return
        USAGE["refreshing"] = True
    env = account_env()
    proc = None
    try:
        proc = subprocess.Popen([exe, "-p", "--output-format", "stream-json", "--verbose", "--no-session-persistence"],
                                cwd=str(Path.home()), env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, text=True, encoding="utf-8", errors="replace")
        timer = threading.Timer(90, proc.kill)
        timer.start()
        proc.stdin.write("/usage")
        proc.stdin.close()
        for line in proc.stdout:
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if e.get("type") == "system" and e.get("subtype") == "init":
                LAST_INIT.update({k: e.get(k) for k in ("slash_commands", "terminal_slash_commands", "skills", "agents")})
                try:
                    atomic_write_json(INIT_CACHE, dict(LAST_INIT), ensure_ascii=False)
                except Exception as ex:  # noqa: BLE001
                    print("⚠ không lưu được init-cache:", ex)
            elif e.get("type") == "result":
                wins = usage_from_text(e.get("result") or "")
                if wins:
                    USAGE.update(windows={**USAGE["windows"], **wins}, at=time.time(), source="usage")
                    remember_account_usage(CFG.get("account") or "", wins)
                break
        timer.cancel()
    except (OSError, ValueError):
        pass
    finally:
        USAGE["refreshing"] = False
        if proc:
            proc.kill()
            proc.wait()


# ---------------------------------------------------------------- tài khoản Claude (đổi / đăng xuất)

AUTH = {"status": None, "at": 0, "login": {"state": "idle"}}  # login.state: idle | starting | waiting | done | error
AUTH_PROC = {"p": None}
AUTH_LOCK = threading.Lock()


def claude_env():
    # bỏ cả CLAUDE_CONFIG_DIR / token: app khởi động lại từ một phiên tài khoản phụ sẽ thừa hưởng chúng
    # → "đăng nhập chính" bị hiện thành tài khoản phụ. Tài khoản phụ được gắn lại ở target_env.
    return {k: v for k, v in os.environ.items()
            if k not in ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CONFIG_DIR", "CLAUDE_CODE_OAUTH_TOKEN")}


def status_of(env):
    """`claude auth status --json` với env cho trước (thư mục cấu hình của một tài khoản)."""
    exe = claude_bin()
    if not exe:
        return {"loggedIn": None}
    try:
        r = subprocess.run([exe, "auth", "status", "--json"], capture_output=True, text=True, timeout=20, env=env)
        d = json.loads(r.stdout or "{}")
        return {k: d.get(k) for k in ("loggedIn", "email", "subscriptionType", "authMethod", "orgName", "apiProvider")}
    except (OSError, ValueError, subprocess.SubprocessError):
        return {"loggedIn": None}


def auth_status(refresh=False):
    """`claude auth status --json`: email, gói (pro/max…), cách đăng nhập. Cache 30 s."""
    exe = claude_bin()
    if exe and (refresh or time.time() - AUTH["at"] > 30):
        try:
            r = subprocess.run([exe, "auth", "status", "--json"], capture_output=True, text=True, timeout=20, env=claude_env())
            d = json.loads(r.stdout or "{}")
            AUTH["status"] = {k: d.get(k) for k in ("loggedIn", "email", "subscriptionType", "authMethod", "orgName", "apiProvider")}
        except (OSError, ValueError, subprocess.SubprocessError):
            AUTH["status"] = AUTH["status"] or {"loggedIn": None}
        AUTH["at"] = time.time()
    return {"status": AUTH["status"], "login": AUTH["login"], "busy": bool(RUNS), **public_accounts()}


def auth_login(email="", console=False, label="", new_account=False):
    """Chạy `claude auth login`: lấy link đăng nhập cho UI mở, chờ anh dán mã (UI gửi qua auth_code).
    new_account=True: đăng nhập vào thư mục cấu hình mới (~/.claude-accounts/<id>) → thêm tài khoản đầy đủ tính năng,
    đăng nhập chính giữ nguyên."""
    exe = claude_bin()
    if not exe:
        raise RuntimeError("Không tìm thấy lệnh claude")
    if RUNS and not new_account:
        raise RuntimeError("Đang có lượt chạy, đợi xong (hoặc Dừng) rồi đổi tài khoản")
    if email and not re.fullmatch(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", email):
        raise RuntimeError("Email không hợp lệ")
    label = re.sub(r"\s+", " ", str(label or "")).strip()[:60]
    target = None
    if new_account:
        if not (label or email):
            raise RuntimeError("Đặt tên gợi nhớ hoặc email cho tài khoản")
        aid = secrets.token_hex(4)
        target = {"id": aid, "label": label or email, "dir": str(ACCOUNTS_ROOT / aid)}
        prepare_account_dir(Path(target["dir"]))
    with AUTH_LOCK:
        if AUTH_PROC["p"] and AUTH_PROC["p"].poll() is None:
            AUTH_PROC["p"].kill()
        cmd = [exe, "auth", "login"] + (["--console"] if console else []) + (["--email", email] if email else [])
        env = target_env(target)
        env["BROWSER"] = "/usr/bin/true"  # UI tự mở link trong đúng cửa sổ Chrome đang dùng
        p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env)
        AUTH_PROC["p"] = p
        AUTH_PROC["target"] = target
        before = (status_of(target_env(target)) if target else auth_status(refresh=True)["status"]) or {}
        AUTH["login"] = {"state": "starting", "url": "", "output": "", "account": bool(target), "label": (target or {}).get("label")}
        AUTH_PROC["before"] = (before.get("loggedIn"), before.get("email"))

    def pump():
        buf = b""
        while True:
            chunk = p.stdout.read1(4096) if hasattr(p.stdout, "read1") else p.stdout.read(1)
            if not chunk:
                break
            buf += chunk
            text = buf.decode("utf-8", "replace")
            m = re.search(r"https://\S+oauth/authorize\S+", text)
            if m and AUTH_PROC["p"] is p:
                AUTH["login"].update(state="waiting", url=m.group(0))
            if AUTH_PROC["p"] is p:
                AUTH["login"]["output"] = re.sub(r"https://\S+", "[link]", text)[-600:]
                if re.search(r"Login successful|Logged in|Successfully logged", text):
                    login_done(p)
        rc = p.wait()
        if AUTH_PROC["p"] is not p or AUTH["login"].get("state") == "done":
            return
        if rc == 0:
            login_done(p)
        elif AUTH["login"].get("state") != "idle":
            AUTH["login"] = {"state": "error", "output": AUTH["login"].get("output", ""), "code": rc}

    threading.Thread(target=pump, daemon=True).start()
    return {"ok": True}


def login_done(p):
    """Đăng nhập xong: cập nhật trạng thái, dọn tiến trình (CLI có thể vẫn chờ stdin dù đã đăng nhập)."""
    if AUTH["login"].get("state") == "done":
        return
    target = AUTH_PROC.get("target") if AUTH_PROC.get("p") is p else None
    if target:
        st = status_of(target_env(target))
        if not st.get("loggedIn"):
            AUTH["login"] = {"state": "error", "code": "not-logged-in", "output": "Chưa thấy đăng nhập trong thư mục tài khoản mới."}
            return
        if any(a.get("email") and a.get("email") == st.get("email") for a in accounts() if a.get("dir")):
            AUTH["login"] = {"state": "error", "code": "dup", "output": f"{st.get('email')} đã có trong danh sách."}
            return
        add = {**target, "email": st.get("email"), "plan": st.get("subscriptionType"), "added": int(time.time()),
               "kind": "login", "use_credit": False}
        save_accounts(accounts() + [add])
        AUTH["login"] = {"state": "done", "email": st.get("email"), "plan": st.get("subscriptionType"), "account": True, "label": add["label"]}
        if p.poll() is None:
            threading.Timer(2, lambda: p.poll() is None and p.kill()).start()
        return
    st = auth_status(refresh=True)["status"] or {}
    AUTH["login"] = {"state": "done", "email": st.get("email"), "plan": st.get("subscriptionType")}
    USAGE.update(windows={}, at=0)  # tài khoản mới: hạn mức + danh sách skill khác, hỏi lại claude
    threading.Thread(target=claude_usage_probe, daemon=True).start()
    if p.poll() is None:
        threading.Timer(2, lambda: p.poll() is None and p.kill()).start()


def watch_login(p, sent):
    """Sau khi gửi mã: mỗi 3 s hỏi auth status; tài khoản đổi thì xong, quá 90 s thì báo lỗi (không treo)."""
    while AUTH_PROC["p"] is p and AUTH["login"].get("state") == "verifying":
        time.sleep(3)
        if AUTH_PROC["p"] is not p or AUTH["login"].get("state") != "verifying":
            return
        target = AUTH_PROC.get("target")
        st = (status_of(target_env(target)) if target else auth_status(refresh=True)["status"]) or {}
        if st.get("loggedIn") and (st.get("loggedIn"), st.get("email")) != AUTH_PROC.get("before"):
            return login_done(p)
        if time.time() - sent > 90:
            out = AUTH["login"].get("output", "")
            AUTH["login"] = {"state": "error", "code": "timeout", "output": "Quá 90 giây chưa đăng nhập xong. " + out[-200:]}
            if p.poll() is None:
                p.kill()
            return


def auth_code(code):
    p = AUTH_PROC["p"]
    if not p or p.poll() is not None:
        raise RuntimeError("Phiên đăng nhập đã kết thúc, bấm Đổi tài khoản lại")
    code = (code or "").strip()
    if not code or len(code) > 4000 or any(c in code for c in "\r\n"):
        raise RuntimeError("Mã không hợp lệ")
    AUTH["login"]["state"] = "verifying"
    p.stdin.write(code.encode() + b"\n")
    p.stdin.flush()
    p.stdin.close()  # CLI có thể chờ hết stdin mới thoát dù đã đăng nhập xong
    threading.Thread(target=watch_login, args=(p, time.time()), daemon=True).start()
    return {"ok": True}


def auth_cancel():
    p = AUTH_PROC["p"]
    target = AUTH_PROC.get("target")
    AUTH_PROC.update(p=None, target=None)
    AUTH["login"] = {"state": "idle"}
    if target and not any(a.get("id") == target["id"] for a in accounts()):
        shutil.rmtree(target["dir"], ignore_errors=True)  # huỷ giữa chừng: dọn thư mục tài khoản chưa dùng
    if p and p.poll() is None:
        p.kill()
    return {"ok": True}


def auth_logout():
    if RUNS:
        raise RuntimeError("Đang có lượt chạy, đợi xong rồi đăng xuất")
    exe = claude_bin()
    r = subprocess.run([exe, "auth", "logout"], capture_output=True, text=True, timeout=30, env=claude_env())
    USAGE.update(windows={}, at=0)
    return {"ok": r.returncode == 0, **auth_status(refresh=True)}


# ---------------------------------------------------------------- nhiều tài khoản: token dài hạn (claude setup-token)
# Mỗi tài khoản thêm một lần bằng `claude setup-token` (token 1 năm, quyền user:inference). Chọn tài khoản = truyền
# CLAUDE_CODE_OAUTH_TOKEN khi chạy claude; "đăng nhập chính" (Keychain) giữ nguyên, lịch sử / skill / settings dùng chung.

ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*(?:\x07|\x1b\\\\)|\x1b[=>()][0-9A-B]?")
TOKEN_RE = re.compile(r"sk-ant-oat\d*-[A-Za-z0-9_\-]{20,}")
ADD = {"state": "idle"}  # idle | starting | waiting | verifying | done | error
ADD_PROC = {"p": None, "fd": None}


def accounts():
    """Tài khoản thêm: token (setup-token, chỉ gọi model) hoặc dir (đăng nhập đầy đủ trong thư mục cấu hình riêng)."""
    return [a for a in CFG.get("accounts") or [] if isinstance(a, dict) and (a.get("token") or a.get("dir"))]


# ---- tài khoản đăng nhập đầy đủ: CLAUDE_CONFIG_DIR riêng, dùng chung lịch sử / skill / settings / MCP với ~/.claude
ACCOUNTS_ROOT = Path.home() / ".claude-accounts"
SHARED_ITEMS = ("projects", "skills", "agents", "commands", "hooks", "plugins", "scripts", "chrome", "ide", "sessions",
                "file-history", "todos", "plans", "output-styles", "paste-cache", "settings.json", "settings.local.json",
                "CLAUDE.md", "history.jsonl", "keybindings.json")  # KHÔNG chia sẻ: đăng nhập, .claude.json, session-env, telemetry
SHARED_JSON_TOP = ("mcpServers", "hasCompletedOnboarding", "lastOnboardingVersion", "claudeInChromeDefaultEnabled",
                   "hasCompletedClaudeInChromeOnboarding", "installMethod", "autoUpdates", "theme", "bypassPermissionsModeAccepted")
SHARED_JSON_PROJECT = ("mcpServers", "enabledMcpjsonServers", "disabledMcpjsonServers", "hasTrustDialogAccepted", "allowedTools")


def prepare_account_dir(d):
    """Tạo thư mục cấu hình cho tài khoản: symlink phần dùng chung từ ~/.claude, chép cấu hình MCP từ ~/.claude.json."""
    d = Path(d)
    d.mkdir(parents=True, exist_ok=True)
    os.chmod(d, 0o700)
    base = Path.home() / ".claude"
    for name in SHARED_ITEMS:
        src, dst = base / name, d / name
        if src.exists() and not dst.exists() and not dst.is_symlink():
            dst.symlink_to(src)
    sync_claude_json(d)


def sync_claude_json(d):
    """Gộp MCP server, onboarding, trust thư mục… từ ~/.claude.json vào <dir>/.claude.json (giữ oauthAccount của nó)."""
    src = Path.home() / ".claude.json"
    dst = Path(d) / ".claude.json"
    try:
        main = json.loads(src.read_text())
    except (OSError, ValueError):
        return
    try:
        cur = json.loads(dst.read_text()) if dst.exists() else {}
    except (OSError, ValueError):
        return  # file đang ghi dở / hỏng: để claude tự xử lý, không ghi đè
    new = dict(cur)
    for k in SHARED_JSON_TOP:
        if k in main:
            new[k] = main[k]
    projs = dict(new.get("projects") or {})
    for path, pv in (main.get("projects") or {}).items():
        if isinstance(pv, dict):
            q = dict(projs.get(path) or {})
            q.update({k: pv[k] for k in SHARED_JSON_PROJECT if k in pv})
            projs[path] = q
    new["projects"] = projs
    if new != cur:
        tmp = dst.with_name(".claude.json.ccd-tmp")
        tmp.write_text(json.dumps(new, indent=2, ensure_ascii=False))
        os.chmod(tmp, 0o600)
        os.replace(tmp, dst)


def target_env(a, env=None):
    """env để gọi claude bằng tài khoản a (None = đăng nhập chính)."""
    env = dict(env if env is not None else claude_env())
    env.pop("CLAUDE_CODE_OAUTH_TOKEN", None)
    env.pop("CLAUDE_CONFIG_DIR", None)
    if a and a.get("dir"):
        env["CLAUDE_CONFIG_DIR"] = a["dir"]
    elif a and a.get("token"):
        env["CLAUDE_CODE_OAUTH_TOKEN"] = a["token"]
    return env


def credit_on(aid):
    """Tài khoản này có bật chạy tiếp bằng usage credits khi gần hết hạn mức gói không."""
    if not aid:
        return bool(CFG.get("quota_use_credit"))
    return bool(next((a.get("use_credit") for a in accounts() if a["id"] == aid), False))


def set_credit(aid, on):
    aid = aid or ""
    if not aid:
        data = migrate_v1(read_cfg_file())
        data["quota_use_credit"] = bool(on)
        write_cfg_file(data)
        CFG["quota_use_credit"] = bool(on)
        return public_accounts()
    lst = accounts()
    if not any(a["id"] == aid for a in lst):
        raise RuntimeError("Không có tài khoản này")
    for a in lst:
        if a["id"] == aid:
            a["use_credit"] = bool(on)
    save_accounts(lst)
    return public_accounts()


def active_account():
    aid = CFG.get("account") or ""
    return next((a for a in accounts() if a.get("id") == aid), None)


def account_env(env=None):
    """env cho mọi lần gọi claude: có tài khoản token đang chọn thì dùng token đó."""
    a = active_account()
    if a and a.get("dir"):
        try:
            prepare_account_dir(a["dir"])  # symlink mới (skill/agent mới tạo) + MCP mới thêm ở đăng nhập chính
        except OSError:
            pass
    return target_env(a, env)


def public_accounts():
    act = CFG.get("account") or ""
    return {"active": act if active_account() else "", "mainCredit": bool(CFG.get("quota_use_credit")), "accounts": [
        {"id": a["id"], "label": a.get("label") or "Tài khoản", "added": a.get("added"), "until": a.get("until"),
         "kind": "login" if a.get("dir") else "token", "email": a.get("email"), "plan": a.get("plan"),
         "useCredit": bool(a.get("use_credit")),
         **({"expires": (a.get("added") or 0) + 365 * 86400, "tail": a["token"][-4:]} if a.get("token") else {})}
        for a in accounts()], "add": ADD}


def save_accounts(lst, active=None):
    data = migrate_v1(read_cfg_file())
    data["accounts"] = lst
    if active is not None:
        data["account"] = active
    write_cfg_file(data)
    CFG.clear()
    CFG.update(load_cfg())
    global _cfg_mtime
    _cfg_mtime = cfg_mtime()


def add_account(label):
    exe = claude_bin()
    if not exe:
        raise RuntimeError("Không tìm thấy lệnh claude")
    label = re.sub(r"\s+", " ", str(label or "")).strip()[:60]
    if not label:
        raise RuntimeError("Đặt tên gợi nhớ cho tài khoản (vd email)")
    cancel_add()
    import fcntl, pty, struct, termios
    m, sl = pty.openpty()
    fcntl.ioctl(sl, termios.TIOCSWINSZ, struct.pack("HHHH", 50, 4000, 0, 0))  # rộng để link + token không bị xuống dòng
    env = claude_env()
    env.pop("CLAUDE_CODE_OAUTH_TOKEN", None)
    env.update(BROWSER="/usr/bin/true", TERM="xterm-256color")
    p = subprocess.Popen([exe, "setup-token"], stdin=sl, stdout=sl, stderr=sl, env=env, close_fds=True, start_new_session=True)
    os.close(sl)
    ADD_PROC.update(p=p, fd=m)
    ADD.clear()
    ADD.update(state="starting", label=label, url="")

    def screen(raw):
        """Màn hình TUI → chữ: lệnh dịch con trỏ sang phải thành dấu cách (nếu không chữ dính nhau), bỏ mã màu."""
        t = raw.decode("utf-8", "replace")
        t = re.sub(r"\x1b\[(\d*)C", lambda mm: " " * int(mm.group(1) or 1), t)
        return ANSI_RE.sub("", t).replace("\r", "\n")

    def tail(text):
        lines = []
        for ln in text.split("\n"):
            ln = re.sub(r"\s+", " ", ln).strip()
            if ln and not set(ln) <= set("*·✢✳✶✻✽.") and ln not in lines:
                lines.append(ln)
        out = " · ".join(lines[-3:])
        return TOKEN_RE.sub("[token]", re.sub(r"https://\S+", "[link]", out))[-300:]

    def pump():
        raw = b""
        import select as _select
        while True:
            # đọc có hạn giờ để còn kiểm tra quá hạn (TUI đứng chờ, không in gì nữa)
            r, _, _ = _select.select([m], [], [], 1.0)
            if ADD_PROC["p"] is not p:
                break
            if not r:
                if ADD.get("state") == "verifying" and time.time() - ADD.get("sent", time.time()) > 90:
                    ADD.update(state="error", output="Quá 90 giây không nhận được token. " + tail(screen(raw)))
                    p.kill()
                    break
                if p.poll() is not None:
                    break
                continue
            try:
                chunk = os.read(m, 8192)
            except OSError:
                break
            if not chunk:
                break
            raw += chunk
            ADD_PROC["read"] = len(raw)
            text = screen(raw)
            # chỉ xét phần sau lúc gửi mã để không bắt nhầm chữ "error" trên màn hình chào
            after = screen(raw[ADD.get("mark", 0):]) if ADD.get("state") == "verifying" else ""
            if after and re.search(r"OAuth error|wasn.t accepted|expired|Press Enter to retry|[Ff]ailed|Invalid code", after):
                ADD.update(state="error", output=tail(after))
                p.kill()
                break
            if ADD.get("state") == "verifying":
                ADD["screen"] = tail(after)
            url = re.search(r"https://\S+/oauth/authorize\S+", text)
            if url and ADD["state"] == "starting":
                ADD.update(state="waiting", url=url.group(0))
            tok = TOKEN_RE.search(text)
            if tok:
                lst = accounts() + [{"id": secrets.token_hex(4), "label": label, "token": tok.group(0), "added": int(time.time())}]
                save_accounts(lst)
                ADD.clear()
                ADD.update(state="done", label=label)
                break
        try:
            p.wait(timeout=5)
        except subprocess.TimeoutExpired:
            p.kill()
        if ADD_PROC["p"] is p:
            ADD_PROC.update(p=None, fd=None)
            if ADD.get("state") not in ("done", "idle", "error"):
                ADD.update(state="error", output=tail(screen(raw)) or "setup-token đã dừng mà không trả token")
        try:
            os.close(m)
        except OSError:
            pass

    threading.Thread(target=pump, daemon=True).start()
    return {"ok": True}


def add_account_code(code):
    p, fd = ADD_PROC["p"], ADD_PROC["fd"]
    if not p or p.poll() is not None or fd is None:
        raise RuntimeError("Phiên thêm tài khoản đã kết thúc, bấm Thêm lại")
    code = (code or "").strip()
    if not code or len(code) > 4000 or any(c in code for c in "\r\n\x1b\x03"):
        raise RuntimeError("Mã không hợp lệ")
    ADD.update(state="verifying", sent=time.time(), mark=ADD_PROC.get("read", 0))
    # TUI bật bracketed paste (\x1b[?2004h): gửi mã + Enter cùng lúc thì Enter bị coi là chữ được dán, mã không được gửi.
    # Nên dán mã trong cặp \x1b[200~ … \x1b[201~ rồi mới nhấn Enter riêng.
    os.write(fd, b"\x1b[200~" + code.encode() + b"\x1b[201~")
    time.sleep(0.4)
    os.write(fd, b"\r")
    return {"ok": True}


def cancel_add():
    p = ADD_PROC["p"]
    ADD_PROC.update(p=None, fd=None)
    ADD.clear()
    ADD.update(state="idle")
    if p and p.poll() is None:
        p.kill()
    return {"ok": True}


def use_account(aid):
    if RUNS:
        raise RuntimeError("Đang có lượt chạy, đợi xong rồi đổi tài khoản")
    aid = aid or ""
    if aid and not any(a["id"] == aid for a in accounts()):
        raise RuntimeError("Không có tài khoản này")
    save_accounts(accounts(), active=aid)
    USAGE.update(windows={}, at=0)  # hạn mức tính theo tài khoản: hỏi lại
    threading.Thread(target=claude_usage_probe, daemon=True).start()
    return public_accounts()


def remove_account(aid):
    # tài khoản đăng nhập đầy đủ: chỉ bỏ khỏi CC Desk, thư mục ~/.claude-accounts/<id> giữ nguyên (xoá tay nếu muốn)
    lst = [a for a in accounts() if a["id"] != aid]
    save_accounts(lst, active="" if (CFG.get("account") or "") == aid else None)
    return public_accounts()


def get_usage(refresh=False):
    if refresh or time.time() - USAGE["at"] > USAGE_STALE:
        threading.Thread(target=claude_usage_probe, daemon=True).start()
    return {**USAGE, "now": time.time(), "kiro": kiro_today()}


refresh_init_cache = claude_usage_probe  # tên cũ


UPLOAD_DIR = ".ccdesk/uploads"  # thư mục ẩn trong dự án, viewer không liệt kê
UPLOAD_MAX = 25 * 1024 * 1024


def save_upload(cwd, name, data_b64):
    """Ảnh kéo-thả / dán vào prompt: lưu vào dự án rồi trả đường dẫn để Claude đọc bằng tool Read."""
    d = Path(cwd or Path.home()).expanduser()
    if not d.is_dir():
        raise RuntimeError(f"Thư mục không tồn tại: {d}")
    raw = base64.b64decode(data_b64 or "")
    if not raw:
        raise RuntimeError("File rỗng")
    if len(raw) > UPLOAD_MAX:
        raise RuntimeError(f"File quá lớn (tối đa {UPLOAD_MAX // 1024 // 1024} MB)")
    stem, suffix = os.path.splitext(Path(name or "paste.png").name)
    stem = re.sub(r"[^\w.-]+", "_", stem).strip("._")[:60] or "file"
    suffix = re.sub(r"[^\w.]+", "", suffix)[:10] or ".png"
    target = d / UPLOAD_DIR
    target.mkdir(parents=True, exist_ok=True)
    f = target / f"{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(2)}-{stem}{suffix}"
    f.write_bytes(raw)
    return str(f.resolve())


# ---------------------------------------------------------------- AI tasks (đi qua providers.py)

def md_to_speech(t):
    t = re.sub(r"```.*?```", " (đoạn mã) ", t, flags=re.S)
    t = re.sub(r"`([^`]*)`", r"\1", t)
    t = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", t)
    t = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", t)
    t = re.sub(r"<[^>]+>", " ", t)
    t = re.sub(r"^\s*#{1,6}\s*", "", t, flags=re.M)
    t = re.sub(r"^\s*[-*+]\s+", "", t, flags=re.M)
    t = re.sub(r"^[ \t|:\-]*-{3,}[ \t|:\-]*$", "", t, flags=re.M)
    t = re.sub(r"[*_~|>#]+", " ", t)
    t = re.sub(r"[ \t]+", " ", t)
    t = re.sub(r"\n{3,}", "\n\n", t)
    return t.strip()


def split_text(text, limit=1400):
    parts = re.split(r"(?<=[.!?…:;\n])\s+", text)
    chunks, cur = [], ""
    for s in parts:
        while len(s) > limit:
            chunks.append(s[:limit])
            s = s[limit:]
        if cur and len(cur) + len(s) > limit:
            chunks.append(cur.strip())
            cur = ""
        cur += s + " "
    if cur.strip():
        chunks.append(cur.strip())
    return chunks


def tts_wav(text, voice=None, clean=True):
    prov, t = task_provider("tts")
    voice = voice or t.get("voice")
    if clean:
        text = md_to_speech(text)
    chunks = split_text(text, int(t.get("chunk_chars") or 1400)) or ["(trống)"]
    with ThreadPoolExecutor(max_workers=4) as ex:
        results = list(ex.map(lambda c: prov.tts(t["model"], c, voice), chunks))
    rate = results[0][1]
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"".join(pcm for pcm, _ in results))
    return buf.getvalue()


def stt(audio_b64):
    prov, t = task_provider("stt")
    return prov.stt(t["model"], base64.b64decode(audio_b64))


def parse_json_loose(raw):
    raw = re.sub(r"^```(?:json)?|```$", "", raw.strip()).strip()
    try:
        return json.loads(raw)
    except ValueError:
        m = re.search(r"\{.*\}", raw, flags=re.S)  # model hay nói thêm trước/sau JSON
        if not m:
            raise RuntimeError("Model không trả về JSON: " + raw[:300]) from None
        return json.loads(m.group(0))


def video_script(text, max_slides=8, diagrams=0):
    """diagrams = số sơ đồ mermaid trong nội dung, đã được trình duyệt thay bằng [SƠ ĐỒ k]."""
    prov, t = task_provider("text")
    diag = ""
    if diagrams:
        diag = (f'\nNội dung có {diagrams} sơ đồ, đánh dấu [SƠ ĐỒ 1]…[SƠ ĐỒ {diagrams}]. Slide nào minh hoạ bằng sơ đồ thì thêm '
                f'trường "diagram": số thứ tự sơ đồ, khi đó "bullets" để rỗng và "narration" giải thích sơ đồ. '
                f'Nên dùng mỗi sơ đồ đúng một lần.')
    prompt = f"""Chuyển nội dung dưới đây thành kịch bản video thuyết trình ngắn bằng tiếng Việt, tối đa {max_slides} slide.
Trả về JSON đúng dạng:
{{"title": "tiêu đề video", "slides": [{{"title": "tiêu đề slide", "bullets": ["tối đa 4 ý, mỗi ý dưới 12 từ"], "narration": "lời đọc tự nhiên 2-4 câu"}}]}}
Không đọc code nguyên văn mà giải thích ý nghĩa. Thuật ngữ kỹ thuật tiếng Anh giữ nguyên.{diag}

NỘI DUNG:
{text[:60000]}"""
    data = parse_json_loose(prov.text(t["model"], prompt, want_json=True))
    if isinstance(data, list):
        data = {"title": "", "slides": data}
    slides = [s for s in data.get("slides") or [] if isinstance(s, dict)]
    for s in slides:  # model yếu hay trả sai kiểu, chuẩn hoá để trình duyệt khỏi phải đoán
        s["title"] = str(s.get("title") or "")
        s["narration"] = str(s.get("narration") or "")
        s["bullets"] = [str(b) for b in s.get("bullets") or [] if b] if isinstance(s.get("bullets"), list) else []
        d = s.get("diagram")
        try:
            d = int(d)
        except (TypeError, ValueError):
            d = 0
        if 1 <= d <= diagrams:
            s["diagram"] = d
        else:
            s.pop("diagram", None)
    data["slides"] = slides
    data["title"] = str(data.get("title") or "")
    return data


# ---------------------------------------------------------------- claude CLI

def claude_bin():
    exe = shutil.which("claude")
    if exe:
        return exe
    for p in (Path.home() / ".claude/local/claude", Path.home() / ".local/bin/claude",
              Path("/opt/homebrew/bin/claude"), Path("/usr/local/bin/claude")):
        if p.exists():
            return str(p)
    return None


# ---------------------------------------------------------------- HTTP

MIME = {".html": "text/html; charset=utf-8", ".htm": "text/html; charset=utf-8", ".svg": "image/svg+xml",
        ".pdf": "application/pdf", ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
        ".gif": "image/gif", ".webp": "image/webp", ".css": "text/css; charset=utf-8",
        ".js": "text/javascript; charset=utf-8", ".mp4": "video/mp4", ".webm": "video/webm",
        ".wav": "audio/wav", ".mp3": "audio/mpeg"}


def send_control(io, obj):
    with io["lock"]:
        try:
            io["stdin"].write(json.dumps(obj, ensure_ascii=False) + "\n")
            io["stdin"].flush()
            return True
        except (BrokenPipeError, ValueError, OSError):  # claude đã thoát / stdin đã đóng
            return False


def close_stdin(io):
    with io["lock"]:
        io["closed"] = True
        try:
            io["stdin"].close()
        except OSError:
            pass


INJECT_IDLE = 90  # giây: claude không báo đã nhận tin chen (không echo) thì đóng stdin, tránh treo lượt


def inject_message(run_id, text):
    """Gửi thêm tin vào lượt claude đang chạy (như gõ trong terminal khi claude đang làm).
    claude nhận tin ở ranh giới tool kế tiếp; nếu tới lúc đang viết câu trả lời cuối thì chạy thêm 1 lượt cho tin đó.
    Trả id, hoặc None nếu lượt đã kết thúc / stdin đã đóng (UI tự gửi thành lượt mới)."""
    text = (text or "").strip()
    if not text:
        raise RuntimeError("Tin trống")
    io = PENDING.get(run_id)
    if not io:
        return None
    with io["lock"]:
        if io.get("closed"):
            return None
        try:
            io["stdin"].write(json.dumps({"type": "user", "message": {"role": "user", "content": text}}, ensure_ascii=False) + "\n")
            io["stdin"].flush()
        except (BrokenPipeError, ValueError, OSError):
            return None
        iid = secrets.token_hex(4)
        io.setdefault("injects", []).append({"id": iid, "text": text})
    job = JOBS.get(run_id)
    if job:
        job.push({"type": "ccd_inject", "id": iid, "text": text})
    return iid


def echo_of(io, e):
    """Bản echo (--replay-user-messages) của tin người dùng: prompt đầu hoặc tin chen. Trả 'prompt' | id tin chen | None."""
    c = (e.get("message") or {}).get("content")
    if e.get("parent_tool_use_id") or not isinstance(c, str):
        return None
    with io["lock"]:
        if not io.get("prompt_echoed") and c == io.get("prompt"):
            io["prompt_echoed"] = True
            return "prompt"
        inj = io.get("injects") or []
        for k, it in enumerate(inj):
            if it["text"] == c:
                inj.pop(k)
                return it["id"]
    return None


def end_turn(job, io):
    """Có "result": còn tin chen chưa được claude nhận thì giữ stdin để claude chạy tiếp lượt cho tin đó, không thì đóng."""
    with io["lock"]:
        waiting = bool(io.get("injects"))
    if not waiting:
        close_stdin(io)
        return False
    n = len(job.events)

    def idle_close():
        if len(job.events) <= n + 1 and not io.get("closed"):  # không có sự kiện mới: claude không xử lý tin chen
            job.push({"type": "ccd_note", "level": "warn", "text": "Tin gửi thêm chưa được claude nhận: gửi lại sau khi lượt kết thúc."})
            close_stdin(io)
    tm = threading.Timer(INJECT_IDLE, idle_close)
    tm.daemon = True
    tm.start()
    return True


def answer_permission(run_id, request_id, decision, message="", rules=None, via="web"):
    """decision: allow | always | deny. always = allow + lưu quy tắc gợi ý (như "Yes, don't ask again" ở terminal).
    via: web | telegram. Trả lời ở một bên thì bên kia được báo (thẻ 🔐 trên web / tin Telegram)."""
    io = PENDING.get(run_id)
    if not io:
        raise RuntimeError("Lượt chạy này đã kết thúc")
    req = io["asks"].pop(request_id, None)
    if req is None:
        raise RuntimeError("Câu hỏi quyền này đã được trả lời hoặc đã huỷ")
    try:
        extras.record_decision(req, decision)
    except Exception:  # noqa: BLE001
        pass
    if decision in ("allow", "always"):
        resp = {"behavior": "allow", "updatedInput": req.get("input") or {}}
        if decision == "always":
            sugg = req.get("permission_suggestions") or []
            picked = [s for s in sugg if s.get("type") == "addRules"] if rules is None else [sugg[i] for i in rules if 0 <= i < len(sugg)]
            if picked:
                resp["updatedPermissions"] = picked
    else:
        resp = {"behavior": "deny", "message": message.strip() or "Anh đã từ chối trên CC Desk."}
    ok = send_control(io, {"type": "control_response", "response": {"subtype": "success", "request_id": request_id, "response": resp}})
    if not ok:
        raise RuntimeError("Không gửi được câu trả lời: claude đã dừng")
    job = JOBS.get(run_id)
    if job:
        code = job.ask_codes.pop(request_id, "")
        CODES.pop(code, None)
        job.push({"type": "ccd_answered", "request_id": request_id, "decision": decision, "via": via, "message": message.strip()})
        if via == "web" and code in job.tg_sent:
            tg_edit_or_notify(code, f"✓ đã trả lời trên web ({decision})", f"✓ [ccd:{code}] đã trả lời trên web ({decision})")
    return {"ok": True, "behavior": resp["behavior"], "saved_rules": len(resp.get("updatedPermissions") or [])}


# ---------------------------------------------------------------- lượt chạy độc lập với trình duyệt
# Thread đọc stdout của claude và lưu sự kiện vào bộ đệm; tab nào cũng phát lại / theo dõi tiếp được (/api/run/attach).
# Đóng tab không dừng lượt chạy. Lượt đã xong giữ JOB_KEEP giây.

JOB_KEEP = 1800
QUOTA_LOW = 90  # % đã dùng của cửa sổ 5 giờ / tuần: từ mức này thì đổi tài khoản hoặc dừng và bàn giao
CONTINUE_PROMPT = ("(CC Desk) Lượt trước bị dừng giữa chừng để chuyển sang tài khoản Claude khác vì sắp hết hạn mức. "
                   "Hãy tiếp tục đúng công việc đang dở, không làm lại phần đã xong.")


class Job:
    def __init__(self, rid, proc, b, source, account):
        self.rid, self.proc, self.source, self.account = rid, proc, source, account
        self.cwd = str(b.get("cwd") or "")
        self.prompt = str(b.get("prompt") or "")
        self.mode, self.model = b.get("mode") or "", b.get("model") or ""
        self.session_id = b.get("session_id") or ""
        self.chain = int(b.get("_chain") or 0)  # số lần đã tự đổi tài khoản liên tiếp
        self.events = []  # các dòng NDJSON đã phát (không gồm dòng "run" đầu tiên)
        self.cond = threading.Condition()
        self.started, self.ended, self.code = time.time(), None, None
        self.done = False
        self.last_text = ""  # đoạn text cuối của claude (để báo Telegram / task_status)
        self.result = None
        self.tools_open = set()
        self.ask_codes = {}  # request_id -> mã ngắn
        self.tg_sent = set()  # mã đã gửi Telegram
        self.quota_low = False
        self.interrupted = False
        self.next_rid = ""
        self.role, self.verify_cmd, self.verify, self.verifying = "", "", None, False
        self.auto_denied = []  # [{tool, summary, reason}] câu xin quyền bị luật tự từ chối
        self.pipe = str(b.get("_pipe") or "")  # lượt thuộc dây chuyền nào (câu xin quyền luôn báo Telegram)
        self.compacted = None  # compact_metadata nếu lượt này có compact (tự động hoặc /compact)

    def push(self, ev):
        line = ev if isinstance(ev, str) else json.dumps(ev, ensure_ascii=False)
        with self.cond:
            self.events.append(line)
            self.cond.notify_all()

    def finish(self):
        with self.cond:
            self.done = True
            self.ended = time.time()
            self.cond.notify_all()

    def follow(self, start=0):
        """Sinh các dòng từ vị trí start, chờ dòng mới cho tới khi lượt chạy xong."""
        n = max(0, int(start or 0))
        while True:
            with self.cond:
                while n >= len(self.events) and not self.done:
                    self.cond.wait(30)
                batch, done = self.events[n:], self.done
            n += len(batch)
            yield from batch
            if done and n >= len(self.events):
                return

    def project(self):
        return os.path.basename(self.cwd.rstrip("/")) or self.cwd

    def public(self):
        io = PENDING.get(self.rid) or {}
        asks = [{"request_id": k, "code": self.ask_codes.get(k, ""), "request": v} for k, v in (io.get("asks") or {}).items()]
        return {"run_id": self.rid, "session_id": self.session_id, "cwd": self.cwd, "source": self.source,
                "running": not self.done, "started": self.started, "ended": self.ended, "events": len(self.events),
                "asks": asks, "next_run_id": self.next_rid, "code": self.code}


def prune_jobs():
    for rid, j in list(JOBS.items()):
        if j.done and time.time() - (j.ended or 0) > JOB_KEEP:
            JOBS.pop(rid, None)
    for c, v in list(CODES.items()):
        if v.get("kind") != "gate" and time.time() - v.get("at", 0) > 2 * 86400:
            CODES.pop(c, None)


# lệnh nhân viên được tự chạy (build / test / xem git); lệnh khác vẫn hỏi trưởng nhóm. Đổi bằng worker.allowed_tools trong config.json
WORKER_ALLOWED = ["Bash(python3 -m pytest:*)", "Bash(pytest:*)", "Bash(dotnet build:*)", "Bash(dotnet test:*)",
                  "Bash(npm test:*)", "Bash(npm run build:*)", "Bash(npm run lint:*)", "Bash(npx tsc:*)",
                  "Bash(git status:*)", "Bash(git diff:*)", "Bash(git log:*)", "Bash(git show:*)",
                  "Bash(tail:*)", "Bash(head:*)", "Bash(wc:*)", "Bash(ls:*)"]


def worker_conf():
    """Nhân viên Kiro: claude CLI chạy với backend 9router → Kiro (không tốn hạn mức tài khoản Claude)."""
    w = dict(CFG.get("worker") or {})
    w.setdefault("base_url", "http://localhost:20128")
    w.setdefault("model", "kr/claude-sonnet-5.5")
    w.setdefault("allowed_tools", WORKER_ALLOWED)
    if not w.get("api_key"):
        w["api_key"] = (CFG["providers"].get(w.get("provider") or "9router") or {}).get("api_key", "")
    return w


def worker_env():
    w = worker_conf()
    if not w["api_key"]:
        raise RuntimeError("Chưa có key 9router cho nhân viên Kiro (worker.api_key hoặc providers.9router.api_key)")
    env = claude_env()
    for k in ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY", "CLAUDE_CONFIG_DIR"):
        env.pop(k, None)
    env.update(ANTHROPIC_BASE_URL=w["base_url"].rstrip("/"), ANTHROPIC_AUTH_TOKEN=w["api_key"])
    # model kr/… là model "lạ" với Claude Code nên không tự biết cửa sổ ngữ cảnh → phiên phình mãi (Kiro không có prompt cache).
    # Đặt cửa sổ auto-compact (tối thiểu 100k) + ngưỡng % để Claude Code tự compact khi ngữ cảnh ~60k.
    cw, pct = w.get("compact_window", 100000), w.get("compact_pct", 60)
    if cw:
        env["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] = str(int(cw))  # ghi đè: env thừa hưởng từ phiên mở CC Desk không được thắng config
        if pct:
            env["CLAUDE_AUTOCOMPACT_PCT_OVERRIDE"] = str(int(pct))
    return env


WORKER_SYSTEM = """Bạn là nhân viên thực thi (chạy trên Kiro). Trưởng nhóm là một phiên Claude khác: giao việc, review và yêu cầu sửa.
- Làm đúng phạm vi được giao, không tự mở rộng. Chưa rõ yêu cầu thì dừng và hỏi lại trong câu trả lời cuối.
- Không git commit / push / tạo MR, không xoá dữ liệu, không đụng môi trường dùng chung (CI/UAT/DB) trừ khi được giao rõ.
- Viết test / chạy build, test liên quan nếu có thể.
- Tiết kiệm token: chỉ đọc file cần thiết (dùng Grep/Glob tìm trước, Read có offset/limit), không quét cả repo, không dùng subagent.
- Đọc / tìm file bằng tool Read, Grep, Glob (tự chạy, không phải chờ duyệt); KHÔNG dùng Bash cat/grep/sed/awk/head để đọc.
  Sửa file bằng Edit / Write; KHÔNG dùng heredoc, python -c, sed -i để sửa. Bash chỉ để chạy build / test / lệnh thật sự cần.
- Kết thúc bằng BÁO CÁO ngắn: ## Đã làm · ## File đã sửa · ## Lệnh đã chạy + kết quả · ## Chưa chắc / cần trưởng nhóm quyết."""

# vai của nhân viên (worker_start role=…): prompt thêm, model mặc định, tool bị cấm, chế độ quyền
WORKER_ROLES = {
    "coder": {"desc": "Viết / sửa code theo spec (mặc định)", "prompt": ""},
    "tester": {"desc": "Viết test cho code có sẵn, chạy test, báo test fail",
               "prompt": "VAI: TESTER. Chỉ thêm / sửa file test (case thường, case biên, null, lỗi). Không sửa code chính; "
                         "thấy bug trong code chính thì ghi vào mục 'Chưa chắc' kèm test chứng minh (test đỏ)."},
    "reviewer": {"desc": "Soát diff (chỉ đọc), trả kết luận PASS / CHANGES_REQUIRED", "mode": "default",
                 "disallow": ["Edit", "Write", "MultiEdit", "NotebookEdit"],
                 "prompt": "VAI: REVIEWER, CHỈ ĐỌC (không sửa file). Xem `git diff` (và file liên quan) theo yêu cầu. "
                           "Dồn 80% công sức vào phần rủi ro cao: ghi DB / migration / SQL, auth & phân quyền, tiền & làm tròn, "
                           "đồng thời / idempotency, gọi service ngoài (timeout, retry), cache (key, invalidation), null / case biên. "
                           "DTO, đặt tên, format chỉ lướt. Trả lời đúng định dạng:\n"
                           "VERDICT: PASS | CHANGES_REQUIRED\n## Findings\n1. [HIGH|MEDIUM|LOW] file:dòng — vấn đề — sửa thế nào\n"
                           "## Test nên thêm\nKhông bịa lỗi; không chắc thì ghi rõ 'cần xác minh'."},
    "scout": {"desc": "Đọc code nhiều repo, lập bản đồ hiện trạng theo AC (không sửa code, chỉ ghi file báo cáo được giao)",
              "mode": "acceptEdits",
              "prompt": "VAI: SCOUT. KHÔNG sửa code, không git commit/checkout/pull. Chỉ được ghi đúng file báo cáo được giao. "
                        "Tìm bằng Grep/Glob trước, Read có offset/limit. Mọi kết luận kèm bằng chứng `repo/đường/dẫn:dòng`; "
                        "không tìm thấy thì ghi 'KHÔNG THẤY' (đừng đoán). Phân biệt rõ: thấy trong code / suy luận."},
    "build-fixer": {"desc": "Sửa lỗi build / test đỏ theo vòng lặp có giới hạn",
                    "prompt": "VAI: BUILD-FIXER. Chạy build/test, gom lỗi theo nhóm, sửa từng nhóm, chạy lại. Tối đa 5 vòng. "
                              "Dừng sớm và báo nếu số lỗi không giảm sau 2 vòng hoặc định thử lại cách đã thử. "
                              "Không tắt test, không #pragma / skip để cho qua."},
    "cleaner": {"desc": "Dọn dẹp cơ học không đổi hành vi (format, using thừa, code chết)", "model": "kr/claude-haiku-5.5",
                "prompt": "VAI: CLEANER. Chỉ thay đổi cơ học, KHÔNG đổi hành vi: format, bỏ using/import thừa, code chết "
                          "chắc chắn không dùng, đổi tên theo chỉ dẫn. Build/test phải giữ nguyên kết quả."},
}

# ---- luật tự duyệt quyền cho nhân viên: lệnh / file nguy hiểm bị từ chối ngay, không cần trưởng nhóm trả lời
POLICY_BASH = [
    (r"\bgit\s+push\b", "git push: nhân viên không đẩy code, trưởng nhóm / anh làm"),
    (r"\bgit\s+commit\b", "git commit: nhân viên không commit, để trưởng nhóm review rồi anh quyết"),
    (r"\bgit\s+reset\s+.*--hard\b|\bgit\s+reset\s+--hard\b", "git reset --hard xoá thay đổi chưa commit"),
    (r"\bgit\s+clean\s+-\w*f", "git clean -f xoá file chưa track"),
    (r"\bgit\s+(checkout|restore)\s+(\S+\s+)*(--\s+)?\.(\s|$|;|&)", "git checkout/restore . bỏ hết thay đổi"),
    (r"\bgit\s+(branch\s+-D|stash\s+(drop|clear)|rebase|filter-branch|worktree\s+remove)\b", "lệnh git đổi lịch sử / xoá dữ liệu"),
    (r"(^|[\s;&|(])sudo\s", "sudo"),
    (r"\b(curl|wget)\b[^|;]*\|\s*(ba|z)?sh\b", "tải script rồi chạy thẳng"),
    (r"\b(npm|pnpm|yarn)\s+(i|install|add)\b[^;&|]*\s(-g|--global)\b|\bbrew\s+(install|upgrade|uninstall|reinstall)\b",
     "cài package toàn máy"),
    (r"\bdotnet\s+ef\s+database\s+(update|drop)\b", "dotnet ef database update/drop đụng DB"),
    (r"\b(kubectl|helm|terraform)\s", "lệnh hạ tầng (k8s / terraform)"),
    (r"\bchmod\s+-R\s+0?777\b|\bmkfs\b|\bdd\s+if=", "lệnh hệ thống nguy hiểm"),
    (r"\b(cat|less|more|head|tail|grep|rg|sed|awk|base64|xxd|strings)\b[^|;&]*(\.env(?![.\w-]*(example|sample|template))\b|\.pem\b|\.p12\b|\.pfx\b|id_rsa|id_ed25519|\.ssh/)",
     "đọc file secret"),
    (r"(^|[\s;&|(])(printenv|env)\s*($|[|;&>])", "in toàn bộ biến môi trường (có thể lộ token)"),
]
SAFE_RM = {"node_modules", "bin", "obj", "TestResults", "__pycache__", ".pytest_cache", ".mypy_cache", "dist", "build",
           "coverage", ".next", "out", "target", ".turbo", ".parcel-cache"}
WRITE_TOOLS = ("Edit", "Write", "MultiEdit", "NotebookEdit")


def _secret_path(p):
    name = p.name.lower()
    if re.fullmatch(r"\.env(\..+)?", name) and not re.search(r"(example|sample|template)$", name):
        return True
    return p.suffix.lower() in {".pem", ".key", ".p12", ".pfx"} or name.startswith(("id_rsa", "id_ed25519")) \
        or ".ssh" in p.parts or ".git" in p.parts


def _rm_verdict(cmd):
    """rm đệ quy chỉ được xoá thư mục build/cache (bin, obj, node_modules…) trong dự án hoặc /tmp."""
    for seg in re.split(r"&&|\|\||[;|&\n]", cmd):
        try:
            toks = shlex.split(seg)
        except ValueError:
            toks = seg.split()
        while toks and re.fullmatch(r"\w+=.*", toks[0]):
            toks = toks[1:]
        if not toks or os.path.basename(toks[0]) != "rm":
            continue
        flags = [t for t in toks[1:] if t.startswith("-")]
        if not any(t == "--recursive" or (not t.startswith("--") and re.search("[rR]", t)) for t in flags):
            continue
        for t in (t for t in toks[1:] if not t.startswith("-")):
            t = t.rstrip("/")
            if re.match(r"(/private)?/tmp/.", t):
                continue
            if t.startswith(("/", "~", "$")) or ".." in t.split("/") or "*" in t or Path(t).name not in SAFE_RM:
                return f"rm -r '{t}': chỉ được xoá thư mục build/cache ({', '.join(sorted(SAFE_RM)[:6])}…)"
    return None


def policy_applies(job):
    scope = (CFG.get("policy") or {}).get("apply_to") or "worker"
    return scope == "all" or (scope == "worker" and job.source == "worker")


def policy_check(job, req):
    """Lý do từ chối (str) hoặc None = để trưởng nhóm / anh quyết như thường."""
    if not policy_applies(job):
        return None
    tool, inp = req.get("tool_name") or "", req.get("input") or {}
    if tool == "Bash":
        cmd = str(inp.get("command") or "")
        extra = [(p, "luật riêng trong config (policy.extra_deny)") for p in (CFG.get("policy") or {}).get("extra_deny") or []]
        for pat, why in POLICY_BASH + extra:
            if re.search(pat, cmd):
                return why
        return _rm_verdict(cmd) or (sandbox.bash_verdict(cmd, job.cwd, CFG) if job.source == "worker" else None)
    if tool in ("WebFetch", "WebSearch") and job.source == "worker":
        return sandbox.tool_verdict(tool, inp, CFG)
    path = inp.get("file_path") or inp.get("notebook_path") or inp.get("path")
    if path and (tool in WRITE_TOOLS or tool in ("Read", "Grep", "Glob")):
        p = Path(str(path)).expanduser()
        p = p if p.is_absolute() else Path(job.cwd) / p
        if _secret_path(p):
            return f"{p.name}: file secret / VCS, nhân viên không được đọc / sửa"
        if tool in WRITE_TOOLS:
            try:
                p.resolve().relative_to(Path(job.cwd).resolve())
            except ValueError:
                if not re.match(r"(/private)?/tmp/", str(p.resolve())):
                    return f"Sửa file ngoài thư mục làm việc ({p})"
    return None


# ---- bài học cho nhân viên: lỗi trưởng nhóm đã bắt sửa → ghi lại theo repo, tự gắn vào system prompt lần sau
LESSONS_DIR = Path.home() / ".ccdesk" / "lessons"
WORKTREES_DIR = Path.home() / ".ccdesk" / "worktrees"
VERIFY_DIR = Path.home() / ".ccdesk" / "verify"
WORKER_STATE = Path.home() / ".ccdesk" / "worker-sessions.json"


def git_out(cwd, *args, timeout=30):
    try:
        r = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as ex:
        return 1, str(ex)
    return r.returncode, (r.stdout if r.returncode == 0 else (r.stderr or r.stdout)).strip()


def repo_root(cwd):
    """Gốc repo chính (worktree của nhân viên → repo gốc). Không phải git → chính cwd."""
    rc, common = git_out(cwd, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if rc == 0 and common:
        p = Path(common)
        return p.parent if p.name == ".git" else p
    return Path(cwd).resolve()


def lessons_path(cwd):
    root = repo_root(cwd)
    h = hashlib.sha1(str(root).encode()).hexdigest()[:6]
    return LESSONS_DIR / f"{re.sub(r'[^A-Za-z0-9_.-]', '_', root.name)}-{h}.md"


def worker_lessons(cwd, limit=4000):
    f = lessons_path(cwd)
    try:
        t = f.read_text("utf-8").strip()
    except OSError:
        return ""
    return t if len(t) <= limit else "…\n" + t[-limit:]


def add_lesson(cwd, lesson):
    if not cwd or not Path(str(cwd)).expanduser().is_dir():
        raise RuntimeError(f"Thư mục không tồn tại: {cwd}")
    cwd = Path(str(cwd)).expanduser()
    f = lessons_path(cwd)
    lesson = re.sub(r"\s+", " ", str(lesson or "")).strip()
    if lesson:
        f.parent.mkdir(parents=True, exist_ok=True)
        with open(f, "a", encoding="utf-8") as fh:
            fh.write(f"- {lesson} ({time.strftime('%d/%m')})\n")
    return {"file": str(f), "lessons": worker_lessons(cwd).splitlines()}


def worker_system(cwd, role):
    parts = [WORKER_SYSTEM]
    if WORKER_ROLES.get(role, {}).get("prompt"):
        parts.append(WORKER_ROLES[role]["prompt"])
    les = worker_lessons(cwd)
    if les:
        parts.append("BÀI HỌC TỪ CÁC LẦN TRƯỚC Ở REPO NÀY (trưởng nhóm đã phải bắt sửa, đừng lặp lại):\n" + les)
    return "\n\n".join(parts)


# ---- trạng thái phiên nhân viên (role, verify, worktree, các vòng review) — lưu file để còn sau khi khởi động lại server
WORKER_SESSIONS = {}  # session_id -> {cwd, mode, model, role, verify, worktree, branch, origin, rounds: [...]}
_ws_lock = threading.Lock()


def load_worker_state():
    try:
        WORKER_SESSIONS.update(json.loads(WORKER_STATE.read_text("utf-8")))
    except (OSError, ValueError):
        pass


def save_worker_state():
    with _ws_lock:
        try:
            WORKER_STATE.parent.mkdir(parents=True, exist_ok=True)
            rows = sorted(WORKER_SESSIONS.items(), key=lambda kv: kv[1].get("at", 0))[-200:]
            atomic_write_json(WORKER_STATE, {k: dict(v) if isinstance(v, dict) else v for k, v in rows}, ensure_ascii=False)
        except (OSError, RuntimeError, TypeError, ValueError):
            pass


def make_worktree(cwd):
    """Nhân viên làm trên git worktree riêng (nhánh ccd/<tên>) để nhiều nhân viên chạy song song không đè file nhau."""
    rc, top = git_out(cwd, "rev-parse", "--show-toplevel")
    if rc:
        raise RuntimeError(f"isolation=worktree cần git repo: {top}")
    top = Path(top)
    rel = Path(cwd).resolve().relative_to(top.resolve())
    name = time.strftime("%m%d-%H%M%S") + "-" + secrets.token_hex(2)
    wt = WORKTREES_DIR / f"{top.name}-{name}"
    wt.parent.mkdir(parents=True, exist_ok=True)
    branch = f"ccd/{name}"
    rc, out = git_out(top, "worktree", "add", "-q", "-b", branch, str(wt), "HEAD", timeout=120)
    if rc:
        raise RuntimeError(f"Không tạo được worktree: {out}")
    dirty = bool(git_changes(top))
    return {"worktree": str(wt), "branch": branch, "origin": str(top), "cwd": str(wt / rel),
            "note": "Worktree tạo từ HEAD: thay đổi CHƯA commit ở thư mục gốc không có trong worktree." if dirty else ""}


def worker_finish(sid, action):
    """Xong việc ở worktree: apply = đưa thay đổi về thư mục gốc (chưa commit, để anh review) rồi xoá worktree; discard = bỏ."""
    info = WORKER_SESSIONS.get(str(sid or "").strip())
    if not info or not info.get("worktree"):
        raise RuntimeError("Phiên này không chạy trên worktree riêng (hoặc không phải phiên nhân viên)")
    if str(sid) in ACTIVE.values():
        raise RuntimeError("Nhân viên đang chạy, đợi xong hoặc stop_task trước")
    wt, origin, branch = Path(info["worktree"]), Path(info["origin"]), info["branch"]
    out = {"action": action, "worktree": str(wt)}
    if action == "apply":
        if wt.is_dir():
            git_out(wt, "add", "-A")
            try:
                patch = subprocess.run(["git", "diff", "--cached", "--binary", "HEAD"], cwd=wt, capture_output=True, timeout=60).stdout
            except (OSError, subprocess.SubprocessError) as ex:
                raise RuntimeError(f"Không lấy được diff: {ex}")
            if patch.strip():
                r = subprocess.run(["git", "apply", "--whitespace=nowarn"], cwd=origin, input=patch, capture_output=True, timeout=60)
                if r.returncode:
                    r = subprocess.run(["git", "apply", "--3way", "--whitespace=nowarn"], cwd=origin, input=patch, capture_output=True, timeout=60)
                    if r.returncode:
                        raise RuntimeError("Không áp được thay đổi về thư mục gốc (xung đột). Worktree vẫn giữ nguyên để xử lý tay: "
                                           + r.stderr.decode("utf-8", "replace")[-800:])
                    out["note"] = "Áp bằng 3-way (đã stage, có thể có marker xung đột)."
            out["changed_files"] = git_changes(origin)
    elif action != "discard":
        raise RuntimeError("action phải là apply | discard")
    git_out(origin, "worktree", "remove", "--force", str(wt), timeout=60)
    git_out(origin, "branch", "-D", branch)
    info["worktree_closed"] = action
    info["cwd"] = str(origin)
    save_worker_state()
    return out


# ---- tự kiểm tra sau khi nhân viên xong: chạy lệnh verify, trả bản tóm tắt gọn (trưởng nhóm không phải đọc cả log)
FAIL_PATS = re.compile(
    r"error (CS|TS|MSB|NU|NETSDK)\d+|^\s*Failed\s+\S|^\s*\[FAIL\]|^FAILED\s|^ERROR\s|^E\s{2,}\S|✕|✗|●\s|"
    r"AssertionError|Assert\.\w+\(\) Failure|Exception:|Traceback \(most recent|npm ERR!|Build FAILED", re.M)
SUMMARY_PATS = re.compile(r"^\s*(Total tests|Passed!|Failed!|Tests?:|Test Suites:|Test Run (Successful|Failed))|"
                          r"=+ .*\b(passed|failed|error)s?\b.* =+|\d+ Error\(s\)|\d+ Warning\(s\)|Build succeeded", re.M | re.I)


def summarize_verify(text, code):
    lines = text.splitlines()
    fails, seen = [], set()
    for ln in lines:
        s = ANSI_RE.sub("", ln).rstrip()
        if s and FAIL_PATS.search(s) and s.strip() not in seen:
            seen.add(s.strip())
            fails.append(s.strip()[:300])
    summ = [ANSI_RE.sub("", ln).strip()[:200] for ln in lines if SUMMARY_PATS.search(ANSI_RE.sub("", ln))][-8:]
    norm = sorted({re.sub(r"\d+(\.\d+)?\s*(ms|s|sec)\b|\[[\d:.,\s]+\]|0x[0-9a-f]+", "", f) for f in fails})
    out = {"ok": code == 0, "exit_code": code, "failures": len(fails), "failure_lines": fails[:40], "summary_lines": summ,
           "signature": hashlib.sha1("\n".join(norm).encode()).hexdigest()[:12] if norm else ""}
    if code != 0:
        out["tail"] = [ANSI_RE.sub("", ln)[:300] for ln in lines[-15:]]
    return out


def verify_cmd_for(cwd, explicit=""):
    if explicit:
        return explicit
    table = (CFG.get("worker") or {}).get("verify") or {}
    if isinstance(table, str):
        return table
    cands = [str(Path(cwd).resolve()), str(repo_root(cwd))]
    best = ""
    for prefix, cmd in table.items():
        pre = str(Path(prefix).expanduser().resolve())
        if any(c == pre or c.startswith(pre.rstrip("/") + "/") for c in cands) and len(pre) > len(best):
            best, found = pre, cmd
    return found if best else ""


def run_shell(cmd, cwd, env, timeout):
    """Chạy `bash -lc cmd` trong nhóm tiến trình riêng; quá timeout thì SIGKILL cả nhóm (kể cả tiến trình con giữ pipe).
    Trả (text, returncode): quá giờ → code 124, không chạy được → 127."""
    import signal
    try:
        p = subprocess.Popen(["/bin/bash", "-lc", cmd], cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             text=True, encoding="utf-8", errors="replace", start_new_session=True)
    except OSError as ex:
        return str(ex), 127
    try:
        out, err = p.communicate(timeout=timeout)
        return (out or "") + ("\n" + err if err else ""), p.returncode
    except subprocess.TimeoutExpired:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except OSError:
            p.kill()
        try:
            out, _ = p.communicate(timeout=5)
        except Exception:  # noqa: BLE001
            out = ""
        return f"{out or ''}\n… quá {timeout}s, đã dừng", 124


def run_verify(job, cmd):
    job.verifying = True
    job.push({"type": "ccd_note", "level": "info", "text": f"🧪 Tự kiểm tra: {cmd}"})
    VERIFY_DIR.mkdir(parents=True, exist_ok=True)
    log = VERIFY_DIR / f"{time.strftime('%Y%m%d-%H%M%S')}-{job.rid}.log"
    env = claude_env()
    for k in ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL"):
        env.pop(k, None)
    t0 = time.time()
    timeout = int((CFG.get("worker") or {}).get("verify_timeout_s") or 900)
    text, code = run_shell(cmd, job.cwd, env, timeout)
    try:
        log.write_text(f"$ {cmd}\n(cwd {job.cwd})\n\n{text}", "utf-8")
    except OSError:
        pass
    v = {"command": cmd, "duration_s": round(time.time() - t0), "log": str(log), **summarize_verify(text, code)}
    job.verify = v
    job.verifying = False
    job.push({"type": "ccd_note", "level": "info" if v["ok"] else "warn",
              "text": ("✅ Kiểm tra PASS" if v["ok"] else f"❌ Kiểm tra FAIL ({v['failures']} dòng lỗi)") + f" · {v['duration_s']}s · log {log}"})
    return v


def loop_status(info, v):
    """Điều kiện dừng vòng giao-sửa: PASS, lỗi y hệt vòng trước, số lỗi không giảm, hoặc quá số vòng."""
    rounds = info.setdefault("rounds", [])
    if v is not None:
        rounds.append({"ok": v["ok"], "failures": v["failures"], "sig": v["signature"], "at": time.time()})
    else:
        rounds.append({"ok": None, "at": time.time()})
    n, mx = len(rounds), int((CFG.get("worker") or {}).get("max_rounds") or 3)
    st = {"round": n, "max_rounds": mx, "stop": False, "advice": ""}
    prev = next((r for r in reversed(rounds[:-1]) if r.get("ok") is not None), None)
    cur = rounds[-1]
    if cur.get("ok"):
        st["advice"] = "Kiểm tra tự động PASS. Vẫn review diff theo 80/20 (DB, auth, tiền, đồng thời, tích hợp, cache) trước khi báo anh."
    elif cur.get("ok") is False and prev and prev.get("ok") is False and prev.get("sig") and prev["sig"] == cur["sig"]:
        st.update(stop=True, advice="Lỗi Y HỆT vòng trước: đừng giao lại cùng cách. Trưởng nhóm tự sửa phần đó, đổi cách giao, hoặc báo anh.")
    elif cur.get("ok") is False and prev and prev.get("ok") is False and cur["failures"] >= prev["failures"]:
        st.update(stop=n >= 3, advice=f"Số dòng lỗi không giảm ({prev['failures']} → {cur['failures']}). Xem lại spec / tự sửa nếu vòng sau vẫn vậy.")
    if n >= mx and not cur.get("ok"):
        st.update(stop=True, advice=(st["advice"] + " " if st["advice"] else "") + f"Đã {n}/{mx} vòng: tự sửa phần còn lại (không nâng lên Opus) hoặc báo anh.")
    return st


# ---- nhật ký chi phí: mỗi lượt claude (cả trưởng nhóm, nhân viên, Hermes giao) + số liệu 9router (Kiro, kể cả Hermes)
USAGE_LOG = CONFIG_PATH.with_name(".usage-log.jsonl")
BUDGET_STATE = CONFIG_PATH.with_name(".budget-alert.json")


def record_usage(job, e):
    u = e.get("usage") or {}
    row = {"at": round(time.time()), "rid": job.rid, "sid": job.session_id, "source": job.source,
           "account": job.account, "role": getattr(job, "role", ""), "project": job.project(),
           "model": job.model or ",".join((e.get("modelUsage") or {}).keys()),
           "in": u.get("input_tokens") or 0, "out": u.get("output_tokens") or 0,
           "cache_read": u.get("cache_read_input_tokens") or 0, "cache_write": u.get("cache_creation_input_tokens") or 0,
           "cost_usd": e.get("total_cost_usd") or 0, "turns": e.get("num_turns") or 0,
           "duration_s": round((e.get("duration_ms") or 0) / 1000)}
    try:
        with open(USAGE_LOG, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    except OSError:
        pass


def day_start(days=1):
    t = time.localtime()
    return time.mktime((t.tm_year, t.tm_mon, t.tm_mday - (max(1, int(days)) - 1), 0, 0, 0, 0, 0, -1))


def router_db():
    return Path((CFG.get("worker") or {}).get("router_db") or Path.home() / ".9router" / "db" / "data.sqlite").expanduser()


def router_usage(since):
    """Số liệu 9router (đọc chỉ-đọc): /v1/messages = claude CLI (nhân viên CC Desk), /v1/chat/completions = Hermes / app OpenAI."""
    db = router_db()
    if not db.is_file():
        return None
    iso = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(since))
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=3)
        try:
            rows = con.execute(
                "select provider, model, endpoint, count(*), sum(promptTokens), sum(completionTokens), sum(cost), "
                "sum(coalesce(json_extract(tokens,'$.cached_tokens'),0)) from usageHistory where timestamp >= ? "
                "group by 1,2,3 order by 7 desc", (iso,)).fetchall()
        finally:
            con.close()
    except sqlite3.Error as ex:
        return {"error": str(ex)}
    by = []
    for prov, model, ep, n, pin, pout, cost, cached in rows:
        who = {"/v1/messages": "claude CLI (nhân viên CC Desk…)", "/v1/chat/completions": "Hermes / app kiểu OpenAI"}.get(ep, ep)
        by.append({"provider": prov, "model": model, "client": who, "requests": n, "prompt_tokens": pin or 0,
                   "completion_tokens": pout or 0, "cached_tokens": cached or 0, "cost": round(cost or 0, 2)})
    kiro = [r for r in by if r["provider"] == "kiro"]
    tot = sum(r["cost"] for r in kiro)
    pin = sum(r["prompt_tokens"] for r in kiro)
    return {"rows": by, "kiro_cost": round(tot, 2), "kiro_requests": sum(r["requests"] for r in kiro),
            "kiro_prompt_tokens": pin, "kiro_cache_ratio": round(sum(r["cached_tokens"] for r in kiro) / pin, 3) if pin else None}


def usage_report(days=1):
    since = day_start(days)
    agg = {}
    try:
        with open(USAGE_LOG, encoding="utf-8") as fh:
            for line in fh:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if r.get("at", 0) < since:
                    continue
                k = ("kiro" if r.get("source") == "worker" else "claude", r.get("source"), r.get("role") or "", r.get("model") or "")
                a = agg.setdefault(k, {"runs": 0, "in": 0, "out": 0, "cache_read": 0, "cache_write": 0, "cost_usd": 0.0, "turns": 0})
                a["runs"] += 1
                for f in ("in", "out", "cache_read", "cache_write", "turns"):
                    a[f] += int(r.get(f) or 0)
                a["cost_usd"] += float(r.get("cost_usd") or 0)
    except OSError:
        pass
    ccdesk = [{"backend": k[0], "source": k[1], "role": k[2], "model": k[3], **{**v, "cost_usd": round(v["cost_usd"], 2)}}
              for k, v in sorted(agg.items(), key=lambda kv: -kv[1]["in"] - kv[1]["cache_read"])]
    rep = {"since": time.strftime("%Y-%m-%d %H:%M", time.localtime(since)), "ccdesk_runs": ccdesk, "router": router_usage(since),
           "budget": CFG.get("budget") or {}}
    r = rep["router"] or {}
    if r.get("kiro_cache_ratio") == 0 and r.get("kiro_prompt_tokens", 0) > 1_000_000:
        rep["hint"] = ("Kiro qua 9router không có prompt cache: mỗi lượt gửi lại toàn bộ ngữ cảnh. Giữ phiên nhân viên ngắn, "
                       "việc mới → worker_start phiên mới, task ghi rõ file cần đọc.")
    return rep


KIRO_TODAY = {"at": 0, "v": None}


def kiro_today():
    try:
        mt = router_db().stat().st_mtime
    except OSError:
        mt = 0
    if time.time() - KIRO_TODAY["at"] > 60 or KIRO_TODAY.get("mt") != mt:
        KIRO_TODAY["mt"] = mt
        r = router_usage(day_start(1))
        KIRO_TODAY.update(at=time.time(), v=None if not r or r.get("error") else
                          {"cost": r["kiro_cost"], "requests": r["kiro_requests"], "prompt_tokens": r["kiro_prompt_tokens"],
                           "limit": (CFG.get("budget") or {}).get("kiro_usd_per_day")})
    return KIRO_TODAY["v"]


def check_budget():
    """Vượt ngân sách ngày (budget.kiro_usd_per_day / budget.claude_usd_per_day) → báo Telegram, mỗi loại một lần / ngày."""
    b = CFG.get("budget") or {}
    if not b:
        return []
    today = time.strftime("%Y-%m-%d")
    try:
        st = json.loads(BUDGET_STATE.read_text("utf-8"))
    except (OSError, ValueError):
        st = {}
    rep = usage_report(1)
    used = {"kiro_usd_per_day": (rep["router"] or {}).get("kiro_cost") or 0,
            "claude_usd_per_day": round(sum(r["cost_usd"] for r in rep["ccdesk_runs"] if r["backend"] == "claude"), 2)}
    sent = []
    for k, lim in b.items():
        if k in used and lim and used[k] >= float(lim) and st.get(k) != today:
            st[k] = today
            name = "Kiro (9router)" if k.startswith("kiro") else "Claude (lượt chạy qua CC Desk)"
            msg = f"💸 Chi phí {name} hôm nay ≈ ${used[k]:.2f}, vượt ngưỡng ${float(lim):.2f}."
            if k.startswith("kiro"):
                top = sorted((rep["router"] or {}).get("rows") or [], key=lambda r: -r["cost"])[:3]
                msg += "\n" + "\n".join(f"• {r['model']} · {r['client']}: ${r['cost']:.2f} ({r['requests']} req)" for r in top)
            notify(msg)
            sent.append(k)
    if sent:
        try:
            atomic_write_json(BUDGET_STATE, dict(st))
        except (OSError, TypeError, ValueError):
            pass
    return sent


def budget_watch():
    while True:
        time.sleep(int((CFG.get("budget") or {}).get("check_every_s") or 600))
        try:
            reload_cfg_if_changed()
            check_budget()
        except Exception:  # noqa: BLE001
            pass


def start_run(b, source="web"):
    """Bắt đầu một lượt claude, trả Job. source: web | mcp (Hermes / Telegram) | worker (nhân viên Kiro do trưởng nhóm giao)."""
    exe = claude_bin()
    if not exe:
        raise RuntimeError("Không tìm thấy lệnh 'claude'. Hãy chạy app từ terminal có claude trong PATH.")
    cwd = Path(b.get("cwd") or Path.home()).expanduser()
    if not cwd.is_dir():
        raise RuntimeError(f"Thư mục không tồn tại: {cwd}")
    sid = b.get("session_id") or ""
    if sid and sid in ACTIVE.values():
        raise RuntimeError(f"Phiên {sid[:8]} đang chạy, đợi xong hoặc dừng trước")
    reload_cfg_if_changed()
    prune_jobs()
    wi = WORKER_SESSIONS.get(sid) if sid and source != "worker" else None
    if wi and (not b.get("model") or str(b["model"]).startswith("kr/")):
        # anh gõ thẳng vào phiên nhân viên Kiro (web / Telegram): chạy tiếp bằng 9router → Kiro. Nếu chạy bằng tài khoản Claude,
        # Claude Code lấy lại model kr/claude-sonnet-5.5 của phiên → "There's an issue with the selected model" (29/11).
        # Chọn hẳn sonnet / opus ở ô model thì vẫn chạy bằng tài khoản Claude như cũ.
        source = "worker"
        b = {**b, "role": b.get("role") or wi.get("role") or "coder", "model": b.get("model") or wi.get("model") or "",
             "mode": b.get("mode") or wi.get("mode") or ""}
    # --include-partial-messages: stream từng token (text, thinking, tool) để UI hiện tiến trình như terminal
    # --input-format stream-json + --permission-prompt-tool stdio: claude hỏi quyền CC Desk thay vì tự từ chối
    # --chrome: -p mặc định tắt Claude in Chrome
    # --replay-user-messages: claude echo lại tin người dùng đúng lúc nhận → biết tin chen (/api/inject) đã được xử lý chưa
    cmd = [exe, "-p", "--output-format", "stream-json", "--input-format", "stream-json", "--verbose",
           "--include-partial-messages", "--permission-prompt-tool", "stdio", "--replay-user-messages"]
    worker = source == "worker"
    if CFG.get("chrome", True) and not worker:
        cmd.append("--chrome")
    if worker:  # nhân viên không được tự giao việc tiếp cho nhân viên khác
        w, role = worker_conf(), b.get("role") or "coder"
        disallow = ["mcp__ccdesk", *WORKER_ROLES.get(role, {}).get("disallow", [])]
        if w.get("lean", True):
            # không MCP server của anh (vài MCP trả output rất dài, cả trăm tool) và không subagent (nhân token lên nhiều lần).
            # Đo 20/11: system prompt nền ~17,5k token có hay không có MCP như nhau (tool nạp lười) — cái đắt là lịch sử phiên.
            cmd += ["--strict-mcp-config"]
            disallow += ["Task", "Agent"]
        cmd += ["--append-system-prompt", worker_system(cwd, role), "--disallowedTools", *disallow]
        b = {**b, "model": b.get("model") or WORKER_ROLES.get(role, {}).get("model") or w["model"]}
    if sid:
        cmd += ["--resume", sid]
    if b.get("mode") and b["mode"] != "default":
        cmd += ["--permission-mode", b["mode"]]
    if b.get("model"):
        cmd += ["--model", b["model"]]
    allowed = list(CFG.get("allowed_tools") or []) + (list(worker_conf()["allowed_tools"]) if worker else [])
    if allowed:
        cmd += ["--allowedTools", *allowed]
    if worker:
        env = worker_env()
    else:
        env = account_env()
        lw = (CFG.get("compact") or {}).get("lead_window", 200000)  # model 1M token: compact sớm ở ~200k thay vì để phiên đốt hạn mức
        if lw:
            env["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] = str(int(lw))
    rid = secrets.token_hex(6)
    env["CCDESK_RUN_ID"] = rid  # watch_start(wake_run=$CCDESK_RUN_ID) → biết đánh thức phiên nào
    hint = ""
    if sid and not worker:
        try:
            hint = extras.ticket_hint(sid, b.get("prompt", ""))
        except Exception:  # noqa: BLE001
            hint = ""
    with START_LOCK:  # kiểm + đặt chỗ sid trong cùng 1 khoá, rồi mới Popen: 2 request song song không cùng chạy 1 phiên
        if sid and sid in ACTIVE.values():
            raise RuntimeError(f"Phiên {sid[:8]} đang chạy, đợi xong hoặc dừng trước")
        if sid:
            ACTIVE[rid] = sid
        try:
            proc = subprocess.Popen(cmd, cwd=str(cwd), env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace", bufsize=1)
        except BaseException:
            ACTIVE.pop(rid, None)
            raise
    job = Job(rid, proc, {**b, "cwd": str(cwd)}, source, "kiro" if worker else CFG.get("account") or "")
    job.role, job.verify_cmd = (b.get("role") or "coder") if worker else "", b.get("verify") or ""
    JOBS[rid] = job
    RUNS[rid] = proc
    if hint:
        job.push({"type": "ccd_note", "level": "warn", "text": hint})
    io = PENDING[rid] = {"lock": threading.Lock(), "stdin": proc.stdin, "asks": {}, "prompt": b.get("prompt", ""), "injects": []}
    keep_awake(proc.pid)
    # stdin giữ mở suốt lượt chạy để gửi câu trả lời xin quyền; đóng khi có "result"
    send_control(io, {"type": "user", "message": {"role": "user", "content": b.get("prompt", "")}})
    threading.Thread(target=pump_job, args=(job, io), daemon=True).start()
    return job


def keep_awake(pid):
    """Giữ máy không ngủ khi rảnh trong lúc claude chạy (không cần sudo; gập máy không có màn hình ngoài thì vẫn ngủ)."""
    exe = shutil.which("caffeinate")
    if exe and not os.environ.get("CCDESK_NO_CAFFEINATE"):
        try:
            subprocess.Popen([exe, "-i", "-w", str(pid)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            pass


def pump_job(job, io):
    proc, rid = job.proc, job.rid
    err = []
    t = threading.Thread(target=lambda: err.extend(proc.stderr.readlines()), daemon=True)
    t.start()
    try:
        for line in proc.stdout:
            if not line.strip():
                continue
            try:  # thứ tự key không cố định (vd "result" bắt đầu bằng "is_error"): luôn parse rồi đọc "type"
                e = json.loads(line)
            except ValueError:
                e = {}
            kind = e.get("type") if isinstance(e, dict) else None
            sub = isinstance(e, dict) and bool(e.get("parent_tool_use_id"))
            if kind == "control_request":
                req = e.get("request") or {}
                if req.get("subtype") == "can_use_tool":
                    why = policy_check(job, req)
                    if why:  # luật tự từ chối: không cần ai trả lời, nhân viên nhận lý do và làm cách khác
                        name, summ = ask_summary(req)
                        job.auto_denied.append({"tool": name, "summary": summ, "reason": why})
                        send_control(io, {"type": "control_response", "response": {"subtype": "success", "request_id": e.get("request_id"),
                                          "response": {"behavior": "deny", "message": f"CC Desk tự từ chối theo luật: {why}. Làm cách khác "
                                                       "hoặc ghi vào mục 'Chưa chắc' để trưởng nhóm quyết."}}})
                        job.push({"type": "ccd_note", "level": "warn", "text": f"🛡 Tự từ chối {name}: {summ[:120]} ({why})"})
                        continue
                    io["asks"][e.get("request_id")] = req
                    on_ask(job, e.get("request_id"), req)
                else:  # CC Desk không đăng ký hook / MCP SDK nào: báo lỗi để claude không chờ mãi
                    send_control(io, {"type": "control_response", "response": {
                        "subtype": "error", "request_id": e.get("request_id"), "error": "CC Desk không hỗ trợ"}})
                    continue
            elif kind == "control_cancel_request":
                io["asks"].pop(e.get("request_id"), None)
                CODES.pop(job.ask_codes.pop(e.get("request_id"), ""), None)
            elif kind == "assistant":
                for blk in (e.get("message") or {}).get("content") or []:
                    if blk.get("type") == "tool_use":
                        job.tools_open.add(blk.get("id"))
                    elif blk.get("type") == "text" and blk.get("text", "").strip() and not sub:
                        job.last_text = blk["text"]
            elif kind == "user":
                got = echo_of(io, e)
                if got:  # echo tin người dùng: không phát lại nguyên văn (UI đã hiện), chỉ báo tin chen đã được nhận
                    if got != "prompt":
                        job.push({"type": "ccd_inject_ack", "id": got})
                    continue
                content = (e.get("message") or {}).get("content")
                for blk in content if isinstance(content, list) else []:
                    if isinstance(blk, dict) and blk.get("type") == "tool_result":
                        job.tools_open.discard(blk.get("tool_use_id"))
            elif kind == "result":
                job.result = e
                if not sub:
                    record_usage(job, e)
                job.last_text = e.get("result") or job.last_text
                if not sub:
                    end_turn(job, io)  # hết lượt: đóng stdin để claude thoát (trừ khi còn tin chen chờ xử lý)
            elif kind == "rate_limit_event":
                info = e.get("rate_limit_info") or {}
                if job.source != "worker":  # hạn mức Kiro không phải hạn mức gói Claude
                    usage_from_event(info, job.account)
                    if not job.quota_low and quota_is_low(info):
                        job.quota_low = True
            elif kind == "system" and e.get("subtype") == "compact_boundary" and not sub:
                job.compacted = e.get("compact_metadata") or {}
                job.push({"type": "ccd_note", "level": "info", "text": "🗜 Đã compact ngữ cảnh ({}): {}k → {}k token".format(
                    job.compacted.get("trigger", "?"), round((job.compacted.get("pre_tokens") or 0) / 1000),
                    round((job.compacted.get("post_tokens") or 0) / 1000))})
            elif kind == "system" and e.get("subtype") == "init":
                if e.get("session_id") and not sub:
                    job.session_id = ACTIVE[rid] = e["session_id"]
                LAST_INIT.update({k: e.get(k) for k in ("slash_commands", "terminal_slash_commands", "skills", "agents")})
                try:
                    atomic_write_json(INIT_CACHE, dict(LAST_INIT), ensure_ascii=False)
                except Exception as ex:  # noqa: BLE001  — lỗi lưu cache không được giết lượt claude
                    print("⚠ không lưu được init-cache:", ex)
            job.push(line.strip())
            if job.quota_low and not job.interrupted and not job.result:
                maybe_interrupt(job, io)
        job.code = proc.wait()
        t.join(timeout=2)
        job.push({"type": "exit", "code": job.code, "stderr": "".join(err)[-3000:]})
    except Exception as ex:  # noqa: BLE001
        job.push({"type": "exit", "code": -1, "stderr": f"CC Desk: {ex}"})
        proc.kill()
    finally:
        close_stdin(io)
        RUNS.pop(rid, None)
        ACTIVE.pop(rid, None)
        PENDING.pop(rid, None)
        for code in job.ask_codes.values():
            CODES.pop(code, None)
    try:
        after_run(job)
    finally:
        job.finish()


def quota_is_low(info):
    if info.get("status") == "rejected":
        return True
    return any(isinstance(v, dict) and float(v.get("utilization") or 0) * 100 >= QUOTA_LOW
               for v in (info.get("unifiedWindows") or {}).values())


def maybe_interrupt(job, io):
    """Điểm an toàn = không còn tool nào đang chạy và không có câu hỏi quyền đang chờ."""
    if credit_on(job.account):
        # đăng nhập chính có bật usage credits: chạy tiếp bằng credit, không cắt lượt để đổi tài khoản
        if not getattr(job, "warned", False):
            job.warned = True
            job.push({"type": "ccd_note", "level": "warn",
                      "text": f"💳 Hạn mức gói còn dưới {100 - QUOTA_LOW}%: chạy tiếp bằng usage credits ({account_label(job.account)})."})
        return
    if job.tools_open or io["asks"]:
        return
    if not (next_account(job) is not None or should_notify(job)):
        if not getattr(job, "warned", False):
            job.warned = True
            job.push({"type": "ccd_note", "level": "warn",
                      "text": f"⚠ Hạn mức còn dưới {100 - QUOTA_LOW}% và không còn tài khoản nào khác. Nên tóm tắt rồi dừng sớm."})
        return
    job.interrupted = True
    job.push({"type": "ccd_note", "level": "warn", "text": f"⏸ Hạn mức còn dưới {100 - QUOTA_LOW}%: dừng ở điểm an toàn…"})
    send_control(io, {"type": "control_request", "request_id": "ccd-int-" + secrets.token_hex(3), "request": {"subtype": "interrupt"}})
    threading.Timer(20, lambda: job.proc.poll() is None and job.proc.terminate()).start()  # claude không dừng thì buộc dừng


def account_until_ok(a):
    until = (a or {}).get("until")  # vd "2026-11-22": hết gói từ ngày này
    return not until or time.strftime("%Y-%m-%d") < str(until)


def account_low(aid):
    u = ACCOUNT_USAGE.get(aid or "") or {}
    now = time.time()
    return any(w.get("used", 0) >= QUOTA_LOW and (w.get("resetsAt") or now + 1) > now
               for k, w in (u.get("windows") or {}).items() if k in ("five_hour", "seven_day"))


def next_account(job):
    """Tài khoản khác còn hạn mức (theo rate_limit_event gần nhất của tài khoản đó). None = không có."""
    if job.chain >= 3 or CFG.get("quota_auto_switch") is False:
        return None
    cands = [""] + [a["id"] for a in accounts() if account_until_ok(a)]
    for aid in cands:
        if aid != job.account and not account_low(aid):
            return aid
    return None


def account_label(aid):
    return next((a.get("label") for a in accounts() if a["id"] == aid), None) or "đăng nhập chính"


def after_run(job):
    """Lượt bị dừng vì sắp hết hạn mức: đổi tài khoản rồi --resume; hết cả thì Gemini viết bản bàn giao + báo Telegram.
    Lượt xong bình thường: báo Telegram (nếu đang bật / anh vắng mặt). Nhân viên Kiro: trưởng nhóm tự theo dõi, không báo."""
    if job.result and CFG.get("budget"):
        try:
            check_budget()
        except Exception:  # noqa: BLE001
            pass
    if job.source == "worker":
        info = WORKER_SESSIONS.get(job.session_id)
        u = (job.result or {}).get("usage") or {}
        if info is not None and u and not job.compacted:
            tin = sum(int(u.get(k) or 0) for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
            info["ctx"] = tin // max(1, int(job.result.get("num_turns") or 1))
        if job.result and not job.result.get("is_error") and job.verify_cmd:
            run_verify(job, job.verify_cmd)
        return
    if job.quota_low and job.interrupted and job.session_id:
        aid = next_account(job)
        if aid is not None:
            save_accounts(accounts(), active=aid)
            USAGE.update(windows={}, at=0)
            try:
                nj = start_run({"prompt": CONTINUE_PROMPT, "session_id": job.session_id, "cwd": job.cwd, "mode": job.mode,
                                "model": job.model, "_chain": job.chain + 1}, job.source)
            except RuntimeError as ex:
                job.push({"type": "ccd_note", "level": "err", "text": f"Không chạy tiếp được: {ex}"})
                return
            job.next_rid = nj.rid
            job.push({"type": "ccd_continue", "run_id": nj.rid, "account": account_label(aid)})
            if should_notify(job):
                notify(f"🔁 [{job.project()}] sắp hết hạn mức, đã chuyển sang {account_label(aid)} và chạy tiếp phiên {job.session_id[:8]}")
            return
        job.push({"type": "ccd_note", "level": "warn", "text": "⛔ Mọi tài khoản đều sắp hết hạn mức. Đang viết bản bàn giao…"})
        try:
            path = handoff(job)
        except Exception as ex:  # noqa: BLE001
            path = ""
            job.push({"type": "ccd_note", "level": "err", "text": f"Không viết được bản bàn giao: {ex}"})
        if path:
            job.push({"type": "ccd_handoff", "path": path})
        resets = [w.get("resetsAt") for w in USAGE["windows"].values() if w.get("used", 0) >= QUOTA_LOW and w.get("resetsAt")]
        when = time.strftime(" · làm mới lúc %H:%M %d/%m", time.localtime(min(resets))) if resets else ""
        code = new_code("reply", session_id=job.session_id, cwd=job.cwd, mode=job.mode, model=job.model)
        notify(f"⛔ [ccd:{code}] {job.project()}: mọi tài khoản Claude đều sắp hết hạn mức, đã dừng ở điểm an toàn{when}.\n"
               + (f"Bản bàn giao: {path}\n" if path else "") + f"Làm tiếp khi có hạn mức: reply {code} <nội dung>")
        if path and CFG.get("quota_fallback") == "hermes":
            hermes_continue(job, path)
        return
    if job.result and should_notify(job) and not job.pipe:  # dây chuyền tự báo ở cổng duyệt
        tail = re.sub(r"\n{3,}", "\n\n", (job.last_text or "").strip())
        tail = ("…" + tail[-900:]) if len(tail) > 900 else tail
        code = new_code("reply", session_id=job.session_id, cwd=job.cwd, mode=job.mode, model=job.model)
        asks_back = bool(re.search(r"\?\s*$|CONFIRM|xác nhận|đồng ý không", tail[-400:], flags=re.I))
        icon = "❓" if asks_back else ("⚠" if job.result.get("is_error") else "✅")
        dur = round((job.result.get("duration_ms") or 0) / 1000)
        notify(f"{icon} [ccd:{code}] {job.project()} xong ({dur}s):\n{tail or '(không có nội dung)'}\n\n" + ("↩ Nhắn tiếp ở đây là làm tiếp phiên này." if tg_bot_ready() else f"Trả lời / làm tiếp: reply {code} <nội dung>"))


def handoff(job):
    """Bản bàn giao (đã làm, còn lại, prompt làm tiếp) do provider text (Gemini) viết, dùng lại merge_sessions."""
    r = merge_sessions([job.session_id])
    extra = (f"\n## Prompt làm tiếp\n\nTiếp tục phiên `{job.session_id}` ở `{job.cwd}`. Đọc bản bàn giao này, "
             f"làm tiếp phần trong mục \"Vấn đề còn mở / bước tiếp theo\".\n")
    with open(r["path"], "a", encoding="utf-8") as fh:
        fh.write(extra)
    return r["path"]


def hermes_continue(job, path):
    """quota_fallback: "hermes" → giao bản bàn giao cho Hermes agent làm tiếp (mặc định tắt)."""
    exe = hermes_bin()
    if not exe:
        return
    log = Path.home() / ".ccdesk" / f"hermes-{time.strftime('%Y%m%d-%H%M%S')}.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    prompt = f"Claude Code đã hết hạn mức giữa chừng. Đọc bản bàn giao {path} rồi làm tiếp công việc trong thư mục {job.cwd}."
    with open(log, "w") as fh:
        subprocess.Popen([exe, "-z", prompt], cwd=job.cwd, stdout=fh, stderr=subprocess.STDOUT, start_new_session=True)


# ---------------------------------------------------------------- Telegram: báo + nhận trả lời
# Có bot riêng (telegram_bot.chat_id + token ở ~/.ccdesk/telegram-bot.token): CC Desk tự gửi sendMessage và tự đọc getUpdates
# (bot riêng nên không giành update với Hermes gateway), lệnh ok/always/no/reply xử lý thẳng, không qua model nào (29/11).
# Chưa có bot riêng: gửi bằng `hermes send` (bot của Hermes); nhận = anh nhắn Hermes, Hermes gọi MCP tool của CC Desk (/mcp).

CODES = {}  # mã ngắn 4 ký tự -> {"kind": "ask"|"reply", "rid", "request_id", "session_id", "cwd", "at"}
NOTIFY_LOG = []  # 20 tin gần nhất (để xem / test)
TG_MODES = ("off", "auto", "on")


CODES_FILE = Path.home() / ".ccdesk" / "reply-codes.json"


def save_codes():
    """Mã 'reply' (→ phiên) + mã báo gần nhất ghi ra đĩa: CC Desk khởi động lại vẫn nhận 'reply xxxx' / tin tự do.
    Mã 'ask' (câu hỏi quyền) gắn với lượt đang chạy nên không lưu."""
    try:
        keep = {c: dict(v) for c, v in list(CODES.items()) if v.get("kind") == "reply"}  # bản sao: thread khác sửa CODES cũng không sao
        CODES_FILE.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_json(CODES_FILE, {"codes": keep, "last_code": TG_BOT.get("last_code") or ""}, ensure_ascii=False)
    except NameError:
        pass
    except Exception as e:  # noqa: BLE001
        print("⚠ không lưu được reply-codes:", e)


def load_codes():
    try:
        d = json.loads(CODES_FILE.read_text())
    except (OSError, ValueError):
        return
    for c, v in (d.get("codes") or {}).items():
        if v.get("kind") == "reply" and time.time() - v.get("at", 0) <= 2 * 86400:
            CODES.setdefault(c, v)
    if d.get("last_code") in CODES:
        TG_BOT["last_code"] = d["last_code"]


def new_code(kind, preferred="", **data):
    prune_jobs()
    if preferred and preferred not in CODES:
        CODES[preferred] = {"kind": kind, "at": time.time(), **data}
        if kind == "reply":
            save_codes()
        return preferred
    while True:
        c = secrets.token_hex(2)
        if c not in CODES:
            CODES[c] = {"kind": kind, "at": time.time(), **data}
            if kind == "reply":
                save_codes()
            return c


def hermes_bin():
    return CFG.get("hermes_bin") or shutil.which("hermes")


def tg_mode():
    m = CFG.get("telegram_mode") or "off"
    return m if m in TG_MODES else "off"


def should_notify(job=None):
    """Lượt do Hermes/Telegram giao thì luôn báo; còn lại theo công tắc: on = luôn, auto = khi anh vắng mặt."""
    if job is not None and getattr(job, "pipe", ""):  # dây chuyền: anh duyệt qua điện thoại
        return True
    if job is not None and job.source in ("worker", "maint"):  # nhân viên: trưởng nhóm duyệt; maint: compact ban đêm, không báo
        return False
    if job is not None and job.source == "mcp":
        return True
    m = tg_mode()
    return m == "on" or (m == "auto" and presence()["away"])


TG_MSGS = {}  # mã ccd -> (message_id, text) của tin bot đã gửi, để sửa tại chỗ


def tg_edit_or_notify(code, suffix, fallback=""):
    """Bot: sửa tin cũ của mã (thêm dòng trạng thái) thay vì nhắn thêm; không có thì nhắn mới."""
    m = TG_MSGS.pop(code, None)
    if m and tg_bot_ready():
        def run():
            try:
                tg_api("editMessageText", {"chat_id": tg_bot_conf()["chat_id"], "message_id": m[0],
                                           "text": (m[1] + "\n" + suffix)[:4000], "disable_web_page_preview": True})
            except (OSError, RuntimeError, ValueError):
                pass
        threading.Thread(target=run, daemon=True).start()
        return
    notify(fallback or f"{suffix} [ccd:{code}]")


def push_payload(text):
    """Tin báo kiểu Telegram → thông báo đẩy: tiêu đề = dòng đầu (bỏ mã), bấm vào mở đúng phiên."""
    lines = (text or "").strip().splitlines() or [""]
    code = (re.search(r"\[ccd:([0-9a-f]{4})\]", lines[0]) or [None, ""])[1]
    title = re.sub(r"\s*\[ccd:[0-9a-f]{4}\]\s*", " ", lines[0]).strip() or "CC Desk"
    body = "\n".join(l for l in lines[1:] if not l.startswith(("↩ Nhắn tiếp", "Trả lời / làm tiếp"))).strip()
    if not body and len(title) > 60:
        title, body = title[:60].rsplit(" ", 1)[0] + "…", title
    c = CODES.get(code) or {}
    sid = c.get("session_id") or getattr(JOBS.get(c.get("rid") or ""), "session_id", "") or ""
    pending = sum(len((p or {}).get("asks") or {}) for p in list(PENDING.values()))
    return {"title": title[:120], "body": body[:600], "tag": f"ccd-{sid or code or 'x'}",
            "url": "/?today=1" if c.get("kind") == "ask" else "/" + (f"?s={sid}" if sid else ""), "badge": pending, "kind": c.get("kind", "")}


def telegram_enabled():
    return webpush.prefs().get("telegram", True) is not False


def notify(text):
    """Gửi tin Telegram trong luồng riêng (không chặn lượt chạy): bot riêng của CC Desk nếu đã cấu hình,
    không thì `hermes send --to <telegram_target>`."""
    exe = hermes_bin()
    entry = {"at": time.time(), "text": text, "ok": None}
    NOTIFY_LOG.append(entry)
    del NOTIFY_LOG[:-20]
    try:
        entry["push"] = webpush.push_all(push_payload(text))
    except Exception as ex:  # noqa: BLE001 - đẩy hỏng không được chặn tin Telegram
        entry["push_error"] = str(ex)[-200:]
    if not telegram_enabled():
        entry.update(via="push", ok=bool(entry.get("push")))
        return entry
    if tg_bot_ready():
        entry["via"] = "bot"
        lc = re.search(r"\[ccd:([0-9a-f]{4})\]", text or "")
        if lc and (CODES.get(lc.group(1)) or {}).get("kind") == "reply":  # tin tự do → phiên của tin báo xong gần nhất
            TG_BOT["last_code"] = lc.group(1)
            save_codes()

        def send():
            try:
                r = tg_send(text) or {}
                entry.update(ok=True)
                if lc and r.get("message_id"):
                    TG_MSGS[lc.group(1)] = (r["message_id"], text)
                    while len(TG_MSGS) > 200:
                        TG_MSGS.pop(next(iter(TG_MSGS)))
            except (OSError, RuntimeError, ValueError) as ex:
                entry.update(ok=False, error=str(ex)[-300:])

        threading.Thread(target=send, daemon=True).start()
        return entry
    entry["via"] = "hermes"
    if not exe:
        entry.update(ok=False, error="không tìm thấy lệnh hermes")
        return entry

    def go():
        try:
            r = subprocess.run([exe, "send", "--to", CFG.get("telegram_target") or "telegram", "-q", text[:3800]],
                               capture_output=True, text=True, timeout=60)
            entry.update(ok=r.returncode == 0, error=(r.stderr or r.stdout).strip()[-300:] if r.returncode else "")
        except (OSError, subprocess.SubprocessError) as ex:
            entry.update(ok=False, error=str(ex))

    threading.Thread(target=go, daemon=True).start()
    return entry


TG_BOT = {"offset": None, "me": None, "error": "", "polled_at": 0, "handled": 0, "last_code": ""}
TG_OFFSET_FILE = Path.home() / ".ccdesk" / "telegram-bot.offset"
TG_VERBS = {"ok": "allow", "allow": "allow", "yes": "allow", "always": "always", "no": "deny", "deny": "deny",
            "reply": "reply", "r": "reply"}
TG_HELP = ("CC Desk bot. Lệnh:\n"
           "ok xxxx · always xxxx · no xxxx <chỉ dẫn> — trả lời câu hỏi quyền / cổng duyệt\n"
           "reply xxxx <nội dung> — gửi tiếp vào phiên\n"
           "Hoặc bấm Trả lời (reply) vào tin [ccd:xxxx] rồi gõ ok / no … / nội dung, khỏi gõ mã.\n"
           "Nhắn tự do (không mã) → đi vào phiên của tin báo gần nhất.\n"
           "/status — lượt đang chạy")


def tg_bot_conf():
    """telegram_bot: {chat_id, allowed_users?, token_file?, poll?}. Token: env CCDESK_TG_TOKEN > telegram_bot.token >
    file (mặc định ~/.ccdesk/telegram-bot.token, chmod 600) — để ngoài config.json cho khỏi lộ khi xem / gửi config."""
    c = dict(CFG.get("telegram_bot") or {})
    tok = os.environ.get("CCDESK_TG_TOKEN") or c.get("token") or ""
    if not tok:
        try:
            tok = Path(c.get("token_file") or Path.home() / ".ccdesk" / "telegram-bot.token").expanduser().read_text("utf-8").strip()
        except OSError:
            tok = ""
    c["token"], c["chat_id"] = tok, str(c.get("chat_id") or "").strip()
    return c


def tg_bot_ready():
    c = tg_bot_conf()
    return bool(c["token"] and c["chat_id"])


_TG_SSL = None


def tg_ssl_ctx():
    """Python bản python.org không dùng Keychain macOS và chưa chạy 'Install Certificates' → không có CA.
    Thứ tự: telegram_bot.ca_file → certifi → /etc/ssl/cert.pem → mặc định. Không bao giờ tắt verify."""
    global _TG_SSL
    if _TG_SSL is None:
        import ssl
        cands = [os.path.expanduser(str((CFG.get("telegram_bot") or {}).get("ca_file") or ""))]
        try:
            import certifi
            cands.append(certifi.where())
        except ImportError:
            pass
        cands.append("/etc/ssl/cert.pem")
        ca = next((c for c in cands if c and os.path.isfile(c)), None)
        _TG_SSL = ssl.create_default_context(cafile=ca) if ca else ssl.create_default_context()
    return _TG_SSL


def tg_api(method, params=None, timeout=20):
    import urllib.error
    import urllib.request
    tok = tg_bot_conf()["token"]
    req = urllib.request.Request(f"https://api.telegram.org/bot{tok}/{method}", data=json.dumps(params or {}).encode(),
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=tg_ssl_ctx()) as r:
            d = json.loads(r.read())
    except urllib.error.HTTPError as ex:  # 4xx của Telegram vẫn có JSON {ok:false, description}
        try:
            d = json.loads(ex.read())
        except ValueError:
            raise RuntimeError(f"Telegram HTTP {ex.code}") from None
    if not d.get("ok"):
        raise RuntimeError(f"Telegram: {d.get('description') or 'lỗi'}")
    return d["result"]


def tg_send(text, reply_to=None):
    p = {"chat_id": tg_bot_conf()["chat_id"], "text": str(text)[:4000], "disable_web_page_preview": True}
    if reply_to:
        p.update(reply_parameters={"message_id": reply_to, "allow_sending_without_reply": True})
    return tg_api("sendMessage", p)


def tg_running():
    rows = [j for j in JOBS.values() if j.proc.poll() is None]
    if not rows:
        return "Không có lượt nào đang chạy."
    return "Đang chạy:\n" + "\n".join(f"• {j.project()} · {j.source}" + (f" · {j.session_id[:8]}" if j.session_id else "")
                                      for j in rows[:15])


def tg_command(text, quoted=""):
    """Một tin của anh → chuỗi trả lời (None = bỏ qua, không trả lời để khỏi ồn nhóm)."""
    text = text.strip()
    first = text.split(None, 1)[0] if text else ""
    slash = first.startswith("/")
    word = first.lstrip("/").split("@", 1)[0].lower()
    rest = text.split(None, 1)[1].strip() if len(text.split(None, 1)) > 1 else ""
    if word in ("start", "help"):
        return TG_HELP
    if word == "status":
        return tg_running()
    code, verb, msg = "", "", ""
    m = re.match(r"([0-9a-f]{4})\b\s*(.*)", rest, flags=re.S | re.I) if word in TG_VERBS else None
    if m:
        code, verb, msg = m.group(1).lower(), TG_VERBS[word], m.group(2).strip()
    else:
        q = re.search(r"\[ccd:([0-9a-f]{4})\]", quoted or "")
        if not q and not slash and text and TG_BOT.get("last_code"):
            q = re.search(r"\[ccd:([0-9a-f]{4})\]", f"[ccd:{TG_BOT['last_code']}]")  # tin tự do → phiên gần nhất
        if not q:
            if slash:
                return TG_HELP
            return "Chưa có phiên nào để gửi vào. Dùng reply xxxx <nội dung> hoặc bấm Trả lời vào tin [ccd:xxxx]." if text else None
        code = q.group(1)
        if word in TG_VERBS and TG_VERBS[word] != "reply":
            verb, msg = TG_VERBS[word], rest
        else:
            verb, msg = "reply", (rest if word in TG_VERBS else text)
    info = CODES.get(code) or {}
    try:
        if info.get("kind") == "ask" and verb == "reply":
            return f"Mã {code} là câu hỏi quyền: trả lời ok {code} · always {code} · no {code} <chỉ dẫn>"
        if info.get("kind") == "reply" or (verb == "reply" and info.get("kind") != "gate"):
            r = mcp_reply(code, msg or (word if verb != "reply" else text))
            return f"▶ đã gửi vào phiên {r['session_id'][:8]}, chạy xong em báo."
        if verb == "reply":  # cổng duyệt: nội dung = góp ý làm lại
            verb = "deny"
        mcp_call("answer", {"code": code, "decision": verb, "message": msg})
        return {"allow": f"✓ {code}: cho phép", "always": f"✓ {code}: luôn cho phép",
                "deny": f"✗ {code}: từ chối" + (f" · {msg}" if msg else "")}[verb]
    except (RuntimeError, KeyError, ValueError) as ex:
        return f"⚠ {ex}"


def tg_handle(msg):
    c = tg_bot_conf()
    if str((msg.get("chat") or {}).get("id")) != c["chat_id"]:  # chỉ nhận lệnh từ nhóm / chat đã cấu hình
        return None
    who = msg.get("from") or {}
    allowed = {str(x) for x in (c.get("allowed_users") or [])}
    if who.get("is_bot") or (allowed and str(who.get("id")) not in allowed and (who.get("username") or "") not in allowed):
        return None
    if time.time() - float(msg.get("date") or 0) > 1800:  # tin tồn từ lúc CC Desk tắt: mã đã hết hạn, bỏ
        return None
    out = tg_command(msg.get("text") or msg.get("caption") or "", (msg.get("reply_to_message") or {}).get("text") or "")
    if out:
        tg_send(out, reply_to=msg.get("message_id"))
    TG_BOT["handled"] += 1
    return out


def tg_poll_loop():
    """Long-poll getUpdates của bot riêng. Không cấu hình / telegram_bot.poll=false thì ngủ, cấu hình lúc nào chạy lúc đó."""
    wait = 5
    while True:
        try:
            reload_cfg_if_changed()
            c = tg_bot_conf()
            if not (c["token"] and c["chat_id"]) or c.get("poll") is False:
                time.sleep(30)
                continue
            if TG_BOT["me"] is None:
                TG_BOT["me"] = tg_api("getMe").get("username")
            if TG_BOT["offset"] is None:
                try:
                    TG_BOT["offset"] = int(TG_OFFSET_FILE.read_text().strip())
                except (OSError, ValueError):
                    TG_BOT["offset"] = 0
            ups = tg_api("getUpdates", {"offset": TG_BOT["offset"], "timeout": 50, "allowed_updates": ["message"]}, timeout=70)
            TG_BOT.update(polled_at=time.time(), error="")
            for u in ups:
                TG_BOT["offset"] = u["update_id"] + 1
                try:
                    if u.get("message"):
                        tg_handle(u["message"])
                except Exception as ex:  # noqa: BLE001 — một tin lỗi không được làm chết vòng nhận
                    TG_BOT["error"] = f"xử lý tin: {ex}"
            if ups:
                TG_OFFSET_FILE.write_text(str(TG_BOT["offset"]))
            wait = 5
        except Exception as ex:  # noqa: BLE001 — mạng / token sai: ghi lỗi, chờ lâu dần rồi thử lại
            TG_BOT["error"] = str(ex)[-300:]
            time.sleep(wait)
            wait = min(wait * 2, 300)


def ask_summary(req):
    name = req.get("display_name") or req.get("tool_name") or "tool"
    inp = req.get("input") or {}
    s = tool_summary(inp) if req.get("tool_name") not in ("Write", "Edit", "MultiEdit") else (inp.get("file_path") or "")
    return name, (s or req.get("description") or "")[:300]


def on_ask(job, request_id, req):
    code = new_code("ask", rid=job.rid, request_id=request_id)
    job.ask_codes[request_id] = code
    if should_notify(job):
        name, s = ask_summary(req)

        def send():
            if job.ask_codes.get(request_id) != code or job.proc.poll() is not None:
                return  # đã trả lời trên web / lượt đã dừng trong lúc chờ
            job.tg_sent.add(code)
            notify(f"🔐 [ccd:{code}] {job.project()} · {name}: {s}\nTrả lời: ok {code} · always {code} · no {code} <chỉ dẫn>")
        t = threading.Timer(ASK_TG_DELAY, send)
        t.daemon = True
        t.start()


ASK_TG_DELAY = float(os.environ.get("CCDESK_ASK_TG_DELAY", "20"))  # giây: đang ngồi web thì duyệt luôn, khỏi ồn Telegram


# vắng mặt = khoá màn hình, hoặc lâu không đụng phím/chuột, hoặc nắp gập mà 1 phút không đụng (gập máy + màn hình ngoài
# vẫn là đang dùng), hoặc không còn tab nào đang hiển thị gửi heartbeat
HEARTBEATS = {}  # tab id -> (thời điểm, visible)
_presence = {"at": 0, "v": None}


def screen_locked():
    try:
        import ctypes
        import ctypes.util
        cf = ctypes.cdll.LoadLibrary(ctypes.util.find_library("CoreFoundation"))
        cg = ctypes.cdll.LoadLibrary(ctypes.util.find_library("CoreGraphics"))
        cg.CGSessionCopyCurrentDictionary.restype = ctypes.c_void_p
        cf.CFStringCreateWithCString.restype = ctypes.c_void_p
        cf.CFStringCreateWithCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32]
        cf.CFDictionaryGetValue.restype = ctypes.c_void_p
        cf.CFDictionaryGetValue.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        cf.CFBooleanGetValue.argtypes = [ctypes.c_void_p]
        cf.CFRelease.argtypes = [ctypes.c_void_p]
        d = cg.CGSessionCopyCurrentDictionary()
        if not d:
            return None
        key = cf.CFStringCreateWithCString(None, b"CGSSessionScreenIsLocked", 0x08000100)
        v = cf.CFDictionaryGetValue(d, key)
        out = bool(v and cf.CFBooleanGetValue(v))
        cf.CFRelease(key)
        cf.CFRelease(d)
        return out
    except (OSError, AttributeError):
        return None


def _ioreg(args, pat):
    try:
        out = subprocess.run(["ioreg", *args], capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    m = re.search(pat, out)
    return m.group(1) if m else None


def presence():
    if os.environ.get("CCDESK_PRESENCE"):  # test: present | away
        away = os.environ["CCDESK_PRESENCE"] == "away"
        return {"away": away, "reasons": ["test"] if away else [], "lid_closed": False, "locked": False, "idle_s": 0, "tabs": 0}
    if time.time() - _presence["at"] < 5 and _presence["v"]:
        return _presence["v"]
    now = time.time()
    lid = _ioreg(["-r", "-k", "AppleClamshellState", "-d", "4"], r'"AppleClamshellState" = (\w+)') == "Yes"
    idle = _ioreg(["-c", "IOHIDSystem", "-d", "4"], r'"HIDIdleTime" = (\d+)')
    idle = int(idle) / 1e9 if idle else 0
    locked = bool(screen_locked()) if sys.platform == "darwin" else False
    tabs = sum(1 for t, vis in HEARTBEATS.values() if vis and now - t < 60)
    idle_max = float(CFG.get("away_idle_s") or 300)
    reasons = []
    if locked:
        reasons.append("màn hình khoá")
    if idle >= idle_max:
        reasons.append(f"{int(idle // 60)} phút không đụng phím/chuột")
    elif lid and idle >= 60:
        reasons.append("nắp gập, không đụng phím/chuột")
    if not tabs:
        reasons.append("không có tab CC Desk nào đang hiển thị")
    v = {"away": bool(reasons), "reasons": reasons, "lid_closed": lid, "locked": locked, "idle_s": round(idle), "tabs": tabs}
    _presence.update(at=now, v=v)
    return v


def heartbeat(tab, visible):
    tab = str(tab or "")[:40]
    if tab:
        HEARTBEATS[tab] = (time.time(), bool(visible))
        for k, (t, _) in list(HEARTBEATS.items()):
            if time.time() - t > 300:
                HEARTBEATS.pop(k, None)
        _presence["at"] = 0
    return tg_status()


def tg_status():
    reload_cfg_if_changed()
    bot = {"ready": tg_bot_ready(), "username": TG_BOT["me"], "chat_id": tg_bot_conf()["chat_id"], "error": TG_BOT["error"],
           "polled_at": TG_BOT["polled_at"], "handled": TG_BOT["handled"]}
    return {"mode": tg_mode(), "presence": presence(), "hermes": bool(hermes_bin()), "bot": bot, "notify": NOTIFY_LOG[-5:]}


def save_tg_mode(mode):
    if mode not in TG_MODES:
        raise RuntimeError("telegram_mode phải là off | auto | on")
    data = migrate_v1(read_cfg_file())
    data["telegram_mode"] = mode
    write_cfg_file(data)
    CFG.clear()
    CFG.update(load_cfg())
    global _cfg_mtime
    _cfg_mtime = cfg_mtime()
    return tg_status()


# ---------------------------------------------------------------- MCP server cho Hermes (ra lệnh làm task từ Telegram)
# POST /mcp, MCP streamable HTTP trả JSON (không SSE), JSON-RPC 2.0. Chỉ nhận từ loopback, kèm Authorization: Bearer <mcp_token>.

MCP_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
MCP_INSTRUCTIONS = """CC Desk chạy Claude Code trên máy anh Đạt. Dùng khi anh nhắn kiểu "dùng cc-desk làm task …".
Tin Telegram từ CC Desk có mã [ccd:xxxx]. Anh trả lời:
- "ok xxxx" → answer(code="xxxx", decision="allow"); "always xxxx" → decision="always"; "no xxxx <chỉ dẫn>" → decision="deny", message=<chỉ dẫn>
- "reply xxxx <nội dung>" → reply(target="xxxx", message=<nội dung>)
Chuyển nguyên văn nội dung anh viết, không tự diễn giải. Báo lại cho anh kết quả tool trả về.

Trưởng nhóm / nhân viên Kiro: phiên Claude chính (trưởng nhóm) giao việc nặng cho nhân viên chạy trên Kiro (không tốn hạn mức Claude):
worker_start(role, verify) → worker_wait (duyệt câu hỏi quyền bằng answer nếu có; lệnh nguy hiểm đã bị luật tự từ chối) → đọc verify + loop
→ review diff → worker_reply để yêu cầu sửa → lặp tới khi loop.stop. Lỗi phải bắt sửa nhiều lần → worker_lesson. Song song → isolation=worktree + worker_finish.

Chờ lâu (build CI/Jenkins, deploy, nhân viên Kiro chạy dài): ĐỪNG poll/sleep hay gọi worker_wait lặp lại — gọi watch_start(wake_run=$CCDESK_RUN_ID, …)
rồi kết thúc lượt; CC Desk tự kiểm tra nền, báo điện thoại anh và chạy tiếp phiên này kèm kết quả. watch_list / watch_stop để xem / huỷ."""


def _s(desc, **kw):
    return {"type": "string", "description": desc, **kw}


MCP_TOOLS = [
    {"name": "start_task", "description": "Giao một task cho Claude Code (phiên mới hoặc tiếp phiên cũ). Câu hỏi quyền và kết quả sẽ được báo qua Telegram kèm mã [ccd:xxxx]. "
                                          "Ví dụ: start_task(prompt='/feature-workflow PROJ-123', cwd='~/code/my-repo').",
     "inputSchema": {"type": "object", "required": ["prompt", "cwd"], "properties": {
         "prompt": _s("Prompt gửi Claude Code, có thể bắt đầu bằng /tên-skill"), "cwd": _s("Thư mục làm việc (đường dẫn tuyệt đối)"),
         "mode": _s("Chế độ quyền", enum=["acceptEdits", "default", "plan", "bypassPermissions"]),
         "model": _s("sonnet | opus | haiku, bỏ trống = mặc định"), "session_id": _s("Tiếp tục phiên này (tuỳ chọn)")}}},
    {"name": "task_status", "description": "Tiến độ một lượt chạy: đang chạy hay xong, câu hỏi quyền đang chờ (kèm mã), đoạn trả lời cuối.",
     "inputSchema": {"type": "object", "required": ["run_id"], "properties": {"run_id": _s("run_id từ start_task / reply")}}},
    {"name": "answer", "description": "Trả lời câu hỏi quyền [ccd:xxxx]: allow (ok), always (luôn cho phép), deny (no, kèm chỉ dẫn).",
     "inputSchema": {"type": "object", "required": ["code", "decision"], "properties": {
         "code": _s("Mã 4 ký tự trong tin Telegram"), "decision": _s("allow | always | deny", enum=["allow", "always", "deny"]),
         "message": _s("Chỉ dẫn cho Claude khi từ chối (tuỳ chọn)")}}},
    {"name": "reply", "description": "Gửi tin nhắn tiếp vào một phiên Claude Code (vd trả lời câu hỏi CONFIRM của skill). target = mã [ccd:xxxx] hoặc session_id.",
     "inputSchema": {"type": "object", "required": ["target", "message"], "properties": {
         "target": _s("Mã 4 ký tự hoặc session_id"), "message": _s("Nội dung anh trả lời")}}},
    {"name": "stop_task", "description": "Dừng một lượt chạy.",
     "inputSchema": {"type": "object", "required": ["run_id"], "properties": {"run_id": _s("run_id")}}},
    {"name": "list_sessions", "description": "Các phiên Claude Code gần đây (lọc theo tiêu đề / thư mục / nội dung nếu có q).",
     "inputSchema": {"type": "object", "properties": {"q": _s("Từ khoá (tuỳ chọn)")}}},
    {"name": "worker_start", "description": "Giao việc cho NHÂN VIÊN KIRO: một Claude Code khác chạy trên Kiro (qua 9router), không tốn hạn mức Claude của anh. "
                                           "Viết task như giao cho người: mục tiêu, file/chỗ cần sửa, tiêu chí xong, lệnh test. Trả run_id + session_id; gọi worker_wait để chờ.",
     "inputSchema": {"type": "object", "required": ["task", "cwd"], "properties": {
         "task": _s("Yêu cầu chi tiết cho nhân viên"), "cwd": _s("Thư mục làm việc (đường dẫn tuyệt đối)"),
         "model": _s("Model Kiro: mặc định kr/claude-sonnet-5.5; kr/claude-haiku-5.5 cho việc vặt. Opus bị chặn (tốn credit Kiro) trừ khi config worker.allow_opus"),
         "mode": _s("Chế độ quyền, mặc định acceptEdits (tự sửa file, lệnh khác hỏi trưởng nhóm)", enum=["acceptEdits", "default", "plan", "bypassPermissions"]),
         "role": _s("Vai: " + " · ".join(f"{k} = {v['desc']}" for k, v in WORKER_ROLES.items()), enum=list(WORKER_ROLES)),
         "verify": _s("Lệnh tự kiểm tra khi nhân viên xong (vd 'dotnet build -v q && dotnet test --no-build'). Bỏ trống = theo worker.verify trong config. "
                      "worker_wait trả bản tóm tắt PASS/FAIL + dòng lỗi, không cần tự chạy lại để đọc log"),
         "isolation": _s("worktree = làm trên git worktree riêng (chạy nhiều nhân viên song song không đè file); xong gọi worker_finish", enum=["", "worktree"])}}},
    {"name": "worker_wait", "description": "Chờ nhân viên Kiro: trả về khi xong, khi có câu hỏi quyền cần trưởng nhóm duyệt (pending: trả lời bằng answer(code, decision)), "
                                          "hoặc hết timeout_s (vẫn đang chạy: gọi lại). Kèm báo cáo cuối và danh sách file đổi (git status).",
     "inputSchema": {"type": "object", "required": ["run_id"], "properties": {
         "run_id": _s("run_id từ worker_start / worker_reply"), "timeout_s": {"type": "integer", "description": "Mặc định 300, tối đa 600"}}}},
    {"name": "worker_reply", "description": "Nhắn tiếp cho nhân viên Kiro trong CÙNG phiên (nhân viên còn nhớ ngữ cảnh): yêu cầu sửa sau review, trả lời câu hỏi, giao bước tiếp.",
     "inputSchema": {"type": "object", "required": ["session_id", "message"], "properties": {
         "session_id": _s("session_id của nhân viên"), "message": _s("Nội dung (góp ý review cụ thể: file, dòng, sửa thế nào)"),
         "model": _s("Đổi model Kiro cho lượt này (tuỳ chọn)")}}},
    {"name": "worker_compact", "description": "Compact ngữ cảnh phiên nhân viên (/compact) để các lượt sau rẻ hơn mà không phải mở phiên mới. "
                                            "worker_reply đã tự làm khi phiên dài; gọi tay khi muốn chỉ định cần giữ lại gì.",
     "inputSchema": {"type": "object", "required": ["session_id"], "properties": {
         "session_id": _s("session_id của nhân viên"), "focus": _s("Cần giữ lại gì trong bản tóm tắt (tuỳ chọn)")}}},
    {"name": "compact_session", "description": "Compact ngữ cảnh một phiên Claude của anh (không phải nhân viên) khi phiên quá dài, để lần mở lại rẻ hơn. "
                                             "Không báo Telegram. Phiên đang chạy thì từ chối.",
     "inputSchema": {"type": "object", "required": ["session_id"], "properties": {
         "session_id": _s("session_id"), "cwd": _s("Thư mục làm việc của phiên (tuỳ chọn, mặc định đọc từ phiên)"),
         "focus": _s("Cần giữ lại gì trong bản tóm tắt (tuỳ chọn)")}}},
    {"name": "worker_finish", "description": "Kết thúc phiên nhân viên chạy trên worktree riêng: apply = đưa thay đổi về thư mục gốc (chưa commit) rồi xoá worktree; discard = bỏ hết.",
     "inputSchema": {"type": "object", "required": ["session_id", "action"], "properties": {
         "session_id": _s("session_id của nhân viên"), "action": _s("apply | discard", enum=["apply", "discard"])}}},
    {"name": "worker_lesson", "description": "Ghi một bài học cho nhân viên ở repo này (lỗi đã phải bắt sửa, quy ước ngầm). Tự gắn vào system prompt của nhân viên lần sau. "
                                           "lesson rỗng = xem danh sách.",
     "inputSchema": {"type": "object", "required": ["cwd"], "properties": {
         "cwd": _s("Thư mục repo"), "lesson": _s("1 câu, bắt đầu bằng hành động. Vd: 'Tiền dùng decimal, không dùng double'")}}},
    {"name": "usage_report", "description": "Chi phí / token theo ngày: các lượt chạy qua CC Desk (Claude và Kiro) + số liệu 9router (gồm cả Hermes).",
     "inputSchema": {"type": "object", "properties": {"days": {"type": "integer", "description": "Số ngày gần nhất, mặc định 1 (hôm nay)"}}}},
    {"name": "pipeline_start", "description": "Chạy một DÂY CHUYỀN (pipeline) nhiều bước có cổng duyệt qua Telegram. "
                                             "dev = Plan (Claude) → ⛩ duyệt plan → Code (Kiro) → Review độc lập (lỗi thì trả Kiro sửa) → ⛩ duyệt MR → commit/push/MR. "
                                             "Ví dụ: pipeline_start(name='dev', cwd='/Users/.../repo', vars={'ticket': 'PROJ-123', 'task': '...'}). "
                                             "Cổng duyệt gửi Telegram mã [ccd:xxxx]: ok xxxx = đi tiếp, no xxxx <góp ý> = làm lại, no xxxx = dừng (gọi answer như câu hỏi quyền).",
     "inputSchema": {"type": "object", "required": ["vars"], "properties": {
         "name": _s("Tên dây chuyền, mặc định dev (xem pipeline_status)"), "cwd": _s("Thư mục làm việc (tuyệt đối); bỏ trống = mặc định của dây chuyền"),
         "vars": {"type": "object", "description": "Biến của dây chuyền, vd {ticket, task, branch}"}}}},
    {"name": "eval_run", "description": "Chạy BỘ EVAL nhân viên Kiro (các task mẫu trong evals/cases, chấm tự động) để so chất lượng/token khi đổi prompt, "
                                        "model hay skill. Chạy nền ~ vài chục phút; mỗi lúc chỉ 1 lượt.",
     "inputSchema": {"type": "object", "properties": {
         "label": _s("Nhãn để so sánh, vd 'truoc-doi-prompt'"), "model": _s("Model Kiro (trống = mặc định)"),
         "cases": {"type": "array", "items": {"type": "string"}, "description": "Chỉ chạy các case id này (tuỳ chọn)"}}}},
    {"name": "eval_report", "description": "Không tham số: danh sách lượt eval + case. run_id: kết quả từng case. run_id + compare_to: so sánh (B=run_id, A=compare_to).",
     "inputSchema": {"type": "object", "properties": {"run_id": _s("Mã lượt eval"), "compare_to": _s("Mã lượt gốc để so")}}},
    {"name": "trace", "description": "Phân tích 1 phiên Claude/Kiro: token, thời gian, tool theo từng bước, tool tốn nhất, lời khuyên tiết kiệm. "
                                     "Xem chi tiết trên trang /trace?sid=<id>.",
     "inputSchema": {"type": "object", "required": ["session_id"], "properties": {"session_id": _s("session_id của phiên")}}},
    {"name": "pipeline_status", "description": "Không có run_id: danh sách dây chuyền + các lượt gần đây. Có run_id: chi tiết từng bước + timeline.",
     "inputSchema": {"type": "object", "properties": {"run_id": _s("Mã lượt dây chuyền hoặc mã [ccd:xxxx] của cổng (tuỳ chọn)")}}},
    {"name": "pipeline_decide", "description": "Duyệt cổng / bước lỗi của dây chuyền (giống answer với mã cổng).",
     "inputSchema": {"type": "object", "required": ["run_id", "decision"], "properties": {
         "run_id": _s("Mã lượt hoặc mã cổng"), "decision": _s("allow | deny", enum=["allow", "deny"]),
         "message": _s("Góp ý khi deny (trống = dừng dây chuyền)")}}},
    {"name": "pipeline_stop", "description": "Dừng một lượt dây chuyền.",
     "inputSchema": {"type": "object", "required": ["run_id"], "properties": {"run_id": _s("Mã lượt")}}},
    {"name": "watch_start", "description": "Theo dõi NỀN thay cho tự chờ/poll (tiết kiệm token): CC Desk kiểm tra định kỳ, xong/lỗi thì báo điện thoại anh "
                                           "và ĐÁNH THỨC phiên của bạn (chạy tiếp với kết quả). Gọi xong thì kết thúc lượt. "
                                           "kind=cmd: lệnh shell kiểm tra (exit 0 [+ khớp match] = xong, khớp fail = lỗi), vd curl API Jenkins / gh run view / kubectl rollout status. "
                                           "kind=run: chờ lượt CC Desk / nhân viên Kiro (run_id) xong hoặc cần duyệt quyền. "
                                           "kind=ai: mỗi ≥120 s hỏi Haiku (có MCP như Jira/Jenkins) một câu chỉ-đọc, xong khi câu trả lời khớp match.",
     "inputSchema": {"type": "object", "required": ["title", "kind"], "properties": {
         "title": _s("Tên ngắn, vd 'Build CI api-service #812'"), "kind": _s("cmd | run | ai", enum=["cmd", "run", "ai"]),
         "cmd": _s("kind=cmd: lệnh kiểm tra"), "run_id": _s("kind=run: mã lượt cần chờ"), "prompt": _s("kind=ai: câu hỏi cho Haiku"),
         "match": _s("regex: khớp = xong"), "fail": _s("regex: khớp = lỗi"), "cwd": _s("Thư mục chạy lệnh"),
         "every_s": {"type": "integer", "description": "Chu kỳ kiểm tra (giây, mặc định 60)"},
         "timeout_min": {"type": "integer", "description": "Bỏ cuộc sau N phút (mặc định 120)"},
         "wake_run": _s("Thường = biến môi trường $CCDESK_RUN_ID của bạn (để đánh thức đúng phiên)"),
         "wake_session": _s("Hoặc session_id cần đánh thức"), "then": _s("wake (mặc định) | notify", enum=["wake", "notify"])}}},
    {"name": "watch_list", "description": "Các theo dõi nền (đang chạy + gần đây).", "inputSchema": {"type": "object", "properties": {}}},
    {"name": "watch_stop", "description": "Huỷ một theo dõi nền.",
     "inputSchema": {"type": "object", "required": ["watch_id"], "properties": {"watch_id": _s("Mã theo dõi")}}},
]

DECISIONS = {"allow": "allow", "ok": "allow", "yes": "allow", "y": "allow", "always": "always",
             "deny": "deny", "no": "deny", "n": "deny"}


def ensure_mcp_token():
    if CFG.get("mcp_token"):
        return CFG["mcp_token"]
    data = migrate_v1(read_cfg_file())
    data["mcp_token"] = data.get("mcp_token") or "ccd_" + secrets.token_urlsafe(24)
    write_cfg_file(data)
    CFG.clear()
    CFG.update(load_cfg())
    global _cfg_mtime
    _cfg_mtime = cfg_mtime()
    return CFG["mcp_token"]


def wait_session(job, t=15):
    end = time.time() + t
    while not job.session_id and not job.done and time.time() < end:
        time.sleep(0.1)
    return job.session_id


def task_status(rid):
    job = JOBS.get(rid or "")
    if not job:
        raise RuntimeError("Không có lượt chạy này (có thể đã xong quá 30 phút hoặc server vừa khởi động lại)")
    io = PENDING.get(job.rid) or {}
    pending = []
    for req_id, req in (io.get("asks") or {}).items():
        name, s = ask_summary(req)
        pending.append({"code": job.ask_codes.get(req_id, ""), "tool": name, "summary": s})
    tail = (job.last_text or "").strip()
    out = {"run_id": job.rid, "state": "running" if not job.done else "done", "session_id": job.session_id, "cwd": job.cwd,
           "elapsed_s": round((job.ended or time.time()) - job.started), "pending": pending,
           "last_text": ("…" + tail[-1500:]) if len(tail) > 1500 else tail}
    if job.result:
        out["result"] = {"is_error": bool(job.result.get("is_error")), "num_turns": job.result.get("num_turns"),
                         "duration_s": round((job.result.get("duration_ms") or 0) / 1000)}
    if job.next_rid:
        out["continued_as"] = job.next_rid
    return out


def mcp_reply(target, message):
    target = str(target or "").strip().removeprefix("ccd:")
    message = str(message or "").strip()
    if not message:
        raise RuntimeError("Thiếu nội dung")
    info = CODES.get(target.lower()) or {}
    if info.get("kind") == "gate":  # "reply xxxx <góp ý>" ở cổng duyệt = làm lại theo góp ý
        return PIPES.decide(info["pipe"], "deny", message)
    if info.get("kind") == "ask":
        raise RuntimeError(f"Mã {target} là câu hỏi quyền, dùng answer(code, decision)")
    sid = info.get("session_id") or (target if SID_RE.fullmatch(target) else "")
    if not sid:
        raise RuntimeError(f"Không tìm thấy mã / phiên '{target}'")
    cwd = info.get("cwd") or session_detail(sid).get("cwd")
    job = start_run({"prompt": message, "session_id": sid, "cwd": cwd, "mode": info.get("mode") or "acceptEdits",
                     "model": info.get("model") or ""}, "mcp")
    return {"run_id": job.rid, "session_id": sid}


def git_changes(cwd):
    try:
        r = subprocess.run(["git", "status", "--porcelain"], cwd=cwd, capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode:
        return None
    lines = r.stdout.splitlines()
    return lines[:80] + ([f"… và {len(lines) - 80} file khác"] if len(lines) > 80 else [])


def worker_start(task, cwd, model="", mode="", session_id="", role="", verify="", isolation="", pipe=""):
    if not str(task or "").strip():
        raise RuntimeError("Thiếu task")
    role = str(role or "").strip() or "coder"
    if role not in WORKER_ROLES:
        raise RuntimeError("role phải là " + " | ".join(WORKER_ROLES))
    notes = []
    if "opus" in str(model or "").lower() and not (CFG.get("worker") or {}).get("allow_opus"):
        # Opus trên Kiro đốt credit gấp nhiều lần; trưởng nhóm đã lo phần plan/review nên nhân viên dùng Sonnet là đủ
        notes.append(f"Không dùng {model} cho nhân viên (tốn credit Kiro), đã chuyển về {worker_conf()['model']}. Bật worker.allow_opus nếu thật cần.")
        model = ""
    if not cwd or not Path(str(cwd)).expanduser().is_dir():
        raise RuntimeError(f"Thư mục không tồn tại: {cwd}")
    cwd = str(Path(str(cwd)).expanduser())
    wt = {}
    if isolation == "worktree" and not session_id:
        wt = make_worktree(cwd)
        cwd = wt["cwd"]
        if wt.get("note"):
            notes.append(wt["note"])
    verify = verify_cmd_for(cwd, verify)
    mode = mode or WORKER_ROLES[role].get("mode") or "acceptEdits"
    job = start_run({"prompt": task, "cwd": cwd, "mode": mode, "model": model or "", "session_id": session_id,
                     "role": role, "verify": verify, "_pipe": pipe}, "worker")
    sid = wait_session(job)
    if sid:
        info = WORKER_SESSIONS.setdefault(sid, {})
        info.update(cwd=job.cwd, mode=job.mode, model=job.model, role=role, verify=verify, at=time.time(),
                    **{k: wt[k] for k in ("worktree", "branch", "origin") if k in wt})
        save_worker_state()
    out = {"run_id": job.rid, "session_id": sid, "model": job.model, "role": role, "cwd": job.cwd}
    if verify:
        out["verify"] = verify
    if wt:
        out.update(worktree=wt["worktree"], branch=wt["branch"],
                   finish="Xong việc: worker_finish(session_id, 'apply') đưa thay đổi về thư mục gốc (chưa commit) hoặc 'discard'.")
    if notes:
        out["note"] = " ".join(notes)
    return out


def worker_wait(rid, timeout_s=300):
    job = JOBS.get(rid or "")
    if not job:
        raise RuntimeError("Không có lượt chạy này (có thể đã xong quá 30 phút hoặc server vừa khởi động lại)")
    end = time.time() + max(5, min(int(timeout_s or 300), 600))
    with job.cond:
        while not job.done and not (PENDING.get(job.rid) or {}).get("asks") and time.time() < end:
            job.cond.wait(1)
    out = task_status(rid)
    out["state"] = "done" if job.done else ("waiting_permission" if out["pending"] else ("verifying" if job.verifying else "running"))
    out["role"] = job.role
    tail = (job.last_text or "").strip()
    out["last_text"] = ("…" + tail[-8000:]) if len(tail) > 8000 else tail
    if out["pending"]:
        out["hint"] = "Nhân viên đang chờ duyệt: answer(code, 'allow'|'always'|'deny', message) rồi worker_wait tiếp."
    if job.auto_denied:
        out["auto_denied"] = job.auto_denied[-10:]
    if job.done:
        out["changed_files"] = git_changes(job.cwd)
        if job.code not in (0, None) and not job.result:
            out["error"] = (job.events[-1] if job.events else "")[-1500:]
        if job.verify:
            out["verify"] = {k: v for k, v in job.verify.items() if k != "signature"}
        info = WORKER_SESSIONS.get(job.session_id)
        if info is not None and not getattr(job, "looped", None):
            job.looped = loop_status(info, job.verify if job.verify_cmd else None)
            save_worker_state()
        if getattr(job, "looped", None):
            out["loop"] = job.looped
        u = (job.result or {}).get("usage") or {}
        tin = (u.get("input_tokens") or 0) + (u.get("cache_read_input_tokens") or 0) + (u.get("cache_creation_input_tokens") or 0)
        turns = (job.result or {}).get("num_turns") or 0
        if tin:
            ctx = tin // max(1, turns)
            out["tokens"] = {"input": tin, "output": u.get("output_tokens") or 0, "turns": turns, "avg_context": ctx}
            if info is not None:
                info["ctx"] = ctx
                save_worker_state()
            if ctx > long_context():
                out["tokens"]["advice"] = (f"Ngữ cảnh trung bình ~{ctx // 1000}k token/lượt (Kiro không có prompt cache). worker_reply tiếp theo "
                                           "CC Desk sẽ tự /compact phiên trước khi gửi, không cần mở phiên mới. Việc mới không liên quan thì vẫn nên worker_start phiên mới.")
        if job.compacted:
            out["compacted"] = job.compacted
    return out


COMPACT_FOCUS = ("Giữ lại: yêu cầu / spec của trưởng nhóm, các góp ý review còn mở, file đã sửa và lý do, quyết định đã chốt, "
                 "lệnh build/test và kết quả gần nhất. Bỏ: nội dung file đã đọc, output lệnh dài.")


def long_context():
    return int((CFG.get("worker") or {}).get("long_context") or 60000)


LEAD_COMPACT_FOCUS = ("Giữ lại: mục tiêu và việc đang dở, quyết định/quy ước anh đã chốt, file đã sửa và lý do, nhánh/MR/ticket liên quan, "
                      "lệnh build/test và kết quả gần nhất, việc còn lại. Bỏ: nội dung file đã đọc, output lệnh dài, bước đã xong không còn dùng.")


def worker_compact(sid, focus="", timeout_s=300, source="worker", cwd=""):
    """Chạy /compact trên phiên (đồng bộ). source=worker: phiên nhân viên; maint: phiên của anh, chạy bảo trì ban đêm (không báo).
    Trả compact_metadata (pre_tokens → post_tokens)."""
    sid = str(sid or "").strip()
    if sid in ACTIVE.values():
        raise RuntimeError("Phiên đang chạy, đợi xong rồi mới compact")
    info = (WORKER_SESSIONS.get(sid) or {}) if source == "worker" else {}
    cwd = cwd or info.get("cwd") or session_detail(sid).get("cwd")
    job = start_run({"prompt": "/compact " + (focus or COMPACT_FOCUS), "session_id": sid, "cwd": cwd, "mode": info.get("mode") or "",
                     "model": info.get("model") or "", "role": info.get("role") or ""}, source)
    end = time.time() + timeout_s
    with job.cond:
        while not job.done and time.time() < end:
            job.cond.wait(1)
    if not job.done:
        job.proc.terminate()
        raise RuntimeError("Compact quá lâu, đã dừng")
    if not job.compacted:
        raise RuntimeError("Compact không thành công: " + (job.last_text or (job.events[-1] if job.events else ""))[-500:])
    if info:
        info["ctx"] = job.compacted.get("post_tokens") or 0
        info["compactions"] = int(info.get("compactions") or 0) + 1
        save_worker_state()
    return {"session_id": sid, **job.compacted}


def worker_reply(sid, message, model=""):
    sid = str(sid or "").strip()
    info = WORKER_SESSIONS.get(sid) or {}
    cwd = info.get("cwd") or session_detail(sid).get("cwd")
    compacted = None
    if int(info.get("ctx") or 0) > long_context() and (CFG.get("worker") or {}).get("auto_compact", True):
        try:  # phiên đã dài: compact trước để lượt sửa không phải gửi lại cả lịch sử (thay cho mở phiên mới)
            compacted = worker_compact(sid)
        except RuntimeError as ex:
            compacted = {"error": str(ex)}
    out = worker_start(message, cwd, model or info.get("model") or "", info.get("mode") or "", session_id=sid,
                       role=info.get("role") or "", verify=info.get("verify") or "")
    if compacted:
        out["compacted_before"] = compacted
    return out


# ---------------------------------------------------------------- Dây chuyền (pipeline.py): Plan → Code → Review → MR có cổng duyệt
def _await_job(job, started):
    """Chờ lượt xong; lượt tự đổi tài khoản (next_rid) thì chờ tiếp lượt mới."""
    while True:
        with job.cond:
            while not job.done:
                job.cond.wait(5)
        nxt = JOBS.get(job.next_rid or "")
        if not nxt:
            return job
        job = nxt
        started(job.rid, job.session_id)


def _job_result(job, cost=True):
    r = job.result or {}
    ok = bool(job.result) and not r.get("is_error")
    err = "" if ok else str(r.get("result") or (job.events[-1] if job.events else "") or f"exit {job.code}")[-1500:]
    return {"ok": ok, "text": job.last_text or str(r.get("result") or ""), "error": err, "session_id": job.session_id,
            "cost_usd": float(r.get("total_cost_usd") or 0) if cost else 0}


class PipeHost:
    def run_lead(self, prompt, cwd, sid, started, tag, mode="acceptEdits", model="", **_):
        job = start_run({"prompt": prompt, "cwd": cwd, "session_id": sid, "mode": mode, "model": model, "_pipe": tag}, "pipeline")
        started(job.rid, wait_session(job))
        return _job_result(_await_job(job, started))

    def run_worker(self, prompt, cwd, sid, started, tag, role="coder", verify="", model="", mode="", **_):
        out = worker_start(prompt, cwd, model, mode, session_id=sid, role=role, verify=verify, pipe=tag)
        job = JOBS[out["run_id"]]
        started(job.rid, out.get("session_id"))
        job = _await_job(job, started)
        res = _job_result(job, cost=False)  # Kiro: credit riêng, không tính vào chi phí Claude
        v = job.verify
        if v and res["ok"]:
            lines = v.get("failure_lines") or v.get("tail") or []
            res["text"] += "\n\nVERIFY: PASS" if v["ok"] else f"\n\nVERIFY: FAIL ({v['failures']} dòng lỗi, lệnh {v['command']})\n" + "\n".join(lines[:25])
        return res

    def stop_job(self, rid):
        p = RUNS.get(rid or "")
        if p:
            p.terminate()

    def notify(self, text):
        if (CFG.get("pipelines") or {}).get("notify", True):
            notify(text)

    def new_code(self, kind, preferred="", **data):
        return new_code(kind, preferred=preferred or "", **data)

    def drop_code(self, code):
        CODES.pop(code or "", None)


PIPES = pipeline.Engine(PipeHost())


class EvalHost:
    """Cầu nối evals.Runner ↔ nhân viên Kiro (xem evals.py)."""

    def worker_start(self, task, cwd, role, verify, model):
        return worker_start(task, cwd, model or "", "", role=role or "coder", verify=verify or "")

    def wait(self, rid, timeout_s):
        out = worker_wait(rid, timeout_s)
        job = JOBS.get(rid)
        asks = ((PENDING.get(job.rid) or {}).get("asks") or {}) if job else {}
        by_code = {job.ask_codes.get(k, ""): v for k, v in asks.items()} if job else {}
        for p in out.get("pending") or []:  # summary bị cắt 300 ký tự → gắn lệnh đầy đủ để eval tự duyệt an toàn
            req = by_code.get(p.get("code"))
            if req and req.get("tool_name") == "Bash":
                p["command"] = str((req.get("input") or {}).get("command") or "")
        return out

    def answer(self, code, decision, message=""):
        return mcp_call("answer", {"code": code, "decision": decision, "message": message})

    def stop(self, rid):
        p = RUNS.get(rid or "")
        if p:
            p.terminate()

    def run_shell(self, cmd, cwd, timeout):
        return run_shell(cmd, cwd, None, timeout)

    def notify(self, text):
        notify(text)


EVALS = evals.Runner(EvalHost())


def evals_overview():
    cases = [{"id": c["id"], "title": c.get("title", ""), "tags": c.get("tags") or []} for c in EVALS.cases()]
    return {"runs": EVALS.list_runs(), "cases": cases, "running": EVALS.running(), "errors": EVALS.errors}


def trace_session(sid):
    import tracing
    f = tracing.find_session(str(sid or "").strip())
    if not f:
        raise RuntimeError(f"Không thấy file phiên {sid}")
    return tracing.trace(f)


def mcp_call(name, a):
    a = a or {}
    if name == "watch_start":
        return extras.watch_start(**{k: a[k] for k in ("title", "kind", "cmd", "run_id", "cwd", "every_s", "timeout_min", "match", "fail",
                                                         "wake_run", "wake_session", "then", "prompt") if k in a})
    if name == "watch_list":
        return extras.watches()[-20:]
    if name == "watch_stop":
        return extras.watch_stop(a.get("watch_id") or "")
    if name == "worker_start":
        return worker_start(a.get("task") or a.get("prompt"), a.get("cwd"), a.get("model"), a.get("mode"),
                            role=a.get("role"), verify=a.get("verify"), isolation=a.get("isolation"))
    if name == "worker_wait":
        return worker_wait(a.get("run_id"), a.get("timeout_s") or 300)
    if name == "worker_reply":
        return worker_reply(a.get("session_id"), a.get("message"), a.get("model"))
    if name == "worker_compact":
        return worker_compact(a.get("session_id"), a.get("focus") or "")
    if name == "compact_session":
        return worker_compact(a.get("session_id"), a.get("focus") or LEAD_COMPACT_FOCUS, timeout_s=600, source="maint", cwd=a.get("cwd") or "")
    if name == "worker_finish":
        return worker_finish(a.get("session_id"), a.get("action"))
    if name == "worker_lesson":
        return add_lesson(a.get("cwd"), a.get("lesson"))
    if name == "usage_report":
        return usage_report(a.get("days") or 1)
    if name == "eval_run":
        return {"run_id": EVALS.start(str(a.get("label") or ""), str(a.get("model") or ""), a.get("cases") or None),
                "hint": "Chạy nền, tuần tự từng case; xong báo điện thoại. Xem eval_report(run_id) hoặc trang /evals."}
    if name == "eval_report":
        if a.get("compare_to"):
            return EVALS.compare(a.get("compare_to"), a.get("run_id"))
        if a.get("run_id"):
            r = EVALS.get(a.get("run_id"))
            if not r:
                raise RuntimeError("Không có lượt eval này")
            for c in r.get("cases") or []:
                c["check_tail"] = (c.get("check_tail") or "")[-400:]
            return r
        return evals_overview()
    if name == "trace":
        import tracing
        return tracing.summary(trace_session(a.get("session_id")))
    if name == "start_task":
        if not str(a.get("prompt") or "").strip():
            raise RuntimeError("Thiếu prompt")
        job = start_run({"prompt": a["prompt"], "cwd": a.get("cwd"), "mode": a.get("mode") or "acceptEdits",
                         "model": a.get("model") or "", "session_id": a.get("session_id") or ""}, "mcp")
        return {"run_id": job.rid, "session_id": wait_session(job), "note": "Câu hỏi quyền và kết quả sẽ báo qua Telegram."}
    if name == "task_status":
        return task_status(a.get("run_id"))
    if name == "pipeline_start":
        return PIPES.start(a.get("name") or "dev", a.get("cwd"), a.get("vars") or {})
    if name == "pipeline_status":
        if a.get("run_id"):
            return PIPES.public(PIPES.find(a["run_id"]), full=True)
        return {"pipelines": [{"name": d["name"], "title": d.get("title"), "vars": d.get("vars")} for d in PIPES.defs().values()],
                "runs": PIPES.list(10)}
    if name == "pipeline_decide":
        return PIPES.decide(a.get("run_id") or a.get("code"), DECISIONS.get(str(a.get("decision") or "").lower(), "deny"), a.get("message") or "")
    if name == "pipeline_stop":
        return PIPES.stop(a.get("run_id"))
    if name == "answer":
        code = str(a.get("code") or "").strip().lower().removeprefix("ccd:")
        info = CODES.get(code)
        if info and info.get("kind") == "gate":  # cổng duyệt dây chuyền: ok = đi tiếp, no <góp ý> = làm lại, no = dừng
            d = DECISIONS.get(str(a.get("decision") or "").strip().lower())
            return PIPES.decide(info["pipe"], "allow" if d in ("allow", "always") else "deny", str(a.get("message") or ""))
        if not info or info.get("kind") != "ask":
            raise RuntimeError(f"Mã {code} không còn chờ trả lời (đã trả lời, đã huỷ hoặc lượt chạy đã kết thúc)")
        decision = DECISIONS.get(str(a.get("decision") or "").strip().lower())
        if not decision:
            raise RuntimeError("decision phải là allow | always | deny")
        via = "lead" if (JOBS.get(info["rid"]) and JOBS[info["rid"]].source == "worker") else "telegram"
        return answer_permission(info["rid"], info["request_id"], decision, str(a.get("message") or ""), via=via)
    if name == "reply":
        return mcp_reply(a.get("target") or a.get("session_id") or a.get("code"), a.get("message"))
    if name == "stop_task":
        p = RUNS.get(a.get("run_id") or "")
        if p:
            p.terminate()
        return {"ok": bool(p)}
    if name == "list_sessions":
        q = str(a.get("q") or "").strip()
        rows = list_sessions()
        if q:
            ql = q.lower()
            hit = [s for s in rows if ql in s["title"].lower() or ql in s["cwd"].lower()]
            rows = hit + [s for s in search_sessions(q, 15) if s["id"] not in {x["id"] for x in hit}]
        busy = set(ACTIVE.values())
        return [{"session_id": s["id"], "title": s["title"], "cwd": s["cwd"], "running": s["id"] in busy,
                 "updated": time.strftime("%Y-%m-%d %H:%M", time.localtime(s["mtime"]))} for s in rows[:15]]
    raise KeyError(name)


def mcp_handle(msg):
    """Một JSON-RPC message → response (None với notification)."""
    if not isinstance(msg, dict):
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}}
    mid, method, params = msg.get("id"), msg.get("method"), msg.get("params") or {}
    if mid is None:  # notification (vd notifications/initialized)
        return None

    def ok(result):
        return {"jsonrpc": "2.0", "id": mid, "result": result}

    if method == "initialize":
        v = params.get("protocolVersion")
        return ok({"protocolVersion": v if v in MCP_VERSIONS else MCP_VERSIONS[1], "capabilities": {"tools": {"listChanged": False}},
                   "serverInfo": {"name": "ccdesk", "version": str(API_VERSION)}, "instructions": MCP_INSTRUCTIONS})
    if method == "ping":
        return ok({})
    if method == "tools/list":
        return ok({"tools": MCP_TOOLS})
    if method == "tools/call":
        try:
            res = mcp_call(params.get("name"), params.get("arguments"))
            return ok({"content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False, indent=1)}]})
        except KeyError:
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": f"Không có tool {params.get('name')}"}}
        except Exception as ex:  # noqa: BLE001
            return ok({"content": [{"type": "text", "text": f"Lỗi: {ex}"}], "isError": True})
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"Method not found: {method}"}}


class Handler(BaseHTTPRequestHandler):
    server_version = "CCDesk"

    def log_message(self, *a):
        pass

    # helpers
    def setup(self):
        if isinstance(self.request, ssl.SSLSocket):  # bắt tay TLS trong luồng riêng, client chậm không chặn accept()
            self.request.settimeout(15)
            self.request.do_handshake()
            self.request.settimeout(None)
        super().setup()

    def _host(self):
        host = (self.headers.get("Host") or "").lower()
        return host if host.endswith("]") else host.rsplit(":", 1)[0]  # bỏ port, trừ "[::1]" không có port

    def _remote(self):
        """Vào từ điện thoại qua `tailscale serve` (proxy từ chính máy này, Host = *.ts.net) → bắt đăng nhập PIN."""
        h = self.headers
        return is_remote_host(self._host()) or bool(h.get("Tailscale-User-Login") or h.get("X-Forwarded-For"))

    def _host_ok(self):
        if self.client_address[0] not in LOOPBACK:
            return False
        return self._host() in ALLOWED_HOSTS or self._remote()

    def _remote_ok(self):
        """Máy này: luôn qua. Từ xa: cần cookie đăng nhập PIN còn hạn của thiết bị chưa bị đăng xuất."""
        return not self._remote() or bool(self._device())

    def _device(self):
        """Id thiết bị từ cookie (chỉ khi vào từ xa)."""
        if not self._remote():
            return ""
        return remote_session_device(self.headers.get("Cookie") or "", self._client_info()["ip"])

    def _client_info(self):
        h = self.headers
        ip = h.get("Cf-Connecting-IP") or (h.get("X-Forwarded-For") or "").split(",")[0].strip()
        return {"ua": (h.get("User-Agent") or "")[:300], "ip": ip[:64], "country": (h.get("Cf-Ipcountry") or "")[:4],
                "email": (h.get("Cf-Access-Authenticated-User-Email") or h.get("Tailscale-User-Login") or "")[:120],
                "via": "cloudflare" if h.get("Cf-Ray") else ("tailscale" if h.get("Tailscale-User-Login") else "")}

    def _login_page(self, msg="", code=200):
        html = LOGIN_HTML.replace("__MSG__", msg)
        self._send(code, "text/html; charset=utf-8", html.encode())

    def _send(self, code, ctype, data, extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _json(self, obj, code=200):
        self._send(code, "application/json; charset=utf-8", json.dumps(obj, ensure_ascii=False).encode())

    def _err(self, msg, code=400):
        self._json({"error": msg}, code)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > MAX_BODY:  # từ chối trước khi đọc body
            self.close_connection = True
            raise BodyTooLarge(f"body {n} byte vượt giới hạn {MAX_BODY}")
        return json.loads(self.rfile.read(n) or b"{}")

    def _auth(self):
        return secrets.compare_digest(self.headers.get("X-Token", ""), TOKEN)

    # routes
    def do_GET(self):
        if not self._host_ok():
            return self._err("bad host", 403)
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        prefix = f"/raw/{TOKEN}"
        if u.path == "/manifest.webmanifest":
            return self._send(200, "application/manifest+json", json.dumps(PWA_MANIFEST, ensure_ascii=False).encode())
        if u.path in ("/icon.svg", "/apple-touch-icon.png", "/icon-192.png", "/icon-512.png"):
            return self._icon(u.path)
        if u.path == "/sw.js":
            return self._send(200, "text/javascript; charset=utf-8", webpush.SW_JS.encode(), {"Service-Worker-Allowed": "/"})
        if self._remote() and not remote_pin_set():
            return self._login_page("Chưa đặt PIN trên máy: chạy ~/.ccdesk/set-remote-pin.sh", 403)
        if not self._remote_ok():
            if u.path in ("/", "/pipelines", "/evals", "/trace", "/login"):
                return self._login_page()
            return self._err("unauthorized", 401)
        if u.path == "/":
            return self._index()
        if u.path == "/pipelines":
            return self._index("pipelines.html")
        if u.path in ("/evals", "/trace"):
            return self._index(u.path[1:] + ".html")
        if u.path.startswith(prefix + "/"):
            return self._raw(unquote(u.path[len(prefix):]))
        if u.path == "/mcp":  # chỉ hỗ trợ POST (không có luồng SSE từ server)
            return self._err("method not allowed", 405)
        if not u.path.startswith("/api/"):
            return self._err("not found", 404)
        if not self._auth():
            return self._err("unauthorized", 401)
        try:
            if u.path == "/api/run/attach":
                job = JOBS.get(q.get("rid", ""))
                if not job:
                    return self._err("Không có lượt chạy này", 404)
                return self._stream(job, int(q.get("from") or 0))
            if u.path == "/api/remote/devices":
                return self._json({"devices": devices_view(self._device()), "remote": self._remote()})
            if u.path == "/api/evals":
                return self._json(evals_overview())
            if u.path == "/api/evals/compare":
                try:
                    return self._json(EVALS.compare(q.get("a", ""), q.get("b", "")))
                except KeyError as e:
                    return self._err(f"Không có lượt eval {e}", 404)
            if u.path.startswith("/api/evals/"):
                r = EVALS.get(u.path.rsplit("/", 1)[-1])
                return self._json(r) if r else self._err("Không có lượt eval này", 404)
            if u.path == "/api/trace":
                return self._json(trace_session(q.get("sid", "")))
            if u.path == "/api/pipelines":
                return self._json({"defs": list(PIPES.defs().values()), "runs": PIPES.list(int(q.get("limit") or 30))})
            if u.path == "/api/pipelines/run":
                return self._json(PIPES.public(PIPES.find(q.get("id")), full=True))
            if u.path == "/api/runs":
                return self._json([j.public() for j in JOBS.values() if not j.done])
            if u.path == "/api/telegram":
                return self._json(tg_status())
            if u.path == "/api/sessions":
                return self._json(list_sessions())
            if u.path == "/api/session":
                return self._json(session_detail(q.get("id", "")))
            if u.path == "/api/files":
                return self._json(complete_files(q.get("cwd", ""), q.get("q", "")))
            if u.path == "/api/commands":
                return self._json(list_commands(q.get("cwd", "")))
            if u.path == "/api/auth":
                return self._json(auth_status(q.get("refresh") == "1"))
            if u.path == "/api/usage":
                return self._json(get_usage(q.get("refresh") == "1"))
            if u.path == "/api/usage-log":
                return self._json(usage_report(int(q.get("days") or 1)))
            if u.path == "/api/search":
                return self._json(search_sessions(q.get("q", "")))
            if u.path == "/api/ls":
                return self._json(list_dir(q.get("path", "")))
            if u.path == "/api/config":
                return self._json(public_cfg())
            if u.path == "/api/today":
                return self._json(extras.today())
            if u.path == "/api/asks":
                return self._json(extras.pending_asks())
            if u.path == "/api/review":
                p = q.get("path") or extras.latest_review()
                ok = p and Path(p).resolve().parent == extras.REVIEW_DIR.resolve() and Path(p).is_file()
                return self._json({"path": p if ok else "", "text": Path(p).read_text() if ok else ""})
        except Exception as e:  # noqa: BLE001
            return self._err(str(e), 500)
        self._err("not found", 404)

    def do_DELETE(self):
        self._err("method not allowed", 405)

    def do_POST(self):
        if urlparse(self.path).path == "/mcp":
            return self._mcp()
        if urlparse(self.path).path == "/login":
            return self._login()
        if not self._host_ok() or not self._remote_ok() or not self._auth():
            return self._err("unauthorized", 401)
        path = urlparse(self.path).path
        try:
            if path == "/api/run":
                return self._run(self._body())
            b = self._body()
            if path == "/api/evals/run":
                try:
                    return self._json({"run_id": EVALS.start(str(b.get("label") or ""), str(b.get("model") or ""), b.get("cases") or None)})
                except (RuntimeError, ValueError) as e:
                    return self._err(str(e), 409 if isinstance(e, RuntimeError) else 400)
            if path.startswith("/api/evals/") and path.endswith("/stop"):
                return self._json({"ok": EVALS.stop(path.split("/")[3])})
            if path == "/api/pipelines/start":
                return self._json(PIPES.start(b.get("name"), b.get("cwd"), b.get("vars") or {}))
            if path == "/api/pipelines/decide":
                return self._json(PIPES.decide(b.get("id"), "allow" if b.get("decision") == "allow" else "deny", b.get("message") or ""))
            if path == "/api/pipelines/stop":
                return self._json(PIPES.stop(b.get("id")))
            if path == "/api/inject":
                if not (b.get("text") or "").strip():
                    return self._json({"error": "Tin trống"}, 400)
                iid = inject_message(b.get("run_id", ""), b.get("text", ""))
                return self._json({"ok": bool(iid), "id": iid, "ended": not iid})
            if path == "/api/stop":
                p = RUNS.get(b.get("run_id", ""))
                if p:
                    p.terminate()
                return self._json({"ok": bool(p)})
            if path == "/api/heartbeat":
                return self._json(heartbeat(b.get("tab"), b.get("visible")))
            if path == "/api/remote/devices/revoke":
                cur = self._device()
                if b.get("others"):
                    ids = [i for i, d in load_devices().items() if i != cur and not d.get("revoked_at")]
                else:
                    ids = [str(b.get("id") or "")]
                return self._json({"ok": True, "revoked": revoke_devices(ids), "self": cur in ids})
            if path == "/api/push/key":
                return self._json({"key": webpush.public_key(), "subs": len(webpush.load_subs()),
                                   "telegram": telegram_enabled()})
            if path == "/api/push/subscribe":
                origin = ("https://" + (self.headers.get("Host") or "").lower()) if self._remote() else ""
                return self._json({"ok": True, "subs": webpush.subscribe(b.get("sub"), self.headers.get("User-Agent") or "", origin)})
            if path == "/api/push/unsubscribe":
                return self._json({"ok": True, "removed": webpush.unsubscribe(b.get("endpoint") or "")})
            if path == "/api/push/test":
                n = webpush.push_all({"title": "CC Desk", "body": "Thông báo đã bật ✓ — xong việc / cần duyệt sẽ báo ở đây.",
                                      "tag": "ccd-test", "url": "/"}, wait=True)
                return self._json({"ok": n > 0, "subs": n, "log": webpush.LOG[-n:] if n else []})
            if path == "/api/quick":
                return self._json(extras.quick_task(b.get("text") or "", b.get("mode") or "acceptEdits", b.get("at") or "", b.get("model") or ""))
            if path == "/api/queue/cancel":
                return self._json(extras.queue_cancel(b.get("id") or ""))
            if path == "/api/watch/stop":
                return self._json(extras.watch_stop(b.get("id") or ""))
            if path == "/api/review/run":
                r = extras.weekly_review()
                return self._json({k: r[k] for k in ("path", "errors", "repeated", "corrections")})
            if path == "/api/review/ask":
                return self._json(extras.review_ask())
            if path == "/api/push/telegram":
                webpush.set_pref("telegram", bool(b.get("on")))
                return self._json({"telegram": telegram_enabled()})
            if path == "/api/telegram":
                return self._json(save_tg_mode(b.get("mode")))
            if path == "/api/tts":
                wav = tts_wav(b.get("text", ""), b.get("voice"), clean=not b.get("raw"))
                return self._send(200, "audio/wav", wav)
            if path == "/api/stt":
                return self._json({"text": stt(b["audio"])})
            if path == "/api/upload":
                return self._json({"path": save_upload(b.get("cwd"), b.get("name"), b.get("data"))})
            if path == "/api/accounts/add":
                return self._json(add_account(b.get("label")))
            if path == "/api/accounts/code":
                return self._json(add_account_code(b.get("code")))
            if path == "/api/accounts/cancel":
                return self._json(cancel_add())
            if path == "/api/accounts/use":
                return self._json(use_account(b.get("id", "")))
            if path == "/api/accounts/remove":
                return self._json(remove_account(b.get("id", "")))
            if path == "/api/auth/login":
                return self._json(auth_login(str(b.get("email") or "").strip(), bool(b.get("console"))))
            if path == "/api/accounts/login":
                return self._json(auth_login(str(b.get("email") or "").strip(), False, b.get("label"), new_account=True))
            if path == "/api/accounts/credit":
                return self._json(set_credit(b.get("id", ""), b.get("on")))
            if path == "/api/auth/code":
                return self._json(auth_code(b.get("code")))
            if path == "/api/auth/cancel":
                return self._json(auth_cancel())
            if path == "/api/auth/logout":
                return self._json(auth_logout())
            if path == "/api/stat":
                return self._json(stat_paths(b.get("paths")))
            if path == "/api/permission":
                return self._json(answer_permission(b.get("run_id", ""), b.get("request_id", ""), b.get("decision", "deny"),
                                                    b.get("message", ""), b.get("rules")))
            if path == "/api/sessions/delete":
                return self._json(delete_sessions(b.get("ids") or []))
            if path == "/api/sessions/restore":
                return self._json(restore_sessions(b.get("moved")))
            if path == "/api/sessions/merge":
                return self._json(merge_sessions(b.get("ids") or []))
            if path == "/api/script":
                return self._json(video_script(b.get("text", ""), int(b.get("max_slides", 8)),
                                               int(b.get("diagrams", 0))))
            if path == "/api/config":
                save_cfg(b)
                return self._json(public_cfg())
            if path == "/api/models":
                # nhận cả cấu hình chưa lưu từ form để anh bấm "tải model" ngay khi vừa nhập base_url/key
                name, conf = b.get("name", ""), dict(b.get("conf") or {})
                if conf.get("api_key") in (None, "", KEEP_KEY):
                    conf["api_key"] = (CFG["providers"].get(name) or {}).get("api_key", "")
                for k in ("api_key_env", "headers"):
                    conf.setdefault(k, (CFG["providers"].get(name) or {}).get(k))
                return self._json({"models": providers.make(name, conf).models()})
        except BodyTooLarge as e:
            return self._err(str(e), 413)
        except Exception as e:  # noqa: BLE001
            return self._err(str(e), 500)
        self._err("not found", 404)

    def _index(self, page="index.html"):
        html = (APP_DIR / page).read_text("utf-8")
        cfg = {"home": str(Path.home()), "claude": bool(claude_bin()), "ai": public_cfg(), "api": API_VERSION}
        html = html.replace("__TOKEN__", TOKEN).replace("__CFG__", json.dumps(cfg, ensure_ascii=False))
        self._send(200, "text/html; charset=utf-8", html.encode())

    def _raw(self, p):
        f = Path(p)
        if not path_readable(f):  # kiểm trước is_file để không lộ file nhạy cảm có hay không
            return self._err("forbidden", 403)
        if not f.is_file():
            return self._err("not found", 404)
        f = f.resolve()
        ext = f.suffix.lower()
        ctype = MIME.get(ext) or ("text/plain; charset=utf-8" if ext in TEXT_EXT else "application/octet-stream")
        extra = {}
        if ext in (".html", ".htm", ".svg"):
            # file do AI sinh ra luôn bị cô lập, không đụng được vào app kể cả khi mở tab riêng
            extra["Content-Security-Policy"] = "sandbox allow-scripts allow-popups"
        self._send(200, ctype, f.read_bytes(), extra)

    def _run(self, b):
        try:
            job = start_run(b, "web")
        except RuntimeError as e:
            return self._err(str(e), 500 if "claude" in str(e) else 400)
        self._stream(job, 0)

    def _stream(self, job, start):
        """NDJSON: dòng "run" rồi các sự kiện từ vị trí start. Trình duyệt ngắt kết nối thì lượt chạy vẫn tiếp tục."""
        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        try:
            self.wfile.write((json.dumps({"type": "run", "run_id": job.rid, "from": start}) + "\n").encode())
            self.wfile.flush()
            for line in job.follow(start):
                self.wfile.write((line + "\n").encode())
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ssl.SSLError, OSError):
            pass
        finally:
            self.close_connection = True

    def _login(self):
        if not (self._host_ok() and self._remote()):
            return self._err("not found", 404)
        try:
            n = min(int(self.headers.get("Content-Length") or 0), 4096)
            form = {k: v[0] for k, v in parse_qs(self.rfile.read(n).decode("utf-8", "replace")).items()}
        except (ValueError, OSError):
            form = {}
        info = self._client_info()
        ok, msg = remote_login(form.get("pin", ""), describe_client(info))
        if not ok:
            return self._login_page(msg, 401)
        did, known = add_device(info)
        notify(("🔐 CC Desk: đăng nhập lại" if known else "🆕🔐 CC Desk: đăng nhập từ THIẾT BỊ MỚI") +
               f"\n{describe_client(info)}" + (f" · {info['email']}" if info.get("email") else "") +
               "\nKhông phải anh? Mở ⋯ → Thiết bị → Đăng xuất máy đó, rồi đổi PIN.")
        self.send_response(303)
        self.send_header("Location", "/")
        self.send_header("Set-Cookie", f"{REMOTE_COOKIE}={make_remote_session(did)}; Max-Age={REMOTE_DAYS * 86400}; "
                                       "Path=/; Secure; HttpOnly; SameSite=Strict")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _icon(self, path):
        if path == "/icon.svg":
            return self._send(200, "image/svg+xml", ICON_SVG.encode(), {"Cache-Control": "max-age=86400"})
        f = APP_DIR / "static" / path.lstrip("/")
        if not f.is_file():
            return self._err("not found", 404)
        self._send(200, "image/png", f.read_bytes())

    def _mcp(self):
        if self.client_address[0] not in LOOPBACK or not self._host_ok() or self._remote():
            return self._err("forbidden", 403)
        tok = CFG.get("mcp_token") or ""
        got = (self.headers.get("Authorization") or "").removeprefix("Bearer ").strip()
        if not tok or not secrets.compare_digest(got, tok):
            return self._err("unauthorized", 401)
        try:
            body = self._body()
        except BodyTooLarge as e:
            return self._err(str(e), 413)
        except ValueError:
            return self._json({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}, 400)
        out = [r for r in map(mcp_handle, body if isinstance(body, list) else [body]) if r is not None]
        if not out:
            self.send_response(202)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self._json(out if isinstance(body, list) else out[0])


class ThreadingHTTPServerV6(ThreadingHTTPServer):
    address_family = socket.AF_INET6
    daemon_threads = True


class DualStackServer(ThreadingHTTPServerV6):
    """Nghe "::" cho cả IPv4 lẫn IPv6 (cần cho port < 1024 trên macOS). Chặn máy khác ở Handler (LOOPBACK)."""

    def server_bind(self):
        self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        socketserver.TCPServer.server_bind(self)  # bỏ getfqdn() của HTTPServer: tra DNS ngược cho "::" có thể treo
        self.server_name, self.server_port = HOSTNAME, self.server_address[1]

    def handle_error(self, request, client_address):
        if not isinstance(sys.exc_info()[1], (ssl.SSLError, ConnectionError, TimeoutError)):
            super().handle_error(request, client_address)


class RedirectHandler(BaseHTTPRequestHandler):
    """http://<tên>/… → https://<tên>/…"""
    https_url = ""

    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.client_address[0] not in LOOPBACK:
            self.send_error(403)
            return
        self.send_response(301)
        self.send_header("Location", self.https_url + self.path)
        self.send_header("Content-Length", "0")
        self.end_headers()

    do_HEAD = do_GET


def start_https():
    """Trả URL https nếu chạy được: port 443 trên "::", không được thì 8443 chỉ trên loopback."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(TLS_DIR / "cert.pem", TLS_DIR / "key.pem")
    srv = None
    for addr in (("::", HTTPS_PORT), ("::1", 8443)):
        try:
            srv = (DualStackServer if addr[0] == "::" else ThreadingHTTPServerV6)(addr, Handler)
            break
        except OSError as e:
            print(f"⚠ Không mở được HTTPS ở [{addr[0]}]:{addr[1]}: {e}")
    if not srv:
        return None
    srv.socket = ctx.wrap_socket(srv.socket, server_side=True, do_handshake_on_connect=False)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    port = srv.server_address[1]
    url = f"https://{HOSTNAME}" + ("" if port == 443 else f":{port}") + "/"
    if port == 443:
        try:
            RedirectHandler.https_url = url.rstrip("/")
            red = DualStackServer(("::", 80), RedirectHandler)
            threading.Thread(target=red.serve_forever, daemon=True).start()
        except OSError:
            pass  # port 80 đang bận: vẫn vào được bằng https://
    return url


def main():
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    srv.daemon_threads = True
    # trình duyệt có thể phân giải *.localhost ra ::1 trước, nên nghe cả IPv6 loopback
    try:
        srv6 = ThreadingHTTPServerV6(("::1", PORT), Handler)
        srv6.daemon_threads = True
        threading.Thread(target=srv6.serve_forever, daemon=True).start()
    except OSError:
        pass
    url = f"http://{HOSTNAME}:{PORT}/"
    if TLS:
        try:
            url = start_https() or url
        except (OSError, ssl.SSLError) as e:
            print(f"⚠ Chứng chỉ ở {TLS_DIR} lỗi ({e}), chạy http. Tạo lại: sudo bash scripts/setup-https.sh")
    ensure_mcp_token()
    load_worker_state()
    PIPES.load()
    threading.Thread(target=budget_watch, daemon=True).start()
    load_codes()
    threading.Thread(target=tg_poll_loop, daemon=True).start()
    extras.init(sys.modules[__name__])
    hello = os.environ.pop("CCDESK_HELLO_SID", "")
    if hello and SID_RE.fullmatch(hello) and tg_bot_ready() and telegram_enabled():  # restart-after-turn.sh: báo đã chạy lại + mã để nhắn tiếp
        c = new_code("reply", session_id=hello)
        TG_BOT["last_code"] = c
        save_codes()
        notify(f"🔄 [ccd:{c}] CC Desk đã khởi động lại xong. Nhắn tiếp ở đây (không cần mã) là vào lại phiên {hello[:8]}.")
    print(f"CC Desk đang chạy: {url}   (hoặc http://127.0.0.1:{PORT}/ · Ctrl+C để tắt)")
    if not claude_bin():
        print("⚠ Không thấy lệnh 'claude' trong PATH")
    else:
        threading.Thread(target=refresh_init_cache, daemon=True).start()
    if "--no-open" not in sys.argv:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nTạm biệt.")
        for p in list(RUNS.values()):
            p.terminate()


if __name__ == "__main__":
    main()
