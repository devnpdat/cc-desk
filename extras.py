"""CC Desk · tính năng "dùng AI thông thái" (30/11/2026), tách khỏi app.py cho dễ đọc / lùi:

1. Ngữ cảnh gọn  — thống kê ngữ cảnh 7 ngày; nhắc mở phiên mới khi phiên dài mà prompt nói tới ticket khác.
2. Theo dõi nền  — watch: chờ lệnh kiểm tra (CI, deploy…) / lượt nhân viên Kiro xong → báo điện thoại + đánh thức đúng phiên.
3. Chờ anh       — gom mọi câu xin quyền của mọi phiên; đếm số lần anh đã cho phép để gợi ý "Luôn cho phép".
4. Giao việc nhanh — 1 câu ("làm PROJ-123 …") → tự chọn thư mục/phiên; hẹn giờ chạy (tối giao, sáng có).
5. Báo cáo tuần  — lỗi tool lặp lại, chỗ anh phải sửa Claude, bài học Kiro → file md, CN 20:00 tự viết + báo.
6. Hôm nay       — /api/today gom hạn mức, đang chạy, chờ duyệt, theo dõi, hẹn giờ, phiên hôm nay, báo cáo.

Dữ liệu: ~/.ccdesk/{watches,queue,approvals,extras-state}.json, ~/.ccdesk/reviews/*.md
"""
import datetime
import glob
import json
import mmap
import os
import re
import secrets
import shlex
import signal
import subprocess
import threading
import time
from collections import Counter
from pathlib import Path

import webpush

A = None  # module app (gán ở init)
DIR = Path.home() / ".ccdesk"
PROJECTS = Path.home() / ".claude" / "projects"
WATCH_FILE, QUEUE_FILE, APPROVE_FILE, STATE_FILE = (DIR / f for f in ("watches.json", "queue.json", "approvals.json", "extras-state.json"))
REVIEW_DIR = DIR / "reviews"
TICKET_RE = re.compile(r"\b[A-Z][A-Z0-9]{1,9}-\d{1,6}\b")  # mã ticket kiểu Jira: PROJ-123
_lock = threading.RLock()
_started = [False]


def init(app):
    global A
    A = app
    if not _started[0] and not os.environ.get("CCDESK_NO_EXTRAS_LOOP"):
        _started[0] = True
        threading.Thread(target=_loop, daemon=True, name="ccd-extras").start()


def _load(p, default):
    try:
        return json.loads(Path(p).read_text())
    except (OSError, ValueError):
        return default


def _save(p, data):
    DIR.mkdir(parents=True, exist_ok=True)
    tmp = Path(str(p) + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1))
    tmp.replace(p)


def push(title, body="", url="/", tag=""):
    """Thông báo điện thoại (Web Push) — không qua Telegram."""
    try:
        return webpush.push_all({"title": title[:120], "body": body[:600], "url": url, "tag": tag or f"ccd-x-{secrets.token_hex(3)}"})
    except Exception:  # noqa: BLE001
        return 0


# ================================================================ 1. ngữ cảnh
_ctx_cache = {"at": 0, "v": None}


def _iter_lines(days):
    cut = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=days)).isoformat()
    since = time.time() - days * 86400
    for f in glob.glob(str(PROJECTS / "*" / "*.jsonl")):
        try:
            if os.path.getmtime(f) < since:
                continue
            fh = open(f, encoding="utf-8", errors="replace")
        except OSError:
            continue
        with fh:
            for line in fh:
                if '"timestamp"' not in line:
                    continue
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                if (d.get("timestamp") or "") >= cut:
                    yield f, d


def _ctx_of(usage):
    u = usage or {}
    return int(u.get("input_tokens") or 0) + int(u.get("cache_read_input_tokens") or 0) + int(u.get("cache_creation_input_tokens") or 0)


def ctx_stats(days=7, force=False):
    """Mỗi lượt gọi model đọc lại bao nhiêu token ngữ cảnh (đắt nhất là lịch sử phiên). Cache 10 phút;
    hết hạn thì trả bản cũ ngay và tính lại ngầm (quét jsonl 7 ngày mất ~2 giây, không bắt màn Hôm nay chờ)."""
    v = _ctx_cache["v"]
    if not force and v and v["days"] == days:
        if time.time() - _ctx_cache["at"] >= 600 and not _ctx_cache.get("busy"):
            _ctx_cache["busy"] = True

            def bg():
                try:
                    _ctx_compute(days)
                finally:
                    _ctx_cache["busy"] = False
            threading.Thread(target=bg, daemon=True).start()
        return v
    return _ctx_compute(days)


