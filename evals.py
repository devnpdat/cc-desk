"""Bộ chạy eval cho CC Desk: chạy nhân viên Kiro trên các case cố định, chấm tự động, so sánh các lượt.

Host (do app.py cấp) cần có:
  worker_start(task, cwd, role, verify, model) -> {run_id, session_id}
  wait(run_id, timeout_s) -> {state, pending:[{code,tool,summary}], tokens:{input,output,turns}, verify:{ok}, error}
  answer(code, decision, message) · stop(run_id) · run_shell(cmd, cwd, timeout) -> (text, returncode) · notify(text)
"""
import json
import os
import re
import shutil
import threading
import time
import uuid
from pathlib import Path

CASES_DIR = Path(__file__).parent / "evals" / "cases"
DATA = Path.home() / ".ccdesk" / "evals"

_CD_PREFIX = re.compile(r"^\s*cd\s+[\w./~-]+\s*&&\s*")
_UNSAFE = re.compile(r"[;&|`$<>\n(){}]")
_RUN_ID = re.compile(r"^[0-9]{8}-[0-9]{6}-[0-9a-f]{4}$")
CHECK_TIMEOUT = 300
TAIL = 2000


def load_cases(cases_dir=None, errors=None):
    """Đọc evals/cases/*/case.json. Case lỗi JSON bị bỏ, mô tả lỗi ghi vào `errors` (list) nếu có."""
    cases_dir = Path(cases_dir or CASES_DIR)
    out = []
    if not cases_dir.is_dir():
        return out
    for d in sorted(p for p in cases_dir.iterdir() if p.is_dir()):
        f = d / "case.json"
        if not f.is_file():
            continue
        try:
            c = json.loads(f.read_text(encoding="utf-8"))
            if not isinstance(c, dict) or not c.get("task"):
                raise ValueError("thiếu trường task")
        except (ValueError, OSError) as e:
            if errors is not None:
                errors.append(f"{d.name}: {e}")
            continue
        c.setdefault("id", d.name)
        c["_dir"] = str(d)
        out.append(c)
    return out


def _write_json(path, obj):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".{uuid.uuid4().hex[:6]}.tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def _summary(cases, started, finished=None):
    return {
        "passed": sum(1 for c in cases if c.get("pass")),
        "total": len(cases),
        "tokens_in": sum(c.get("tokens_in", 0) for c in cases),
        "tokens_out": sum(c.get("tokens_out", 0) for c in cases),
        "asks": sum(c.get("asks", 0) for c in cases),
        "duration_s": round(sum(c.get("duration_s", 0) for c in cases), 1),
    }


