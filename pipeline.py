"""Dây chuyền (pipeline) cho CC Desk: các bước nối nhau, có cổng duyệt qua Telegram / web.

Định nghĩa: ~/.ccdesk/pipelines/<tên>.json (lần đầu tự tạo dev.json). Trạng thái: ~/.ccdesk/pipeline-runs/<id>.json.
Mỗi bước (stage):
  id, title          tên bước
  agent              lead (Claude của anh) | worker (nhân viên Kiro) | script (lệnh shell)
  prompt / revise    mẫu prompt; revise dùng khi làm lại theo góp ý ({feedback}). Biến: {ticket} {task}… (vars), {cwd},
                     {feedback}, {out.<id bước>} (đoạn cuối kết quả bước đó)
  cmd                lệnh shell (agent=script)
  session            khoá phiên: các bước cùng khoá dùng chung 1 phiên claude (mặc định "lead" / "worker")
  mode, model, role, verify   như start_task / worker_start
  skip_unless        tên biến: rỗng thì bỏ qua bước
  gate               true = xong bước thì dừng chờ anh duyệt (ok = đi tiếp, no <góp ý> = làm lại, no = dừng)
  gate_note          dòng mô tả cổng
  fail_if + on_fail  regex trên kết quả; khớp thì quay về bước on_fail.goto (kèm kết quả làm {feedback}), tối đa on_fail.max vòng,
                     quá số vòng thì dừng ở cổng hỏi anh
  each_task          đường dẫn tasks.md (theo cwd, có biến): bước chạy LẶP, mỗi dòng `- [ ] T<n> (vai): tiêu đề` (+ dòng thụt lề
                     bên dưới = chi tiết) là 1 phiên RIÊNG, ngắn; vai trong ngoặc (tester/coder/…) ghi đè role. Xong việc nào engine
                     đánh `[x]` việc đó; hết việc thì sang bước sau. Biến thêm: {task_id} {task_title} {task_body}
  deny_goto          anh trả lời "no <góp ý>" ở cổng của bước này thì làm lại bước nào (mặc định chính nó)
Cấp dây chuyền: "cwd" = thư mục mặc định khi không truyền; var có "multiline": true → ô nhập nhiều dòng trên web.
Engine không biết gì về claude: app.py truyền vào `host` có run_lead / run_worker / stop_job / notify / new_code / drop_code.
"""
import json
import os
import re
import secrets
import shlex
import signal
import subprocess
import threading
import time
from pathlib import Path

DEFS_DIR = Path.home() / ".ccdesk" / "pipelines"
RUNS_DIR = Path.home() / ".ccdesk" / "pipeline-runs"
TAIL = 6000
VAR_RE = re.compile(r"\{([a-z_][\w.]*)\}")
TASK_RE = re.compile(r"^(\s*)- \[([ xX])\] (T\d+)\b\s*(?:\(([\w-]+)\))?\s*[:.\-–]?\s*(.*)$")
ROLES = {"coder", "tester", "reviewer", "build-fixer", "cleaner"}
MAX_TASKS = 40


def read_tasks(path):
    """Đọc checklist tasks.md → [{id, done, role, title, body}]. body = dòng việc + các dòng thụt lề sâu hơn ngay sau nó."""
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    out, cur, ind = [], None, 0
    for ln in lines:
        m = TASK_RE.match(ln)
        if m:
            ind = len(m.group(1))
            cur = {"id": m.group(3), "done": m.group(2) != " ", "role": (m.group(4) or "").lower(),
                   "title": m.group(5).strip(), "body": [ln.strip()]}
            out.append(cur)
        elif cur and ln.strip() and (len(ln) - len(ln.lstrip())) > ind:
            cur["body"].append(ln.rstrip())
        elif cur and (not ln.strip() or ln.lstrip().startswith("#") or (len(ln) - len(ln.lstrip())) <= ind):
            cur = None if ln.strip() else cur
    for t in out:
        t["body"] = "\n".join(t["body"])
    return out


def mark_task(path, tid):
    """Đánh dấu `- [ ] <tid>` thành `- [x] <tid>` (ghi atomic). Trả True nếu có đổi."""
    p = Path(path)
    try:
        text = p.read_text(encoding="utf-8")
    except OSError:
        return False
    new, n = re.subn(r"(?m)^(\s*- )\[ \]( %s\b)" % re.escape(tid), r"\1[x]\2", text, count=1)
    if n:
        tmp = p.with_name(p.name + ".tmp")
        tmp.write_text(new, encoding="utf-8")
        os.replace(tmp, p)
    return bool(n)