def _ctx_compute(days):
    calls, tot, big, compacts = 0, 0, 0, 0
    per = Counter()
    for f, d in _iter_lines(days):
        if d.get("type") == "assistant":
            c = _ctx_of((d.get("message") or {}).get("usage"))
            if c:
                calls += 1
                tot += c
                big += c > 150000
                per[Path(f).parent.name] += c
        elif d.get("type") == "system" and d.get("subtype") == "compact_boundary":
            compacts += 1
    top = [{"project": re.sub(r"^-Users-[^-]+-", "~/", k).replace("-", "/")[-48:], "mtokens": round(v / 1e6, 1)} for k, v in per.most_common(5)]
    lw = int(((A.CFG.get("compact") or {}).get("lead_window") if A else 0) or 200000)
    v = {"days": days, "calls": calls, "avg_k": round(tot / max(calls, 1) / 1000), "total_m": round(tot / 1e6),
         "over150k_pct": round(100 * big / max(calls, 1)), "compacts": compacts, "lead_window_k": lw // 1000, "top": top}
    _ctx_cache.update(at=time.time(), v=v)
    return v


def _session_file(sid):
    if not re.fullmatch(r"[\w-]{8,}", sid or ""):
        return None
    found = list(PROJECTS.glob(f"*/{sid}.jsonl"))
    return found[0] if found else None


def session_ctx(f):
    """Ngữ cảnh hiện tại của phiên = usage của lượt gọi model cuối (đọc đuôi file)."""
    try:
        with open(f, "rb") as fh:
            fh.seek(0, 2)
            fh.seek(max(0, fh.tell() - 400_000))
            tail = fh.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return 0
    for line in reversed(tail):
        if '"usage"' in line and '"assistant"' in line:
            try:
                return _ctx_of((json.loads(line).get("message") or {}).get("usage"))
            except ValueError:
                continue
    return 0


def ticket_hint(sid, prompt, min_ctx=60000):
    """Prompt nhắc ticket chưa từng xuất hiện trong phiên đang dài → gợi ý mở phiên mới (rẻ hơn, không lẫn việc cũ)."""
    keys = sorted({m.group(0).upper() for m in TICKET_RE.finditer(prompt or "")})
    f = _session_file(sid)
    if not keys or not f:
        return ""
    try:
        with open(f, "rb") as fh, mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ) as mm:
            new = [k for k in keys if mm.find(k.encode()) < 0]
    except (OSError, ValueError):
        return ""
    if not new:
        return ""
    ctx = session_ctx(f)
    if ctx < min_ctx:
        return ""
    return (f"💡 {', '.join(new)} chưa có trong phiên này, mà phiên đang mang ~{ctx // 1000}k token ngữ cảnh của việc khác. "
            "Việc mới nên mở phiên mới cùng thư mục (+ Mới): mỗi lượt rẻ hơn và Claude không lẫn chuyện cũ.")


# ================================================================ 2. theo dõi nền (watch)
WATCH_KINDS = ("cmd", "run", "ai")
MAX_WAKES = 12


def watches(active_only=False):
    w = _load(WATCH_FILE, [])
    return [x for x in w if x.get("status") == "active"] if active_only else w


def _upd_watch(wid, **kw):
    with _lock:
        w = watches()
        for x in w:
            if x["id"] == wid:
                x.update(kw)
        _save(WATCH_FILE, w[-60:])


