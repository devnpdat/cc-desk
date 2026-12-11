"""extras.py: theo dõi nền (cmd / run), đánh thức phiên, đếm quyết định duyệt, giao việc nhanh + hẹn giờ, gợi ý đổi ticket, báo cáo tuần."""
import json
import os
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path

os.environ["CCDESK_NO_EXTRAS_LOOP"] = "1"
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import extras  # noqa: E402


class FakeJob:
    def __init__(self, rid, sid="s" * 36, cwd="/tmp", done=False, source="mcp"):
        self.rid, self.session_id, self.cwd, self.done, self.source = rid, sid, cwd, done, source
        self.next_rid, self.verifying, self.last_text, self.result = "", False, "", None
        self.ask_codes, self.mode, self.model, self.started, self.ended, self.prompt = {}, "acceptEdits", "", time.time(), None, "p"

    def project(self):
        return os.path.basename(self.cwd)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        self.saved = {k: getattr(extras, k) for k in ("DIR", "PROJECTS", "WATCH_FILE", "QUEUE_FILE", "APPROVE_FILE", "STATE_FILE", "REVIEW_DIR", "push")}
        extras.DIR, extras.PROJECTS = d, d / "projects"
        extras.WATCH_FILE, extras.QUEUE_FILE, extras.APPROVE_FILE, extras.STATE_FILE = (d / f for f in ("w.json", "q.json", "a.json", "s.json"))
        extras.REVIEW_DIR = d / "reviews"
        self.pushed = []
        extras.push = lambda *a, **k: self.pushed.append(a)
        self.started, self.injected = [], []
        app = types.SimpleNamespace(JOBS={}, PENDING={}, ACTIVE={}, WORKER_SESSIONS={}, CFG={"compact": {"lead_window": 160000}})
        app.inject_message = lambda rid, t: (self.injected.append((rid, t)) or "i1")
        app.start_run = lambda b, src: (self.started.append((b, src)) or FakeJob("new"))
        app.wait_session = lambda j, t: "sid-new"
        app.task_status = lambda rid: {"state": "done", "pending": []}
        app.worker_wait = lambda rid, t: {"state": "done", "verify": {"ok": True}}
        app.ask_summary = lambda req: (req.get("tool_name"), str((req.get("input") or {}).get("command") or ""))
        app.search_sessions = lambda q, n: []
        extras.A = app
        self.app = app

    def tearDown(self):
        for k, v in self.saved.items():
            setattr(extras, k, v)
        self.tmp.cleanup()


class RunShellTest(unittest.TestCase):
    def test_timeout_kills_process_group(self):
        for cmd in ("sh -c 'sleep 30 & sleep 30'", "sleep 30 | cat"):
            t0 = time.time()
            with self.assertRaises(extras.subprocess.TimeoutExpired):
                extras._run_shell(cmd, None, 1)
            self.assertLess(time.time() - t0, 5, cmd)

    def test_normal_run(self):
        r = extras._run_shell("echo hi; echo err >&2; exit 3", None, 5)
        self.assertEqual((r.returncode, r.stdout.strip(), r.stderr.strip()), (3, "hi", "err"))


class WatchTest(Base):
    def test_cmd_watch_done_wakes_idle_session(self):
        r = extras.watch_start("build", cmd="echo SUCCESS", match="SUCCESS", wake_session="abc12345-sess")
        self.assertIn("KHÔNG cần", r["note"])
        extras._tick_watches()
        w = extras.watches()[0]
        self.assertEqual(w["status"], "done")
        self.assertEqual(len(self.pushed), 1)
        self.assertEqual(self.started[0][0]["session_id"], "abc12345-sess")
        self.assertIn("SUCCESS", self.started[0][0]["prompt"])

    def test_cmd_watch_waits_then_fails_on_regex(self):
        extras.watch_start("deploy", cmd="echo running", match="DONE", fail="FAILED", then="notify")
        extras._tick_watches()
        self.assertEqual(extras.watches()[0]["status"], "active")
        w = extras.watches()
        w[0]["cmd"], w[0]["next"] = "echo FAILED", 0
        extras._save(extras.WATCH_FILE, w)
        extras._tick_watches()
        self.assertEqual(extras.watches()[0]["status"], "fail")
        self.assertEqual(self.started, [])  # then=notify: chỉ báo

    def test_wake_injects_when_session_running(self):
        self.app.ACTIVE["r1"] = "abc12345-sess"
        extras.watch_start("x", cmd="true", wake_session="abc12345-sess")
        extras._tick_watches()
        self.assertEqual(self.injected[0][0], "r1")
        self.assertEqual(self.started, [])

    def test_run_watch_and_timeout(self):
        j = self.app.JOBS["k1"] = FakeJob("k1", source="worker")
        lead = self.app.JOBS["lead"] = FakeJob("lead", sid="lead-session-1")
        extras.watch_start("kiro", kind="run", run_id="k1", wake_run="lead")
        extras._tick_watches()
        self.assertEqual(extras.watches()[0]["status"], "active")
        j.done, j.last_text = True, "Đã sửa xong"
        w = extras.watches(); w[0]["next"] = 0; extras._save(extras.WATCH_FILE, w)
        extras._tick_watches()
        self.assertEqual(extras.watches()[0]["status"], "done")
        self.assertIn("Đã sửa xong", self.started[0][0]["prompt"])
        self.assertEqual(self.started[0][0]["session_id"], lead.session_id)
        extras.watch_start("t", cmd="false")
        w = extras.watches(); w[-1]["until"] = time.time() - 1; extras._save(extras.WATCH_FILE, w)
        extras._tick_watches()
        self.assertEqual(extras.watches()[-1]["status"], "timeout")

    def test_validation(self):
        with self.assertRaises(RuntimeError):
            extras.watch_start("x", kind="cmd", cmd="")
        with self.assertRaises(RuntimeError):
            extras.watch_start("x", kind="run", run_id="nope")