def run_shell(cmd, cwd=None, timeout=600):
    """Chạy lệnh shell trong nhóm tiến trình riêng. Quá giờ thì kill cả nhóm (kể cả tiến trình con giữ pipe)
    rồi ném subprocess.TimeoutExpired như subprocess.run."""
    proc = subprocess.Popen(cmd, shell=True, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, start_new_session=True)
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

DEV = {
    "name": "dev",
    "title": "Plan → Code → Review → MR",
    "desc": "Claude lập plan → ⛩ anh duyệt → Kiro code + tự test → Claude review độc lập (lỗi thì trả Kiro sửa, tối đa 3 vòng) "
            "→ ⛩ anh duyệt MR → Claude commit + push + tạo MR, soạn sẵn tin nhờ review (anh tự gửi).",
    "vars": [{"name": "ticket", "label": "Mã ticket", "required": True},
             {"name": "task", "label": "Mô tả / link (tuỳ chọn)"},
             {"name": "branch", "label": "Nhánh làm việc (tuỳ chọn, chưa có thì tạo)"}],
    "stages": [
        {"id": "branch", "title": "Nhánh", "agent": "script", "skip_unless": "branch",
         "cmd": "git switch {branch} 2>/dev/null || git switch -c {branch}"},
        {"id": "plan", "title": "Plan", "agent": "lead", "session": "lead", "mode": "acceptEdits", "gate": True,
         "gate_note": "Cổng duyệt plan",
         "prompt": "Dây chuyền dev · bước PLAN cho ticket {ticket}.\n{task}\n\n"
                   "Ticket dạng mã Jira (PROJ-123) và có MCP Jira thì đọc ticket qua MCP (CHỈ ĐỌC); mô tả ở trên đã đủ hoặc ticket không phải Jira thì KHÔNG tra Jira. Đọc code liên quan, viết plan vào docs/plans/{ticket}.md: mục tiêu, AC, "
                   "file sẽ sửa, cách làm, test sẽ viết, rủi ro, câu hỏi mở. KHÔNG sửa code, không commit ở bước này.\n"
                   "Câu trả lời cuối: tóm tắt plan ≤ 15 dòng + câu hỏi cần anh quyết (nếu có)."},
        {"id": "code", "title": "Code", "agent": "worker", "role": "coder", "session": "worker",
         "fail_if": r"VERIFY: FAIL", "on_fail": {"goto": "code", "max": 2},
         "prompt": "Làm theo plan đã duyệt ở docs/plans/{ticket}.md (đọc kỹ file đó trước). Có test trong plan thì viết test trước. "
                   "Không commit, không push. Xong báo: file đã sửa, lệnh test đã chạy + kết quả.",
         "revise": "Sửa theo góp ý sau:\n{feedback}\n\nKhông commit. Xong báo lại file đã sửa + kết quả test."},
        {"id": "review", "title": "Review độc lập", "agent": "lead", "session": "review", "mode": "acceptEdits", "gate": True,
         "gate_note": "Cổng MR — duyệt thì em commit + push + tạo MR", "deny_goto": "code",
         "fail_if": r"VERDICT:\s*FAIL", "on_fail": {"goto": "code", "max": 3},
         "prompt": "Dây chuyền dev · bước REVIEW độc lập cho {ticket}. Review thay đổi CHƯA commit (git diff, git status) đối chiếu "
                   "docs/plans/{ticket}.md; repo có skill review riêng thì chạy theo skill đó. KHÔNG tự sửa code.\n"
                   "Dòng cuối bắt buộc: `VERDICT: PASS` nếu 0 🔴 0 🟡, ngược lại `VERDICT: FAIL` và liệt kê từng lỗi "
                   "(file:dòng, sai gì, sửa thế nào) để nhân viên sửa.",
         "revise": "Nhân viên đã sửa xong vòng mới. Review lại toàn bộ thay đổi chưa commit, cùng quy tắc như trên. "
                   "Dòng cuối bắt buộc `VERDICT: PASS` hoặc `VERDICT: FAIL` + danh sách lỗi."},
        {"id": "mr", "title": "Commit · push · MR", "agent": "lead", "session": "review", "mode": "acceptEdits",
         "prompt": "Anh đã duyệt cổng MR cho {ticket}. Commit thay đổi (message theo quy ước repo, có mã {ticket}), push nhánh hiện tại, "
                   "tạo MR tới nhánh ci theo cách repo đang dùng. KHÔNG gửi tin nhắn cho ai.\n"
                   "Cuối cùng in: link MR + tin nhờ review soạn sẵn (theo mẫu trong CLAUDE.md nếu có) để anh tự gửi."},
    ],
}