def watch_start(title, kind="cmd", cmd="", run_id="", cwd="", every_s=60, timeout_min=120, match="", fail="",
                wake_run="", wake_session="", then="wake", prompt=""):
    """kind=cmd: chạy lệnh kiểm tra mỗi every_s giây — xong khi exit 0 (và khớp match nếu có), hỏng khi khớp fail.
    kind=run: chờ lượt CC Desk (vd nhân viên Kiro) xong / cần duyệt quyền.
    kind=ai: mỗi every_s (≥120 s) hỏi Claude Haiku một câu dùng MCP (vd trạng thái build Jenkins qua MCP) — xong khi câu trả lời khớp match.
    then=wake: báo điện thoại + đánh thức phiên (wake_session / phiên của wake_run) kèm kết quả; then=notify: chỉ báo."""
    kind = kind if kind in WATCH_KINDS else "cmd"
    if kind == "cmd" and not str(cmd).strip():
        raise RuntimeError("kind=cmd cần cmd (lệnh kiểm tra, exit 0 = xong)")
    if kind == "run" and not (A and A.JOBS.get(run_id or "")):
        raise RuntimeError("kind=run cần run_id của lượt đang chạy")
    if kind == "ai" and not (str(prompt).strip() and str(match).strip()):
        raise RuntimeError("kind=ai cần prompt (câu hỏi cho Haiku) và match (regex câu trả lời khi xong)")
    for rx in (match, fail):
        if rx:
            re.compile(rx)
    sid = wake_session or ""
    if not sid and wake_run and A and A.JOBS.get(wake_run):
        sid = A.JOBS[wake_run].session_id
    job = A.JOBS.get(run_id) if (A and run_id) else None
    w = {"id": secrets.token_hex(3), "title": str(title or cmd or prompt)[:120], "kind": kind, "cmd": str(cmd or ""),
         "prompt": str(prompt or ""), "run_id": run_id or "", "cwd": cwd or (job.cwd if job else "") or str(Path.home()),
         "every_s": max(120 if kind == "ai" else 15, int(every_s or 60)), "until": time.time() + max(1, float(timeout_min or 120)) * 60,
         "match": match or "", "fail": fail or "", "wake_run": wake_run or "", "wake_session": sid, "then": then if then in ("wake", "notify") else "wake",
         "status": "active", "created": time.time(), "next": 0, "checks": 0, "wakes": 0, "seen_asks": [], "last": ""}
    with _lock:
        _save(WATCH_FILE, (watches() + [w])[-60:])
    return {"watch_id": w["id"], "note": "CC Desk tự theo dõi; xong sẽ báo điện thoại" + (" và đánh thức phiên này kèm kết quả. Kết thúc lượt bây giờ được, KHÔNG cần tự chờ/poll." if w["then"] == "wake" and (sid or wake_run) else ".")}


def watch_stop(wid):
    _upd_watch(wid, status="stopped")
    return {"ok": True}


def _run_shell(cmd, cwd, timeout, env=None):
    """Như subprocess.run(shell=True, timeout=…) nhưng quá giờ thì kill cả nhóm tiến trình (kể cả con giữ pipe)."""
    proc = subprocess.Popen(cmd, shell=True, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, env=env, start_new_session=True)
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        out, err = proc.communicate()
        raise subprocess.TimeoutExpired(cmd, timeout, output=out, stderr=err)
    return subprocess.CompletedProcess(cmd, proc.returncode, out, err)


def _run_check(w):
    """→ ("done"|"fail"|"wait", output)"""
    if w["kind"] == "cmd":
        try:
            r = _run_shell(w["cmd"], w["cwd"] if os.path.isdir(w["cwd"]) else None, 90, {**os.environ, "NO_COLOR": "1"})
            out = ((r.stdout or "") + (r.stderr or "")).strip()[-3000:]
        except subprocess.TimeoutExpired:
            return "wait", "(lệnh kiểm tra quá 90 s)"
        if w["fail"] and re.search(w["fail"], out, re.I | re.M):
            return "fail", out
        if r.returncode == 0 and (not w["match"] or re.search(w["match"], out, re.I | re.M)):
            return "done", out
        return "wait", out
    if w["kind"] == "ai":
        exe = A.claude_bin() if A else None
        if not exe:
            return "wait", "không có lệnh claude"
        try:
            r = subprocess.run([exe, "-p", "--model", "haiku", "--output-format", "text", "--permission-mode", "bypassPermissions",
                                w["prompt"] + "\n\nChỉ đọc, không thay đổi gì. Trả lời 1–3 dòng, dòng đầu là trạng thái."],
                               cwd=w["cwd"] if os.path.isdir(w["cwd"]) else None, capture_output=True, text=True, timeout=240,
                               env=A.account_env())
            out = (r.stdout or r.stderr or "").strip()[-2000:]
        except subprocess.TimeoutExpired:
            return "wait", "(Haiku kiểm tra quá 4 phút)"
        if w["fail"] and re.search(w["fail"], out, re.I | re.M):
            return "fail", out
        return ("done" if re.search(w["match"], out, re.I | re.M) else "wait"), out
    # kind=run
    job = A.JOBS.get(w["run_id"])
    if not job:
        return "fail", "Lượt chạy không còn (server khởi động lại hoặc đã quá 30 phút)"
    if job.next_rid and A.JOBS.get(job.next_rid):  # đổi tài khoản giữa chừng → theo lượt mới
        _upd_watch(w["id"], run_id=job.next_rid)
        return "wait", ""
    asks = (A.PENDING.get(job.rid) or {}).get("asks") or {}
    new = [k for k in asks if k not in w.get("seen_asks", [])]
    if new and not job.done:
        _upd_watch(w["id"], seen_asks=(w.get("seen_asks", []) + new)[-50:])
        st = A.task_status(job.rid)
        return "ask", json.dumps(st.get("pending") or [], ensure_ascii=False)[:1500]
    if not job.done or job.verifying:
        return "wait", ""
    st = A.worker_wait(job.rid, 5) if job.source == "worker" else A.task_status(job.rid)
    keep = {k: st.get(k) for k in ("state", "verify", "loop", "changed_files", "error") if st.get(k)}
    tail = (job.last_text or "").strip()
    return ("fail" if (job.result or {}).get("is_error") or keep.get("error") else "done"), \
        json.dumps(keep, ensure_ascii=False)[:1500] + "\n\nBáo cáo cuối:\n" + (("…" + tail[-2500:]) if len(tail) > 2500 else tail)


