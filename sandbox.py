"""Hộp cát mềm cho nhân viên Kiro: chặn mạng lạ + chặn Bash ghi ra ngoài thư mục được giao.

Không phải sandbox hệ điều hành — là luật đọc lệnh trước khi duyệt (policy_check trong app.py gọi vào đây).
Bắt được: curl/wget/http/nc/ssh/scp/rsync/git clone tới host lạ, WebFetch/WebSearch, redirect `>`/`>>`, tee, cp/mv/mkdir/
touch/ln/install/rsync ghi ra ngoài cwd. KHÔNG bắt được: script tự mở kết nối (python -c, node -e…) — lệnh kiểu đó
vẫn tới tay trưởng nhóm duyệt như thường.

Config (~/.ccdesk/config.json): "worker": {"sandbox": {"enabled": true, "allow_hosts": ["gitlab.example.com", "*.nuget.org"],
"allow_paths": ["~/.nuget/packages"]}}
"""
import os
import re
import shlex
from fnmatch import fnmatch
from pathlib import Path
from urllib.parse import urlsplit

LOCAL_HOSTS = ["localhost", "127.0.0.1", "::1", "0.0.0.0", "*.localhost", "*.test"]
# registry phổ biến: lệnh build/test tự tải package (dotnet restore, npm ci, pip) không bị chặn ở đây, nhưng curl thẳng tới
# các host này cũng coi là an toàn
REGISTRY_HOSTS = ["api.nuget.org", "*.nuget.org", "registry.npmjs.org", "pypi.org", "files.pythonhosted.org",
                  "github.com", "*.githubusercontent.com"]
NET_ALWAYS = {"nc", "ncat", "netcat", "telnet", "ssh", "scp", "sftp", "ftp", "socat"}
NET_URL = {"curl", "wget", "http", "https", "xh", "aria2c"}
WRITE_DEST_LAST = {"cp", "mv", "install", "ln", "rsync"}
WRITE_ALL = {"mkdir", "touch", "truncate"}
SAFE_OUT = ("/dev/null", "/dev/stdout", "/dev/stderr")
TMP_RE = re.compile(r"^(/private)?/(tmp|var/folders)/")
URL_RE = re.compile(r"\b(?:https?|ftp|wss?)://[^\s'\"<>|;&)]+", re.I)
SCP_RE = re.compile(r"^(?:[\w.-]+@)?([\w.-]+\.[a-z]{2,}|\d+\.\d+\.\d+\.\d+):", re.I)


def conf(cfg):
    w = (cfg or {}).get("worker") or {}
    s = w.get("sandbox")
    if s is False:
        return {"enabled": False}
    s = s if isinstance(s, dict) else {}
    return {"enabled": s.get("enabled", True), "allow_hosts": list(s.get("allow_hosts") or []),
            "allow_paths": [str(Path(p).expanduser()) for p in s.get("allow_paths") or []]}


def host_ok(host, allow):
    h = (host or "").lower().strip("[]").rstrip(".")
    return any(fnmatch(h, pat.lower()) for pat in LOCAL_HOSTS + REGISTRY_HOSTS + list(allow or []))


def url_verdict(url, allow):
    try:
        host = urlsplit(url if "://" in url else "https://" + url).hostname or ""
    except ValueError:
        return f"URL không đọc được: {url[:80]}"
    if not host_ok(host, allow):
        return f"mạng lạ: {host} chưa có trong worker.sandbox.allow_hosts"
    return None


def _segments(cmd):
    # tách theo ; && || | & và xuống dòng; $( ) và ` ` coi như lệnh con
    cmd = re.sub(r"\$\(|`|\)", " ; ", cmd)
    return [s for s in re.split(r"&&|\|\||[;|&\n]", cmd) if s.strip()]


def _toks(seg):
    try:
        return shlex.split(seg, posix=True)
    except ValueError:
        return seg.split()