class Runner:
    def __init__(self, host, cases_dir=None, data_dir=None):
        self.host = host
        self.cases_dir = Path(cases_dir or CASES_DIR)
        self.data = Path(data_dir or DATA)
        self.errors = []
        self._lock = threading.Lock()
        self._thread = None
        self._cur = None  # run_id đang chạy
        self._stop = threading.Event()
        self._worker_run = None  # run_id của nhân viên đang chạy case hiện tại

    # ---- tra cứu ----
    def cases(self):
        self.errors = []
        return load_cases(self.cases_dir, self.errors)

    def running(self):
        with self._lock:
            return self._cur if self._thread and self._thread.is_alive() else None

    def _file(self, run_id):
        return self.data / "results" / f"{run_id}.json"

    def get(self, run_id):
        if not _RUN_ID.match(str(run_id)):
            return None
        try:
            return json.loads(self._file(run_id).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def list_runs(self):
        out = []
        for f in (self.data / "results").glob("*.json"):
            try:
                r = json.loads(f.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            out.append({k: r.get(k) for k in ("run_id", "label", "model", "started", "finished", "state", "summary")})
        out.sort(key=lambda r: r.get("run_id") or "", reverse=True)
        return out

    def compare(self, a, b):
        ra, rb = self.get(a), self.get(b)
        if ra is None or rb is None:
            raise KeyError(a if ra is None else b)
        ca = {c["id"]: c for c in ra["cases"]}
        cb = {c["id"]: c for c in rb["cases"]}
        ids = list(ca) + [i for i in cb if i not in ca]
        tok = lambda c: None if c is None else c.get("tokens_in", 0) + c.get("tokens_out", 0)
        rows = []
        for i in ids:
            x, y = ca.get(i), cb.get(i)
            rows.append({
                "id": i, "title": (x or y).get("title", ""),
                "pass_a": None if x is None else bool(x.get("pass")), "pass_b": None if y is None else bool(y.get("pass")),
                "tokens_a": tok(x), "tokens_b": tok(y),
                "asks_a": None if x is None else x.get("asks", 0), "asks_b": None if y is None else y.get("asks", 0),
            })
        sa, sb = ra.get("summary") or _summary(ra["cases"], 0), rb.get("summary") or _summary(rb["cases"], 0)
        ta, tb = sa["tokens_in"] + sa["tokens_out"], sb["tokens_in"] + sb["tokens_out"]
        return {
            "a": a, "b": b, "label_a": ra.get("label"), "label_b": rb.get("label"),
            "cases": rows,
            "totals": {
                "passed_a": sa["passed"], "passed_b": sb["passed"], "passed_diff": sb["passed"] - sa["passed"],
                "tokens_a": ta, "tokens_b": tb, "tokens_diff": tb - ta,
                "asks_a": sa["asks"], "asks_b": sb["asks"], "asks_diff": sb["asks"] - sa["asks"],
            },
        }

    # ---- chạy ----
    def start(self, label="", model="", cases=None):
        allc = self.cases()
        if cases:
            want = set(cases)
            sel = [c for c in allc if c["id"] in want]
            miss = want - {c["id"] for c in sel}
            if miss:
                raise ValueError("không có case: " + ", ".join(sorted(miss)))
        else:
            sel = allc
        if not sel:
            raise ValueError("không có case nào để chạy")
        with self._lock:
            if self._thread and self._thread.is_alive():
                raise RuntimeError(f"đang có lượt eval chạy: {self._cur}")
            run_id = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:4]
            self._cur = run_id
            self._stop.clear()
            self._worker_run = None
            res = {"run_id": run_id, "label": label, "model": model, "started": time.time(), "finished": None,
                   "state": "running", "cases": [], "summary": _summary([], 0)}
            _write_json(self._file(run_id), res)
            self._thread = threading.Thread(target=self._loop, args=(res, sel), daemon=True, name=f"eval-{run_id}")
            self._thread.start()
        return run_id

    def stop(self, run_id):
        with self._lock:
            if run_id != self._cur or not (self._thread and self._thread.is_alive()):
                return False
            self._stop.set()
            wr = self._worker_run
        if wr:
            try:
                self.host.stop(wr)
            except Exception:
                pass
        return True

    def join(self, timeout=None):
        t = self._thread
        if t:
            t.join(timeout)

    def _save(self, res):
        res["summary"] = _summary(res["cases"], res["started"])
        _write_json(self._file(res["run_id"]), res)

    def _loop(self, res, sel):
        try:
            for case in sel:
                if self._stop.is_set():
                    break
                try:
                    r = self._run_case(res["run_id"], case, res["model"])
                except Exception as e:  # lỗi 1 case không làm hỏng cả lượt
                    r = self._blank(case)
                    r["error"] = f"{type(e).__name__}: {e}"
                res["cases"].append(r)
                self._save(res)
            res["state"] = "stopped" if self._stop.is_set() else "done"
        except Exception as e:
            res["state"] = "stopped"
            res["error"] = f"{type(e).__name__}: {e}"
        res["finished"] = time.time()
        self._save(res)
        s = res["summary"]
        try:
            self.host.notify(f"Eval {res['label'] or res['run_id']}: {s['passed']}/{s['total']} pass, "
                             f"{s['tokens_in'] + s['tokens_out']} token")
        except Exception:
            pass

    @staticmethod
    def _blank(case):
        return {"id": case["id"], "title": case.get("title", ""), "pass": False, "error": "", "asks": 0,
                "auto_allowed": 0, "denied": 0, "tokens_in": 0, "tokens_out": 0, "turns": 0, "duration_s": 0,
                "verify_ok": None, "check_tail": "", "session_id": ""}

    def _run_case(self, run_id, case, model):
        h, t0 = self.host, time.monotonic()
        r = self._blank(case)
        cdir = Path(case.get("_dir") or self.cases_dir / case["id"])
        work = self.data / "runs" / run_id / case["id"]
        if work.exists():
            shutil.rmtree(work)
        if (cdir / "repo").is_dir():
            shutil.copytree(cdir / "repo", work)
        else:
            work.mkdir(parents=True)
        h.run_shell("git init -q && git add -A && git -c user.email=e@e -c user.name=eval commit -qm base "
                    "--allow-empty", str(work), 60)
        allow = list(case.get("allow_bash") or [])
        started = h.worker_start(case["task"], str(work), case.get("role", "coder"), case.get("verify", ""), model)
        wid = started["run_id"]
        r["session_id"] = started.get("session_id", "")
        with self._lock:
            self._worker_run = wid
        deadline = t0 + float(case.get("timeout_s") or 600)
        try:
            while True:
                if self._stop.is_set():
                    r["error"] = "stopped"
                    break
                left = deadline - time.monotonic()
                if left <= 0:
                    h.stop(wid)
                    r["error"] = "timeout"
                    break
                w = h.wait(wid, min(60, max(1, int(left)))) or {}
                tk = w.get("tokens") or {}
                r["tokens_in"], r["tokens_out"] = tk.get("input", r["tokens_in"]), tk.get("output", r["tokens_out"])
                r["turns"] = tk.get("turns", r["turns"])
                if "verify" in w and isinstance(w["verify"], dict):
                    r["verify_ok"] = w["verify"].get("ok")
                st = w.get("state")
                if st == "waiting_permission":
                    for p in w.get("pending") or []:
                        self._decide(p, allow, r)
                elif st == "done":
                    if w.get("error"):
                        r["error"] = str(w["error"])
                    break
        finally:
            with self._lock:
                self._worker_run = None
        if r["error"] != "stopped":
            grade = cdir / "grade"
            if grade.is_dir():
                shutil.copytree(grade, work, dirs_exist_ok=True)
            out, rc = h.run_shell(case.get("check") or "false", str(work), CHECK_TIMEOUT)
            r["pass"] = rc == 0
            r["check_tail"] = (out or "")[-TAIL:]
        r["duration_s"] = round(time.monotonic() - t0, 1)
        return r

    def _decide(self, p, allow, r):
        r["asks"] += 1
        # Dùng lệnh đầy đủ (host gắn "command"); summary có thể bị cắt nên chỉ là phương án cuối.
        full = p.get("command")
        summ = _CD_PREFIX.sub("", full if full is not None else (p.get("summary") or ""), count=1).strip()
        ok = (p.get("tool") == "Bash" and full is not None and not _UNSAFE.search(summ)
              and any(summ == a or summ.startswith(a + " ") for a in allow))
        if ok:
            self.host.answer(p["code"], "allow", "")
            r["auto_allowed"] += 1
        else:
            self.host.answer(p["code"], "deny",
                             "Eval: không có người duyệt. Đọc/tìm file bằng Read/Grep/Glob, sửa bằng Edit/Write; "
                             f"Bash chỉ dùng cho: {', '.join(allow)}")
            r["denied"] += 1