def _wake(w, status, out):
    """Đánh thức phiên đã nhờ theo dõi: đang chạy → chèn tin; rảnh → chạy tiếp (--resume)."""
    label = {"done": "✅ xong", "fail": "❌ lỗi", "timeout": "⌛ hết giờ chờ", "ask": "🔐 nhân viên cần duyệt quyền"}[status]
    msg = (f"(CC Desk · theo dõi nền) {w['title']}: {label}.\n```\n{out[-3500:]}\n```\n"
           + ("Duyệt bằng answer(code, ...) rồi đặt lại watch_start(kind='run') nếu cần chờ tiếp." if status == "ask"
              else "Làm tiếp bước kế tiếp theo kế hoạch; cần anh quyết thì hỏi ngắn gọn."))
    sid = w.get("wake_session") or ""
    if not sid and w.get("wake_run") and A.JOBS.get(w["wake_run"]):
        sid = A.JOBS[w["wake_run"]].session_id
    if not sid:
        return "không có phiên để đánh thức"
    running = [rid for rid, s in A.ACTIVE.items() if s == sid]
    if running and A.inject_message(running[0], msg):
        return "đã chèn vào lượt đang chạy"
    last = next((j for j in sorted(A.JOBS.values(), key=lambda j: j.started, reverse=True) if j.session_id == sid), None)
    try:
        j = A.start_run({"prompt": msg, "session_id": sid, "cwd": (last.cwd if last else "") or w["cwd"],
                         "mode": (last.mode if last else "") or "acceptEdits", "model": (last.model if last else "") or ""},
                        "worker" if sid in A.WORKER_SESSIONS else "mcp")
        return f"đã chạy tiếp phiên ({j.rid})"
    except RuntimeError as ex:
        return f"chưa đánh thức được: {ex}"


def _tick_watches():
    now = time.time()
    for w in watches(active_only=True):
        if now < w.get("next", 0):
            continue
        if now > w["until"]:
            status, out = "timeout", w.get("last") or ""
        else:
            try:
                status, out = _run_check(w)
            except Exception as ex:  # noqa: BLE001
                status, out = "wait", f"lỗi kiểm tra: {ex}"
        nxt = now + (3 if w["kind"] == "run" else w["every_s"])
        if status == "wait":
            _upd_watch(w["id"], next=nxt, checks=w["checks"] + 1, last=out[-600:])
            continue
        push(f"{'✅' if status == 'done' else '🔐' if status == 'ask' else '⚠'} {w['title']}",
             (out or "").strip().splitlines()[-1][:300] if out else status, "/?today=1", f"ccd-w-{w['id']}")
        woke = _wake(w, status, out) if w["then"] == "wake" else ""
        wakes = w.get("wakes", 0) + bool(woke)
        keep = status == "ask" and wakes < MAX_WAKES
        _upd_watch(w["id"], status="active" if keep else status, next=nxt, last=out[-600:], ended=None if keep else now,
                   woke=woke, wakes=wakes)