def _inside(path, cwd, allow_paths):
    if path in SAFE_OUT or path.startswith("/dev/fd/"):
        return True
    p = Path(os.path.expanduser(path))
    p = p if p.is_absolute() else Path(cwd) / p
    try:
        rp = p.resolve()
    except (OSError, RuntimeError):
        rp = Path(os.path.normpath(p))
    if TMP_RE.match(str(rp)) or TMP_RE.match(str(p)):
        return True
    for base in allow_paths:
        try:
            rp.relative_to(Path(base).resolve())
            return True
        except ValueError:
            continue
    return False


def bash_verdict(cmd, cwd, cfg):
    """Lý do chặn (str) hoặc None."""
    c = conf(cfg)
    if not c["enabled"]:
        return None
    allow, paths = c["allow_hosts"], [cwd, *c["allow_paths"]]  # paths = vùng được ghi; cwd đổi theo `cd`
    for u in URL_RE.findall(cmd):
        why = url_verdict(u, allow)
        if why:
            return why
    for seg in _segments(cmd):
        # redirect ra file: > x, >> x, 2> x, &> x (bỏ qua >&2, 2>&1)
        for m in re.finditer(r"(?:^|[^<>&\d])\d?(?:&)?>>?\s*([^\s&|;<>]+)", seg):
            dest = m.group(1).strip("'\"")
            if dest.startswith("&"):
                continue
            if not _inside(dest, cwd, paths):
                return f"ghi ra ngoài thư mục làm việc ({dest})"
        toks = _toks(seg)
        while toks and re.fullmatch(r"\w+=.*", toks[0]):
            toks = toks[1:]
        while toks and toks[0] in ("command", "exec", "nohup", "time", "env"):
            toks = toks[1:]
        if not toks:
            continue
        exe, args = os.path.basename(toks[0]), toks[1:]
        if exe == "cd" and args:  # lệnh sau `cd X &&` chạy trong X
            cwd = str(Path(os.path.expanduser(args[0])) if os.path.isabs(os.path.expanduser(args[0])) else Path(cwd) / args[0])
            continue
        plain = [a for a in args if not a.startswith("-")]
        if exe in NET_ALWAYS:
            return f"{exe}: nhân viên không mở kết nối mạng trực tiếp"
        if exe in NET_URL:
            hosts = [a for a in plain if not URL_RE.match(a) and re.match(r"^[\w.-]+\.[a-z]{2,}(:\d+)?(/|$)", a, re.I)]
            for h in hosts:
                why = url_verdict(h, allow)
                if why:
                    return why
        if exe == "git" and plain[:1] and plain[0] in ("clone", "fetch", "pull", "push", "remote", "ls-remote", "submodule"):
            for a in plain[1:]:
                m = SCP_RE.match(a)
                if m and not host_ok(m.group(1), allow):
                    return f"mạng lạ: {m.group(1)} chưa có trong worker.sandbox.allow_hosts"
        if exe in ("rsync", "scp"):
            for a in plain:
                m = SCP_RE.match(a)
                if m:
                    return f"{exe} tới máy khác ({m.group(1)})"
        if exe == "tee":
            dests = plain
        elif exe in WRITE_ALL:
            dests = plain
        elif exe in WRITE_DEST_LAST:
            t = next((a.split("=", 1)[1] for a in args if a.startswith("--target-directory=")), None)
            if t is None and "-t" in args and args.index("-t") + 1 < len(args):
                t = args[args.index("-t") + 1]
            dests = [t] if t else plain[-1:] if len(plain) >= 2 else []
        else:
            continue
        for d in dests:
            if not _inside(d, cwd, paths):
                return f"{exe} ghi ra ngoài thư mục làm việc ({d})"
    return None


def tool_verdict(tool, inp, cfg):
    """WebFetch / WebSearch của nhân viên. None = để duyệt như thường."""
    c = conf(cfg)
    if not c["enabled"]:
        return None
    if tool == "WebFetch":
        return url_verdict(str((inp or {}).get("url") or ""), c["allow_hosts"])
    if tool == "WebSearch":
        return "WebSearch: nhân viên không tra mạng — cần thì trưởng nhóm tra rồi đưa vào task"
    return None