def now():
    return time.time()


class Engine:
    def __init__(self, host, defs_dir=DEFS_DIR, runs_dir=RUNS_DIR):
        self.host, self.defs_dir, self.runs_dir = host, Path(defs_dir), Path(runs_dir)
        self.runs, self.lock, self.threads = {}, threading.RLock(), {}

    # ---- định nghĩa
    def defs(self):
        self.defs_dir.mkdir(parents=True, exist_ok=True)
        if not any(self.defs_dir.glob("*.json")):
            (self.defs_dir / "dev.json").write_text(json.dumps(DEV, ensure_ascii=False, indent=1), "utf-8")
        out = {}
        for f in sorted(self.defs_dir.glob("*.json")):
            try:
                d = json.loads(f.read_text("utf-8"))
            except (OSError, ValueError) as ex:
                out[f.stem] = {"name": f.stem, "error": f"JSON lỗi: {ex}", "stages": []}
                continue
            d.setdefault("name", f.stem)
            out[d["name"]] = d
        return out

    def get_def(self, name):
        d = self.defs().get(str(name or "").strip())
        if not d:
            raise RuntimeError(f"Không có dây chuyền '{name}'. Có: {', '.join(self.defs())}")
        if d.get("error"):
            raise RuntimeError(d["error"])
        return d

    # ---- lưu / nạp
    def save(self, run):
        run["updated"] = now()
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        tmp = self.runs_dir / f".{run['id']}.tmp"
        tmp.write_text(json.dumps(run, ensure_ascii=False, indent=1), "utf-8")
        tmp.replace(self.runs_dir / f"{run['id']}.json")

    def load(self):
        """Khởi động server: bước đang chạy dở → interrupted (ok = chạy lại bước, no = dừng); cổng đang chờ giữ nguyên mã."""
        if not self.runs_dir.is_dir():
            return
        for f in self.runs_dir.glob("*.json"):
            try:
                run = json.loads(f.read_text("utf-8"))
            except (OSError, ValueError):
                continue
            self.runs[run["id"]] = run
            if run["state"] == "running":
                st = run["stages"][run["idx"]]
                st["state"] = "failed"
                st["error"] = "CC Desk khởi động lại giữa chừng"
                run["state"] = "interrupted"
                self.log(run, f"⚠ {st['title']}: CC Desk khởi động lại giữa chừng — ok để chạy lại bước, no để dừng")
            if run["state"] in ("waiting_gate", "failed", "interrupted"):
                run["code"] = self.host.new_code("gate", preferred=run.get("code"), pipe=run["id"])
            self.save(run)

    def log(self, run, text):
        run.setdefault("timeline", []).append({"at": now(), "text": text})
        del run["timeline"][:-200]

    # ---- bắt đầu
    def start(self, name, cwd, vars=None):
        d = self.get_def(name)
        vars = {k: str(v) for k, v in (vars or {}).items() if v is not None}
        for v in d.get("vars") or []:
            if v.get("required") and not vars.get(v["name"], "").strip():
                raise RuntimeError(f"Thiếu {v.get('label') or v['name']}")
        cwd = str(cwd or "").strip() or d.get("cwd") or ""
        if not cwd or not Path(str(cwd)).expanduser().is_dir():
            raise RuntimeError(f"Thư mục không tồn tại: {cwd}")
        rid = time.strftime("%m%d-%H%M") + "-" + secrets.token_hex(2)
        label = vars.get("ticket") or vars.get("title") or next(iter(vars.values()), "") or d["name"]
        run = {"id": rid, "pipeline": d["name"], "title": d.get("title") or d["name"], "label": label,
               "cwd": str(Path(str(cwd)).expanduser()), "vars": vars, "def": d, "state": "running", "idx": 0,
               "sessions": {}, "outputs": {}, "rounds": {}, "cost_usd": 0.0, "created": now(), "code": "",
               "stages": [{"id": s["id"], "title": s.get("title") or s["id"], "agent": s.get("agent") or "lead",
                           "gate": bool(s.get("gate")), "state": "pending", "attempts": 0} for s in d["stages"]]}
        with self.lock:
            self.runs[rid] = run
            self.log(run, f"▶ Bắt đầu {run['title']} · {label}")
            self.save(run)
        self._spawn(run)
        return self.public(run)

    def _spawn(self, run):
        t = threading.Thread(target=self._drive, args=(run,), daemon=True)
        self.threads[run["id"]] = t
        t.start()

    # ---- chạy
    def render(self, tpl, run, feedback="", shell=False):
        """shell=True: mọi giá trị biến được shlex.quote (chống chèn lệnh); prompt cho AI giữ nguyên văn."""
        ctx = {**run["vars"], "cwd": run["cwd"], "feedback": feedback}
        ctx.update({f"out.{k}": v for k, v in run["outputs"].items()})
        t = run.get("cur_task")
        if t:
            ctx.update(task_id=t["id"], task_title=t["title"], task_body=t["body"])

        def sub(m):
            k = m.group(1)
            if k not in ctx:
                return m.group(0)
            v = str(ctx[k])
            return shlex.quote(v) if shell else v
        return VAR_RE.sub(sub, tpl or "")

    def _drive(self, run):
        d = run["def"]
        while run["state"] == "running" and run["idx"] < len(d["stages"]):
            i = run["idx"]
            spec, st = d["stages"][i], run["stages"][i]
            skip = spec.get("skip_unless")
            if skip and not run["vars"].get(skip, "").strip():
                st["state"] = "skipped"
                run["idx"] += 1
                self.save(run)
                continue
            if spec.get("each_task"):
                t, err = self._next_task(run, spec, st)
                if err:
                    st["state"] = "failed"
                    st["error"] = err
                    self._hold(run, "failed", f"❌ {st['title']}: {err}", "Chạy lại bước: ok {c} · dừng: no {c}")
                    return
                if not t:
                    run.pop("cur_task", None)
                    st["state"] = "done"
                    self.log(run, f"✓ {st['title']} · {len(st.get('tasks_done') or [])} việc")
                    run["idx"] += 1
                    self.save(run)
                    continue
                if (run.get("cur_task") or {}).get("id") != t["id"]:
                    st["attempts"] = 0
                    run["rounds"].pop(spec["id"], None)
                run["cur_task"] = t
                st["task"] = f"{t['id']} {t['title']}"[:160]
            feedback = st.pop("feedback", "")
            st.update(state="running", started=now(), attempts=st.get("attempts", 0) + 1)
            st.pop("error", None)
            self.log(run, f"… {st['title']}" + (f" (lần {st['attempts']})" if st["attempts"] > 1 else ""))
            self.save(run)
            try:
                res = self._exec(run, spec, st, feedback)
            except Exception as ex:  # noqa: BLE001
                res = {"ok": False, "error": str(ex), "text": ""}
            if run["state"] == "stopped":
                st["state"] = "stopped"
                self.save(run)
                return
            st["ended"] = now()
            st["output"] = (res.get("text") or "")[-TAIL:]
            run["outputs"][spec["id"]] = st["output"]
            run["cost_usd"] = round(run["cost_usd"] + float(res.get("cost_usd") or 0), 4)
            st["cost_usd"] = round(st.get("cost_usd", 0) + float(res.get("cost_usd") or 0), 4)
            if not res.get("ok"):
                st["state"] = "failed"
                st["error"] = (res.get("error") or "lỗi không rõ")[-1500:]
                self._hold(run, "failed", f"❌ {st['title']} lỗi: {st['error'][-300:]}",
                           "Chạy lại bước: ok {c} · dừng: no {c}")
                return
            pat = spec.get("fail_if")
            if pat and re.search(pat, st["output"]):
                of = spec.get("on_fail") or {}
                n = run["rounds"][spec["id"]] = run["rounds"].get(spec["id"], 0) + 1
                if of.get("goto") and n <= int(of.get("max") or 1):
                    j = self.index_of(run, of["goto"])
                    run["stages"][j]["feedback"] = st["output"]
                    st["state"] = "rework"
                    self.log(run, f"↩ {st['title']}: chưa đạt (vòng {n}/{of.get('max') or 1}) → {run['stages'][j]['title']}")
                    run["idx"] = j
                    self.save(run)
                    continue
                st["state"] = "gate"
                self._hold(run, "waiting_gate", f"⚠ {st['title']}: vẫn chưa đạt sau {n - 1} vòng tự sửa",
                           "Đi tiếp: ok {c} · sửa tiếp: no {c} <góp ý> · dừng: no {c}")
                return
            if spec.get("gate"):
                st["state"] = "gate"
                self._hold(run, "waiting_gate", f"⛩ {spec.get('gate_note') or st['title'] + ' xong — chờ duyệt'}",
                           "Duyệt: ok {c} · sửa: no {c} <góp ý> · dừng: no {c}")
                return
            if spec.get("each_task") and run.get("cur_task"):
                self._task_done(run, spec, st)
                self.save(run)
                continue
            st["state"] = "done"
            self.log(run, f"✓ {st['title']}")
            run["idx"] += 1
            self.save(run)
        if run["state"] == "running":
            run["state"] = "done"
            self.log(run, "🏁 Xong dây chuyền")
            self.save(run)
            self.host.notify(f"🏁 {run['title']} · {run['label']} xong (~${run['cost_usd']:.2f}).\n"
                             + self.tail(run["stages"][-1].get("output") or "", 1500))

    def _exec(self, run, spec, st, feedback):
        agent = spec.get("agent") or "lead"
        if agent == "script":
            cmd = self.render(spec.get("cmd"), run, feedback, shell=True)
            p = run_shell(cmd, run["cwd"], int(spec.get("timeout") or 600))
            text = (p.stdout + p.stderr).strip()
            return {"ok": p.returncode == 0, "text": text, "error": f"exit {p.returncode}: {text[-800:]}"}
        tpl = spec.get("revise") if (feedback and spec.get("revise")) else spec.get("prompt")
        prompt = self.render(tpl, run, feedback)
        if feedback and "{feedback}" not in (tpl or ""):
            prompt += f"\n\nGóp ý cần xử lý:\n{feedback}"
        key = spec.get("session") or ("worker" if agent == "worker" else "lead")
        t = run.get("cur_task") if spec.get("each_task") else None
        if t:
            key = f"{key}:{t['id']}"  # mỗi việc 1 phiên riêng (Kiro không có cache → phiên ngắn); làm lại cùng việc thì nối phiên
        sid = run["sessions"].get(key, "")

        def started(job_rid, session_id):
            st["job"] = job_rid
            if session_id:
                run["sessions"][key] = session_id
            self.save(run)
        kw = {k: spec[k] for k in ("mode", "model", "role", "verify") if spec.get(k)}
        if kw.get("verify"):  # cho phép verify lấy từ biến ({verify}); rỗng thì bỏ
            kw["verify"] = self.render(kw["verify"], run).strip()
            if not kw["verify"]:
                kw.pop("verify")
        if t and t.get("role") in ROLES:
            kw["role"] = t["role"]
        fn = self.host.run_worker if agent == "worker" else self.host.run_lead
        res = fn(prompt, run["cwd"], sid, started=started, tag=f"{run['pipeline']}:{run['id']}", **kw)
        if res.get("session_id"):
            run["sessions"][key] = res["session_id"]
        return res

    def _tasks_path(self, run, spec):
        p = Path(self.render(spec["each_task"], run)).expanduser()
        return p if p.is_absolute() else Path(run["cwd"]) / p

    def _next_task(self, run, spec, st):
        """→ (việc, lỗi). Hết việc mà còn góp ý (review quay lại) → 1 việc sửa FIX<n> không nằm trong file."""
        cur = run.get("cur_task")
        if cur and cur["id"].startswith("FIX"):
            return cur, ""
        done = st.get("tasks_done") or []
        path = self._tasks_path(run, spec)
        tasks = read_tasks(path)
        if not tasks:
            return None, f"không đọc được việc nào trong {path} (cần dòng `- [ ] T1: …`)"
        if len(done) >= MAX_TASKS:
            return None, f"quá {MAX_TASKS} việc — chia spec nhỏ lại"
        t = next((t for t in tasks if not t["done"] and t["id"] not in done), None)
        if not t and st.get("feedback"):
            n = sum(1 for x in done if x.startswith("FIX")) + 1
            t = {"id": f"FIX{n}", "done": False, "role": "", "title": "sửa theo góp ý review",
                 "body": "Sửa theo góp ý (xem phần góp ý bên dưới), chỉ đụng phần liên quan."}
        return t, ""

    def _task_done(self, run, spec, st):
        t = run.pop("cur_task", None)
        if not t:
            return
        mark_task(self._tasks_path(run, spec), t["id"])
        st.setdefault("tasks_done", []).append(t["id"])
        run["rounds"].pop(spec["id"], None)
        self.log(run, f"✓ {st['title']} · {t['id']} {t['title'][:80]}")

    def index_of(self, run, sid):
        for i, s in enumerate(run["stages"]):
            if s["id"] == sid:
                return i
        raise RuntimeError(f"Không có bước {sid}")

    @staticmethod
    def tail(s, n):
        s = (s or "").strip()
        return ("…" + s[-n:]) if len(s) > n else s

    def _hold(self, run, state, headline, how):
        run["state"] = state
        code = run["code"] = self.host.new_code("gate", pipe=run["id"])
        st = run["stages"][run["idx"]]
        self.log(run, headline)
        self.save(run)
        self.host.notify(f"{headline}\n[ccd:{code}] {run['title']} · {run['label']}\n\n"
                         f"{self.tail(st.get('output') or st.get('error') or '', 1200)}\n\n" + how.format(c=code))

    # ---- duyệt / dừng
    def find(self, ref):
        ref = str(ref or "").strip().lower().removeprefix("ccd:")
        run = self.runs.get(ref)
        if not run:
            run = next((r for r in self.runs.values() if r.get("code") == ref and r["state"] in ("waiting_gate", "failed", "interrupted")), None)
        if not run:
            raise RuntimeError(f"Không tìm thấy dây chuyền / mã '{ref}'")
        return run

    def decide(self, ref, decision, message=""):
        """allow: cổng → đi tiếp; lỗi → chạy lại bước. deny + góp ý: làm lại (bước deny_goto hoặc chính nó). deny trống: dừng."""
        with self.lock:
            run = self.find(ref)
            if run["state"] not in ("waiting_gate", "failed", "interrupted"):
                raise RuntimeError(f"Dây chuyền {run['id']} không chờ duyệt (đang {run['state']})")
            message = str(message or "").strip()
            i = run["idx"]
            spec, st = run["def"]["stages"][i], run["stages"][i]
            self.host.drop_code(run.get("code"))
            run["code"] = ""
            if decision == "allow":
                if run["state"] == "waiting_gate" and spec.get("each_task") and run.get("cur_task"):
                    self.log(run, f"✅ Anh duyệt {st['title']} · {run['cur_task']['id']}")
                    self._task_done(run, spec, st)  # ở lại bước này, lấy việc kế tiếp
                elif run["state"] == "waiting_gate":
                    st["state"] = "done"
                    self.log(run, f"✅ Anh duyệt {st['title']}")
                    run["idx"] += 1
                else:
                    self.log(run, f"🔁 Chạy lại {st['title']}")
            elif message:
                j = self.index_of(run, spec.get("deny_goto") or spec["id"]) if run["state"] == "waiting_gate" else i
                run["stages"][j]["feedback"] = message
                if j != i:
                    st["state"] = "rework"
                    run["rounds"].pop(spec["id"], None)
                self.log(run, f"✏️ Anh góp ý → làm lại {run['stages'][j]['title']}: {message[:200]}")
                run["idx"] = j
            else:
                st["state"] = "stopped"
                run["state"] = "stopped"
                self.log(run, "⏹ Anh dừng dây chuyền")
                self.save(run)
                return self.public(run)
            run["state"] = "running"
            self.save(run)
        self._spawn(run)
        return self.public(run)

    def stop(self, ref):
        with self.lock:
            run = self.find(ref)
            if run["state"] in ("done", "stopped"):
                return self.public(run)
            prev = run["state"]
            run["state"] = "stopped"
            self.host.drop_code(run.get("code"))
            self.log(run, "⏹ Dừng")
            st = run["stages"][run["idx"]] if run["idx"] < len(run["stages"]) else None
            if st and prev != "running":
                st["state"] = "stopped"
            self.save(run)
        if st and prev == "running" and st.get("job"):
            self.host.stop_job(st["job"])
        return self.public(run)

    # ---- xem
    def public(self, run, full=False):
        out = {k: run[k] for k in ("id", "pipeline", "title", "label", "cwd", "vars", "state", "idx", "code", "cost_usd",
                                   "created", "updated") if k in run}
        out["stages"] = [{k: v for k, v in s.items() if full or k != "output"} for s in run["stages"]]
        if full:
            out["timeline"] = run.get("timeline", [])
            out["sessions"] = run.get("sessions", {})
        else:
            cur = run["stages"][min(run["idx"], len(run["stages"]) - 1)]
            out["current"] = {"title": cur["title"], "state": cur["state"], "output": self.tail(cur.get("output") or cur.get("error") or "", 1500)}
        return out

    def list(self, limit=30):
        rows = sorted(self.runs.values(), key=lambda r: r.get("updated") or 0, reverse=True)[:limit]
        return [self.public(r) for r in rows]