# ================================================================ 3. chờ anh duyệt
def record_decision(req, decision):
    """Đếm số lần anh cho phép / từ chối từng loại lệnh → gợi ý Luôn cho phép."""
    k = approval_key(req)
    with _lock:
        d = _load(APPROVE_FILE, {})
        e = d.setdefault(k, {"allow": 0, "deny": 0})
        e["deny" if decision == "deny" else "allow"] += 1
        e["at"] = time.time()
        _save(APPROVE_FILE, d)


def approval_key(req):
    name = req.get("tool_name") or "tool"
    inp = req.get("input") or {}
    if name == "Bash":
        words = [w for w in shlex.split(str(inp.get("command") or ""), posix=True)[:3] if not w.startswith("-")] if inp.get("command") else []
        return "Bash(" + " ".join(words[:2]) + ")"
    return name


def pending_asks():
    out = []
    d = _load(APPROVE_FILE, {})
    for rid, io in list(A.PENDING.items()):
        job = A.JOBS.get(rid)
        if not job or job.done:
            continue
        for req_id, req in list((io.get("asks") or {}).items()):
            name, s = A.ask_summary(req)
            e = d.get(approval_key(req)) or {}
            out.append({"run_id": rid, "request_id": req_id, "code": job.ask_codes.get(req_id, ""), "tool": name, "summary": s,
                        "project": job.project(), "session_id": job.session_id, "source": job.source,
                        "key": approval_key(req), "allowed_before": e.get("allow", 0), "denied_before": e.get("deny", 0),
                        "suggest_always": e.get("allow", 0) >= 3 and not e.get("deny"),
                        "has_rules": bool([x for x in (req.get("permission_suggestions") or []) if x.get("type") == "addRules"])})
    return out


# ================================================================ 4. giao việc nhanh + hẹn giờ
def _topics():
    return (_load(DIR / "keep-sessions.json", {}) or {}).get("topics") or {}


BIG_CTX = 100000  # phiên dài hơn mức này thì giao việc nhanh mở phiên mới (đỡ đọc lại cả lịch sử mỗi lượt)


def resolve_task(text):
    """1 câu → {prompt, cwd, session_id, why}. Ưu tiên: chủ đề ghim → phiên gần nhất có ticket → thư mục tasks_dir / home."""
    t = (text or "").strip()
    if not t:
        raise RuntimeError("Nhập việc cần làm")
    low = t.lower()
    tk = [m.group(0).upper() for m in TICKET_RE.finditer(t)]
    prompt = t
    if tk and re.match(r"^(làm|lam|làm task|implement|bắt đầu)\b", low) and not t.startswith("/"):
        skill = ((A.CFG.get("quick") or {}).get("ticket_skill") or "").strip()  # vd "/feature-workflow"
        if skill:
            prompt = f"{skill} {t}"
    for name, tp in _topics().items():
        if re.search(rf"(?<![\w-]){re.escape(name.lower())}(?![\w-])", low) and tp.get("key"):
            sid = tp.get("sid") or ""
            f = _session_file(sid)
            ctx = session_ctx(f) if f else 0
            why = ("phiên đang bận" if sid in A.ACTIVE.values() else
                   f"phiên ghim đã ~{ctx // 1000}k token" if ctx > BIG_CTX else
                   "ticket mới" if tk and ticket_hint(sid, t) else "")
            return {"prompt": prompt, "cwd": tp["key"], "session_id": "" if why else sid,
                    "why": f"chủ đề ghim “{name}”" + (f" · {why} → phiên mới cùng thư mục" if why else "")}
    if tk:
        hits = [s for s in A.search_sessions(tk[0], 10) if s.get("cwd") and os.path.isdir(s["cwd"])]
        if hits:
            s = max(hits, key=lambda s: s.get("mtime") or 0)
            busy = s["id"] in A.ACTIVE.values()
            return {"prompt": prompt, "cwd": s["cwd"], "session_id": "" if busy else s["id"],
                    "why": f"phiên gần nhất có {tk[0]}: {s.get('title', '')[:60]}"}
        base = Path(os.path.expanduser((A.CFG.get("quick") or {}).get("tasks_dir") or "~"))
        return {"prompt": prompt + "\n\n(CC Desk: chưa biết repo — tự tìm repo đúng cho ticket này trong thư mục hiện tại rồi làm trong đúng repo đó.)",
                "cwd": str(base if base.is_dir() else Path.home()), "session_id": "", "why": "ticket mới → tự tìm repo"}
    return {"prompt": prompt, "cwd": str(Path.home()), "session_id": "", "why": "việc chung → thư mục home"}