class AskQuickTest(Base):
    def test_decisions_counted_and_suggest_always(self):
        req = {"tool_name": "Bash", "input": {"command": "git status -s"}, "permission_suggestions": [{"type": "addRules"}]}
        for _ in range(3):
            extras.record_decision(req, "allow")
        self.assertEqual(extras.approval_key(req), "Bash(git status)")
        self.app.JOBS["r"] = FakeJob("r")
        self.app.PENDING["r"] = {"asks": {"q1": req}}
        a = extras.pending_asks()[0]
        self.assertEqual((a["allowed_before"], a["suggest_always"], a["has_rules"]), (3, True, True))
        extras.record_decision(req, "deny")
        self.assertFalse(extras.pending_asks()[0]["suggest_always"])

    def test_quick_topic_and_ticket_and_queue(self):
        (extras.DIR / "keep-sessions.json").write_text(json.dumps({"topics": {"cc-desk": {"key": "/tmp", "sid": "pinned-sid-1"}}}))
        r = extras.resolve_task("cc-desk thêm nút")
        self.assertEqual((r["cwd"], r["session_id"]), ("/tmp", "pinned-sid-1"))
        r = extras.resolve_task("làm PROJ-1234 sửa lỗi")
        self.assertTrue(r["prompt"].startswith("làm PROJ-1234"))  # chưa cấu hình ticket_skill → giữ nguyên câu
        self.app.CFG["quick"] = {"ticket_skill": "/feature-workflow"}
        r = extras.resolve_task("làm PROJ-1234 sửa lỗi")
        self.assertTrue(r["prompt"].startswith("/feature-workflow PROJ-1234") or r["prompt"].startswith("/feature-workflow làm PROJ-1234"))
        self.app.CFG.pop("quick")
        orig, orig_f = extras.session_ctx, extras._session_file
        extras._session_file, extras.session_ctx = (lambda sid: Path("/x")), (lambda f: 150000)
        try:
            r = extras.resolve_task("cc-desk việc khác")
            self.assertEqual(r["session_id"], "")
            self.assertIn("150k", r["why"])
        finally:
            extras.session_ctx, extras._session_file = orig, orig_f
        q = extras.quick_task("cc-desk việc đêm", at=time.time() + 3600)
        self.assertTrue(q["queued"])
        self.assertEqual(self.started, [])
        items = extras._load(extras.QUEUE_FILE, []); items[0]["at"] = 0; extras._save(extras.QUEUE_FILE, items)
        extras._tick_queue()
        self.assertEqual(extras._load(extras.QUEUE_FILE, [])[0]["status"], "started")
        self.assertEqual(self.started[0][0]["session_id"], "pinned-sid-1")


class ContextReviewTest(Base):
    def _session(self, sid, text, ctx):
        p = extras.PROJECTS / "-proj"
        p.mkdir(parents=True, exist_ok=True)
        ts = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime())
        lines = [{"type": "user", "timestamp": ts, "message": {"content": text}},
                 {"type": "assistant", "timestamp": ts, "message": {"usage": {"input_tokens": 10, "cache_read_input_tokens": ctx},
                                                                     "content": [{"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "ls /x"}}]}},
                 {"type": "user", "timestamp": ts, "message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "is_error": True, "content": "Exit code 1\nls: /x: No such file"}]}},
                 {"type": "user", "timestamp": ts, "message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "is_error": True, "content": "Exit code 1\nls: /x: No such file"}]}},
                 {"type": "user", "timestamp": ts, "message": {"content": "sai rồi em, không phải repo đó"}}]
        (p / f"{sid}.jsonl").write_text("\n".join(json.dumps(x) for x in lines) + "\n")

    def test_ticket_hint(self):
        sid = "aaaaaaaa-1111"
        self._session(sid, "làm PROJ-100", 90000)
        self.assertIn("PROJ-200", extras.ticket_hint(sid, "giờ làm PROJ-200"))
        self.assertEqual(extras.ticket_hint(sid, "tiếp PROJ-100"), "")
        self._session("bbbbbbbb-2222", "làm PROJ-100", 20000)
        self.assertEqual(extras.ticket_hint("bbbbbbbb-2222", "giờ làm PROJ-200"), "")

    def test_ctx_stats_and_review(self):
        self._session("cccccccc-3333", "x", 120000)
        c = extras.ctx_stats(force=True)
        self.assertEqual((c["calls"], c["lead_window_k"]), (1, 160))
        r = extras.weekly_review()
        self.assertEqual((r["repeated"], r["corrections"]), (1, 1))
        self.assertIn("Bash(ls /x)", r["text"])
        self.assertTrue(Path(r["path"]).is_file())
        self.assertEqual(extras.latest_review(), r["path"])


if __name__ == "__main__":
    unittest.main()