def _parse_at(at):
    """'22:30' (hôm nay, qua rồi thì mai) | 'mai 7:00' | epoch → epoch."""
    if not at:
        return 0
    if isinstance(at, (int, float)):
        return float(at)
    s = str(at).strip().lower()
    m = re.search(r"(\d{1,2})[:h](\d{2})?", s)
    if not m:
        raise RuntimeError("Giờ hẹn dạng HH:MM, vd 22:30 hoặc 'mai 7:00'")
    now = datetime.datetime.now()
    t = now.replace(hour=int(m.group(1)), minute=int(m.group(2) or 0), second=0, microsecond=0)
    if "mai" in s or t <= now:
        t += datetime.timedelta(days=1)
    return t.timestamp()


def quick_task(text, mode="acceptEdits", at="", model=""):
    r = resolve_task(text)
    when = _parse_at(at)
    mode = mode if mode in ("acceptEdits", "default", "plan", "bypassPermissions") else "acceptEdits"
    if when and when > time.time() + 30:
        item = {"id": secrets.token_hex(3), "text": text, **r, "mode": mode, "model": model or "", "at": when, "status": "queued",
                "created": time.time()}
        with _lock:
            _save(QUEUE_FILE, (_load(QUEUE_FILE, []) + [item])[-50:])
        return {"queued": True, "id": item["id"], "at": when, **r}
    job = A.start_run({"prompt": r["prompt"], "cwd": r["cwd"], "session_id": r["session_id"], "mode": mode, "model": model or ""}, "mcp")
    return {"queued": False, "run_id": job.rid, "session_id": A.wait_session(job, 10), **r}


def queue_cancel(qid):
    with _lock:
        q = _load(QUEUE_FILE, [])
        for x in q:
            if x["id"] == qid and x["status"] == "queued":
                x["status"] = "cancelled"
        _save(QUEUE_FILE, q)
    return {"ok": True}


def _tick_queue():
    now = time.time()
    with _lock:
        q = _load(QUEUE_FILE, [])
        due = [x for x in q if x["status"] == "queued" and x["at"] <= now]
        for x in due:
            x["status"] = "starting"
        if due:
            _save(QUEUE_FILE, q)
    for x in due:
        sid = x.get("session_id") or ""
        if sid and sid in A.ACTIVE.values():
            sid = ""  # phiên đang bận → mở phiên mới cùng thư mục
        try:
            job = A.start_run({"prompt": x["prompt"], "cwd": x["cwd"], "session_id": sid, "mode": x["mode"], "model": x.get("model") or ""}, "mcp")
            st, rid = "started", job.rid
            push(f"▶ Bắt đầu việc hẹn giờ", x["text"][:200], "/?today=1", f"ccd-q-{x['id']}")
        except RuntimeError as ex:
            st, rid = "error", str(ex)[:200]
            push("⚠ Việc hẹn giờ không chạy được", f"{x['text'][:120]}: {ex}", "/?today=1")
        with _lock:
            q = _load(QUEUE_FILE, [])
            for y in q:
                if y["id"] == x["id"]:
                    y.update(status=st, run=rid, started=time.time())
            _save(QUEUE_FILE, q)


# ================================================================ 5. báo cáo tuần (tự học)
CORRECTION_RE = re.compile(r"(^|\s)(sai rồi|sai|không phải|nhầm|đã bảo|đã nói|đừng|chưa đúng|sao lại|lại nữa|làm lại|không đúng|bị lỗi)(\s|$|[,.!?])", re.I)


def _norm_err(s):
    s = re.sub(r"/[\w./-]+", "<path>", s)
    s = re.sub(r"\b[0-9a-f]{7,}\b|\d+", "#", s)
    return re.sub(r"\s+", " ", s).strip()[:110]


def weekly_review(days=7, write=True):
    errs, corrections, denies = Counter(), [], Counter()
    tools, prompts, sessions = Counter(), 0, set()
    pending_tool = {}
    for f, d in _iter_lines(days):
        m = d.get("message") or {}
        sessions.add(f)
        if d.get("type") == "assistant":
            for c in m.get("content") or []:
                if isinstance(c, dict) and c.get("type") == "tool_use":
                    tools[c.get("name")] += 1
                    nm = c.get("name")
                    if nm == "Bash":
                        w = str((c.get("input") or {}).get("command") or "").split()
                        nm = f"Bash({' '.join(w[:2])[:40]})"
                    pending_tool[c.get("id")] = nm
        elif d.get("type") == "user":
            content = m.get("content")
            if isinstance(content, str) and not d.get("isMeta") and not content.startswith(("<", "(CC Desk")):
                prompts += 1
                if CORRECTION_RE.search(content[:300]) and len(content) < 600:
                    corrections.append((d.get("timestamp", "")[:16].replace("T", " "), Path(f).parent.name[-30:], content.strip()[:220]))
            for c in content if isinstance(content, list) else []:
                if isinstance(c, dict) and c.get("type") == "tool_result" and c.get("is_error"):
                    txt = c.get("content")
                    txt = " ".join(x.get("text", "") for x in txt if isinstance(x, dict)) if isinstance(txt, list) else str(txt or "")
                    name = pending_tool.get(c.get("tool_use_id"), "?")
                    if "rejected" in txt.lower() or "denied" in txt.lower() or "từ chối" in txt.lower():
                        denies[name] += 1
                    else:
                        ls = [l for l in txt.splitlines() if l.strip() and not l.startswith("Exit code")]
                        errs[(name, _norm_err(ls[0] if ls else txt))] += 1
    lessons = []
    for p in sorted((DIR / "lessons").glob("*.md")):
        lines = [l.strip() for l in p.read_text(errors="replace").splitlines() if l.strip().startswith(("-", "*"))]
        if lines:
            lessons.append((p.stem, lines[-5:]))
    cs = ctx_stats(days, force=True)
    today = time.strftime("%Y-%m-%d")
    md = [f"# Báo cáo tuần CC Desk · {today}", "",
          f"{days} ngày: {len(sessions)} phiên · {prompts} lần anh nhắn · {sum(tools.values())} lần gọi tool · "
          f"{sum(errs.values())} lỗi tool · {sum(denies.values())} lần bị từ chối quyền · {cs['compacts']} lần nén ngữ cảnh.",
          f"Ngữ cảnh trung bình {cs['avg_k']}k token/lượt (nén ở {cs['lead_window_k']}k), {cs['over150k_pct']}% lượt trên 150k.", "",
          "## Lỗi tool lặp lại (≥2 lần) — nên sửa tận gốc", ""]
    rep = [(k, v) for k, v in errs.most_common(25) if v >= 2]
    md += [f"- **{v}×** `{k[0]}` — {k[1] or '(không có nội dung)'}" for k, v in rep] or ["- (không có)"]
    md += ["", "## Chỗ anh phải sửa / nhắc lại Claude", ""]
    md += [f"- {t} · {s} — “{c}”" for t, s, c in corrections[-25:]] or ["- (không thấy)"]
    md += ["", "## Bị từ chối quyền theo tool", ""] + ([f"- {k}: {v}" for k, v in denies.most_common(10)] or ["- (không có)"])
    ap = _load(APPROVE_FILE, {})
    hot = sorted(((k, e) for k, e in ap.items() if e.get("allow", 0) >= 3 and not e.get("deny")), key=lambda x: -x[1]["allow"])[:15]
    md += ["", "## Hay được anh cho phép (ứng viên “Luôn cho phép”)", ""] + ([f"- `{k}`: {e['allow']} lần" for k, e in hot] or ["- (chưa đủ dữ liệu)"])
    md += ["", "## Bài học nhân viên Kiro gần đây", ""]
    for name, ls in lessons:
        md += [f"- **{name}**"] + [f"  {l}" for l in ls]
    if not lessons:
        md.append("- (không có)")
    md += ["", "## Tool dùng nhiều nhất", ""] + [f"- {k}: {v}" for k, v in tools.most_common(12)]
    md += ["", "---", "Bấm **Nhờ Claude đề xuất** trên màn Hôm nay để Claude đọc báo cáo này và đề xuất sửa skill / CLAUDE.md / memory (chỉ đề xuất, anh duyệt mới sửa)."]
    text = "\n".join(md) + "\n"
    path = REVIEW_DIR / f"{today}.md"
    if write:
        REVIEW_DIR.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    return {"path": str(path), "errors": sum(errs.values()), "repeated": len(rep), "corrections": len(corrections), "text": text}


def latest_review():
    fs = sorted(REVIEW_DIR.glob("*.md")) if REVIEW_DIR.is_dir() else []
    return str(fs[-1]) if fs else ""


REVIEW_PROMPT = ("Đọc báo cáo tuần CC Desk ở {path}. Với mỗi lỗi lặp lại / chỗ anh phải sửa Claude: tìm nguyên nhân gốc "
                 "(skill thiếu bước, CLAUDE.md thiếu quy tắc, memory sai/cũ, lệnh hay sai cú pháp) và ĐỀ XUẤT sửa cụ thể "
                 "(file nào, thêm/sửa dòng nào, dạng diff ngắn). Chỉ đề xuất — KHÔNG tự sửa file nào. Ưu tiên 5 thay đổi lợi nhất. "
                 "Ghi đề xuất vào {out} rồi tóm tắt ngắn cho anh.")


def review_ask():
    p = latest_review() or weekly_review()["path"]
    out = p.replace(".md", "-de-xuat.md")
    job = A.start_run({"prompt": REVIEW_PROMPT.format(path=p, out=out), "cwd": str(Path.home()), "mode": "acceptEdits"}, "mcp")
    return {"run_id": job.rid, "session_id": A.wait_session(job, 10), "path": p, "out": out}


def _tick_review():
    now = datetime.datetime.now()
    st = _load(STATE_FILE, {})
    week = now.strftime("%G-W%V")
    if now.weekday() == 6 and now.hour >= 20 and st.get("review_week") != week:
        st["review_week"] = week
        _save(STATE_FILE, st)
        r = weekly_review()
        push("📊 Báo cáo tuần CC Desk", f"{r['repeated']} lỗi lặp lại · {r['corrections']} lần anh phải sửa Claude. Mở Hôm nay để xem / nhờ đề xuất.",
             "/?today=1", "ccd-review")


# ================================================================ 6. hôm nay
def today():
    start = datetime.datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    runs = []
    for j in list(A.JOBS.values()):
        if not j.done or (j.ended or 0) > time.time() - 3600:
            runs.append({"run_id": j.rid, "session_id": j.session_id, "project": j.project(), "source": j.source, "running": not j.done,
                         "started": j.started, "ended": j.ended, "prompt": (j.prompt or "")[:120],
                         "error": bool((j.result or {}).get("is_error")), "switched": bool(j.next_rid), "asks": len((A.PENDING.get(j.rid) or {}).get("asks") or {})})
    runs.sort(key=lambda r: (not r["running"], -(r["started"] or 0)))
    sess = [{"id": s["id"], "title": s["title"], "cwd": s["cwd"], "mtime": s["mtime"]} for s in A.list_sessions() if s["mtime"] >= start][:10]
    q = [x for x in _load(QUEUE_FILE, []) if x["status"] == "queued" or (x.get("started") or 0) > time.time() - 86400]
    w = [x for x in watches() if x["status"] == "active" or (x.get("ended") or 0) > time.time() - 86400]
    nm = ""
    try:
        nm = (DIR / "viec-ngay-mai.log").read_text(errors="replace").strip().splitlines()[-1][:400]
    except (OSError, IndexError):
        pass
    try:
        usage = A.get_usage()
        win = {k: {"used": v.get("used"), "resetsAt": v.get("resetsAt")} for k, v in (usage.get("windows") or {}).items()}
    except Exception:  # noqa: BLE001
        win = {}
    return {"now": time.time(), "asks": pending_asks(), "runs": runs[:12], "watches": w[-12:], "queue": q[-12:], "sessions": sess,
            "usage": win, "ctx": ctx_stats(), "review": latest_review(), "tomorrow": nm}


# ================================================================ vòng nền
def _loop():
    time.sleep(5)
    try:  # làm nóng cache số liệu ngữ cảnh cho màn Hôm nay
        ctx_stats()
    except Exception:  # noqa: BLE001
        pass
    n = 0
    while True:
        for f in (_tick_watches, _tick_queue) + ((_tick_review,) if n % 60 == 0 else ()):
            try:
                f()
            except Exception as ex:  # noqa: BLE001
                try:
                    with open(DIR / "extras.log", "a") as fh:
                        fh.write(time.strftime("%F %T ") + f"{f.__name__}: {ex!r}\n")
                except OSError:
                    pass
        n += 1
        time.sleep(3)
