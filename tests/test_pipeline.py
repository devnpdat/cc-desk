"""Test engine dây chuyền (pipeline.py) với host giả — không chạy claude.  python3 -m unittest tests.test_pipeline -v"""
import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import pipeline  # noqa: E402


class FakeHost:
    def __init__(self, script):
        self.script = script  # stage key -> list kết quả lần lượt (text) hoặc callable
        self.calls, self.msgs, self.codes, self.n = [], [], {}, 0
        self.gate_ev = threading.Event()

    def _run(self, kind, prompt, cwd, sid, started, tag, **kw):
        self.n += 1
        key = prompt.split("|")[0]
        self.calls.append((kind, key, sid, prompt, kw))
        started(f"job{self.n}", sid or f"sess-{kind}-{self.n}")
        outs = self.script.get(key) or ["ok"]
        out = outs.pop(0) if len(outs) > 1 else outs[0]
        if isinstance(out, dict):
            return {"session_id": sid or f"sess-{kind}-{self.n}", **out}
        return {"ok": True, "text": out, "session_id": sid or f"sess-{kind}-{self.n}", "cost_usd": 0.1}

    def run_lead(self, *a, **k):
        return self._run("lead", *a, **k)

    def run_worker(self, *a, **k):
        return self._run("worker", *a, **k)

    def stop_job(self, rid):
        self.stopped = rid

    def notify(self, text):
        self.msgs.append(text)

    def new_code(self, kind, preferred="", **data):
        self.nc = getattr(self, "nc", 0) + 1
        c = preferred or f"c{self.nc:03d}"
        self.codes[c] = data
        return c

    def drop_code(self, code):
        self.codes.pop(code, None)


DEF = {"name": "t", "title": "Test", "vars": [{"name": "ticket", "required": True}, {"name": "branch"}], "stages": [
    {"id": "b", "agent": "script", "cmd": "echo {branch}", "skip_unless": "branch"},
    {"id": "plan", "agent": "lead", "session": "lead", "gate": True, "prompt": "PLAN|{ticket}"},
    {"id": "code", "agent": "worker", "prompt": "CODE|{ticket}", "revise": "CODE|fix:{feedback}"},
    {"id": "review", "agent": "lead", "session": "review", "gate": True, "deny_goto": "code",
     "fail_if": "VERDICT: FAIL", "on_fail": {"goto": "code", "max": 2}, "prompt": "REVIEW|{ticket}"},
    {"id": "mr", "agent": "lead", "session": "review", "prompt": "MR|{ticket}"}]}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        (self.tmp / "defs").mkdir()
        (self.tmp / "defs" / "t.json").write_text(json.dumps(DEF))

    def eng(self, script):
        h = FakeHost(script)
        return pipeline.Engine(h, self.tmp / "defs", self.tmp / "runs"), h

    def wait(self, e, rid, states, t=5):
        end = time.time() + t
        while time.time() < end:
            if e.runs[rid]["state"] in states:
                return e.runs[rid]
            time.sleep(0.02)
        self.fail(f"state {e.runs[rid]['state']} not in {states}")

class T(Base):
    def test_seed_dev(self):
        e = pipeline.Engine(FakeHost({}), self.tmp / "empty", self.tmp / "runs")
        self.assertIn("dev", e.defs())
        self.assertEqual([s["id"] for s in e.defs()["dev"]["stages"]], ["branch", "plan", "code", "review", "mr"])

    def test_required_var(self):
        e, _ = self.eng({})
        with self.assertRaisesRegex(RuntimeError, "Thiếu"):
            e.start("t", str(self.tmp), {})

    def test_render_shell_quotes_values_prompt_verbatim(self):
        e, _ = self.eng({})
        run = {"vars": {"branch": "x; touch PWNED"}, "cwd": str(self.tmp), "outputs": {}}
        self.assertEqual(e.render("git switch {branch}", run, shell=True), "git switch 'x; touch PWNED'")
        self.assertEqual(e.render("nhánh {branch}", run), "nhánh x; touch PWNED")

    def test_script_stage_does_not_inject_shell(self):
        e, _ = self.eng({})
        rid = e.start("t", str(self.tmp), {"ticket": "NT-1", "branch": "x; touch PWNED"})["id"]
        self.wait(e, rid, {"waiting_gate"})
        self.assertFalse((self.tmp / "PWNED").exists())

    def test_run_shell_timeout_kills_children(self):
        for cmd in ("sh -c 'sleep 30 & sleep 30'", "sleep 30 | cat"):
            t0 = time.time()
            with self.assertRaises(pipeline.subprocess.TimeoutExpired):
                pipeline.run_shell(cmd, str(self.tmp), 1)
            self.assertLess(time.time() - t0, 5, cmd)
        r = pipeline.run_shell("echo hi", str(self.tmp), 5)
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "hi"))

    def test_happy_path_with_gates(self):
        e, h = self.eng({"REVIEW": ["xem xong\nVERDICT: PASS"], "MR": ["MR !12"]})
        rid = e.start("t", str(self.tmp), {"ticket": "NT-1"})["id"]
        run = self.wait(e, rid, {"waiting_gate"})
        self.assertEqual(run["stages"][0]["state"], "skipped")
        self.assertEqual(run["stages"][1]["state"], "gate")
        code = run["code"]
        self.assertIn(f"[ccd:{code}]", h.msgs[-1])
        self.assertIn("ok " + code, h.msgs[-1])
        e.decide(code, "allow")
        run = self.wait(e, rid, {"waiting_gate"})
        self.assertEqual(run["stages"][3]["state"], "gate")  # cổng MR
        self.assertNotIn(code, h.codes)
        e.decide(rid, "allow")
        run = self.wait(e, rid, {"done"})
        self.assertEqual([c[1] for c in h.calls], ["PLAN", "CODE", "REVIEW", "MR"])
        # mr dùng chung phiên review, plan có phiên riêng
        self.assertEqual(h.calls[3][2], run["sessions"]["review"])
        self.assertEqual(h.calls[2][2], "")
        self.assertIn("🏁", h.msgs[-1])
        self.assertAlmostEqual(run["cost_usd"], 0.4)
        saved = json.loads((self.tmp / "runs" / f"{rid}.json").read_text())
        self.assertEqual(saved["state"], "done")

    def test_review_fail_loops_back_to_worker_then_gate(self):
        e, h = self.eng({"REVIEW": ["VERDICT: FAIL\n- a.cs:3 null", "VERDICT: FAIL\n- b", "VERDICT: FAIL\n- c"]})
        rid = e.start("t", str(self.tmp), {"ticket": "NT-2"})["id"]
        e.decide(self.wait(e, rid, {"waiting_gate"})["code"], "allow")
        run = self.wait(e, rid, {"waiting_gate"})
        # PLAN, CODE, REVIEW(fail), CODE(fix), REVIEW(fail), CODE(fix), REVIEW(fail → quá 2 vòng → cổng)
        self.assertEqual([c[1] for c in h.calls], ["PLAN", "CODE", "REVIEW", "CODE", "REVIEW", "CODE", "REVIEW"])
        self.assertIn("fix:VERDICT: FAIL\n- a.cs:3 null", h.calls[3][3])
        self.assertEqual(h.calls[3][2], h.calls[1][2] or run["sessions"]["worker"])  # cùng phiên nhân viên
        self.assertIn("chưa đạt sau 2 vòng", h.msgs[-1])
        self.assertEqual(run["stages"][2]["attempts"], 3)

    def test_deny_with_feedback_goes_to_deny_goto(self):
        e, h = self.eng({"REVIEW": ["VERDICT: PASS"]})
        rid = e.start("t", str(self.tmp), {"ticket": "NT-3"})["id"]
        e.decide(self.wait(e, rid, {"waiting_gate"})["code"], "deny", "thêm log")  # plan: làm lại plan
        self.wait(e, rid, {"waiting_gate"})
        self.assertEqual([c[1] for c in h.calls], ["PLAN", "PLAN"])
        self.assertIn("thêm log", h.calls[1][3])
        e.decide(rid, "allow")
        self.assertEqual(self.wait(e, rid, {"waiting_gate"})["stages"][3]["state"], "gate")
        e.decide(rid, "deny", "đổi tên biến")  # cổng MR: deny_goto = code
        self.wait(e, rid, {"waiting_gate"})
        self.assertEqual(h.calls[-2][1], "CODE")
        self.assertIn("fix:đổi tên biến", h.calls[-2][3])
        e.decide(rid, "deny")  # không góp ý = dừng
        self.assertEqual(e.runs[rid]["state"], "stopped")

    def test_failure_then_retry_and_reload(self):
        e, h = self.eng({"CODE": [{"ok": False, "error": "9router 500", "text": ""}, "xong"]})
        rid = e.start("t", str(self.tmp), {"ticket": "NT-4", "branch": "features/x"})["id"]
        e.decide(self.wait(e, rid, {"waiting_gate"})["code"], "allow")
        run = self.wait(e, rid, {"failed"})
        self.assertIn("9router 500", h.msgs[-1])
        self.assertEqual(run["stages"][0]["output"], "features/x")
        # khởi động lại server: mã cổng giữ nguyên
        e2 = pipeline.Engine(h, self.tmp / "defs", self.tmp / "runs")
        e2.load()
        self.assertEqual(e2.runs[rid]["code"], run["code"])
        e2.decide(run["code"], "allow")
        self.assertEqual(self.wait(e2, rid, {"waiting_gate"})["stages"][2]["state"], "done")

    def test_reload_marks_running_interrupted(self):
        e, h = self.eng({})
        rid = e.start("t", str(self.tmp), {"ticket": "NT-5"})["id"]
        self.wait(e, rid, {"waiting_gate"})
        f = self.tmp / "runs" / f"{rid}.json"
        d = json.loads(f.read_text())
        d["state"], d["idx"] = "running", 2
        f.write_text(json.dumps(d))
        e2 = pipeline.Engine(h, self.tmp / "defs", self.tmp / "runs")
        e2.load()
        self.assertEqual(e2.runs[rid]["state"], "interrupted")
        self.assertTrue(e2.runs[rid]["code"])

    def test_stop_while_running(self):
        ev = threading.Event()

        class Slow(FakeHost):
            def run_lead(self, prompt, cwd, sid, started, tag, **kw):
                started("jobX", "s1")
                ev.wait(5)
                return {"ok": True, "text": "x", "session_id": "s1"}
        h = Slow({})
        e = pipeline.Engine(h, self.tmp / "defs", self.tmp / "runs")
        rid = e.start("t", str(self.tmp), {"ticket": "NT-6"})["id"]
        time.sleep(0.1)
        e.stop(rid)
        self.assertEqual(h.stopped, "jobX")
        ev.set()
        time.sleep(0.1)
        self.assertEqual(e.runs[rid]["state"], "stopped")
        self.assertEqual(e.runs[rid]["stages"][1]["state"], "stopped")


    def test_intake_def_default_cwd_and_critic_loop(self):
        src = Path.home() / ".ccdesk" / "pipelines" / "intake.json"
        if not src.exists():
            self.skipTest("chưa có intake.json")
        d = json.loads(src.read_text())
        d["cwd"] = str(self.tmp)
        (self.tmp / "defs" / "intake.json").write_text(json.dumps(d))
        crit = "Dây chuyền INTAKE · bước PHẢN BIỆN"
        e, h = self.eng({})
        h.script = {}
        orig = h._run

        def run(kind, prompt, cwd, sid, started, tag, **kw):
            if prompt.startswith(crit):
                n = sum(1 for c in h.calls if c[3].startswith(crit))
                h.calls.append((kind, "CRIT", sid, prompt, kw)); started("j", sid or "s")
                return {"ok": True, "text": "VERDICT: FAIL\n- thiếu AC3" if n == 0 else "VERDICT: PASS", "session_id": sid or "s"}
            return orig(kind, prompt, cwd, sid, started, tag, **kw)
        h._run = run
        rid = e.start("intake", "", {"ticket": "NT-9", "ba": "https://a\nhttps://b", "repos": "/r1\n/r2"})["id"]
        run_ = self.wait(e, rid, {"waiting_gate"})
        self.assertEqual(run_["cwd"], str(self.tmp))
        self.assertTrue((self.tmp / "NT-9").is_dir())
        kinds = [(c[0], c[3][:40]) for c in h.calls]
        self.assertEqual(kinds[1][0], "worker")
        self.assertEqual(h.calls[1][4].get("role"), "scout")
        self.assertIn("https://b", h.calls[0][3])
        self.assertIn(f"{self.tmp}/NT-9/01-nguon.md", h.calls[0][3])
        # critic FAIL → analyze sửa (revise có góp ý) → critic PASS → cổng
        self.assertIn("thiếu AC3", h.calls[4][3])
        self.assertEqual(run_["stages"][4]["state"], "gate")
        e.decide(rid, "allow")
        self.assertEqual(self.wait(e, rid, {"done"})["stages"][5]["state"], "done")


TASKS_MD = """# Việc
- [x] T0: đã xong từ trước
- [ ] T1 (tester): viết test AC1
  - file tests/test_a.py
- [ ] T2 (coder): code cho AC1
- [ ] T3: dọn dẹp

## Ghi chú
không phải việc
"""

EACH = {"name": "e", "title": "Each", "vars": [{"name": "ticket", "required": True}], "stages": [
    {"id": "tasks", "agent": "worker", "each_task": "spec/{ticket}/tasks.md", "role": "coder",
     "prompt": "TASK|{task_id}|{task_title}|{task_body}"},
    {"id": "review", "agent": "lead", "session": "review", "prompt": "REVIEW|{ticket}",
     "fail_if": "VERDICT: FAIL", "on_fail": {"goto": "tasks", "max": 1}}]}


class EachTaskT(Base):
    def setUp(self):
        super().setUp()
        (self.tmp / "defs" / "e.json").write_text(json.dumps(EACH))
        (self.tmp / "spec" / "NT-1").mkdir(parents=True)
        self.md = self.tmp / "spec" / "NT-1" / "tasks.md"
        self.md.write_text(TASKS_MD)

    def test_read_tasks(self):
        ts = pipeline.read_tasks(self.md)
        self.assertEqual([(t["id"], t["done"], t["role"]) for t in ts],
                         [("T0", True, ""), ("T1", False, "tester"), ("T2", False, "coder"), ("T3", False, "")])
        self.assertIn("tests/test_a.py", ts[1]["body"])
        self.assertNotIn("Ghi chú", ts[3]["body"])
        self.assertEqual(pipeline.read_tasks(self.tmp / "khong-co.md"), [])

    def test_each_task_one_session_per_task_marks_done(self):
        e, h = self.eng({"REVIEW": ["VERDICT: PASS"]})
        rid = e.start("e", str(self.tmp), {"ticket": "NT-1"})["id"]
        run = self.wait(e, rid, {"done"})
        tasks = [c for c in h.calls if c[1] == "TASK"]
        self.assertEqual([c[3].split("|")[1] for c in tasks], ["T1", "T2", "T3"])
        self.assertTrue(all(c[2] == "" for c in tasks))  # phiên mới cho mỗi việc
        self.assertEqual([c[4].get("role") for c in tasks], ["tester", "coder", "coder"])
        self.assertIn("tests/test_a.py", tasks[0][3])
        self.assertEqual(len({run["sessions"][k] for k in ("worker:T1", "worker:T2", "worker:T3")}), 3)
        self.assertNotIn("- [ ]", self.md.read_text())
        self.assertEqual(run["stages"][0]["tasks_done"], ["T1", "T2", "T3"])
        self.assertNotIn("cur_task", run)

    def test_each_task_review_fail_adds_fix_task(self):
        e, h = self.eng({"REVIEW": ["VERDICT: FAIL\nthiếu case null", "VERDICT: PASS"]})
        rid = e.start("e", str(self.tmp), {"ticket": "NT-1"})["id"]
        run = self.wait(e, rid, {"done"})
        tasks = [c[3].split("|")[1] for c in h.calls if c[1] == "TASK"]
        self.assertEqual(tasks, ["T1", "T2", "T3", "FIX1"])
        fix = [c for c in h.calls if c[1] == "TASK"][-1]
        self.assertIn("thiếu case null", fix[3])
        self.assertEqual(run["stages"][0]["tasks_done"][-1], "FIX1")

    def test_each_task_missing_file_fails(self):
        self.md.unlink()
        e, h = self.eng({})
        rid = e.start("e", str(self.tmp), {"ticket": "NT-1"})["id"]
        run = self.wait(e, rid, {"failed"})
        self.assertIn("không đọc được việc", run["stages"][0]["error"])
        self.assertEqual(h.calls, [])

    def test_each_task_gate_per_task(self):
        d = json.loads(json.dumps(EACH))
        d["stages"][0]["gate"] = True
        (self.tmp / "defs" / "e.json").write_text(json.dumps(d))
        e, h = self.eng({"REVIEW": ["VERDICT: PASS"]})
        rid = e.start("e", str(self.tmp), {"ticket": "NT-1"})["id"]
        self.wait(e, rid, {"waiting_gate"})
        e.decide(rid, "deny", "đổi tên hàm")
        self.wait(e, rid, {"waiting_gate"})
        calls = [c for c in h.calls if c[1] == "TASK"]
        self.assertEqual([c[3].split("|")[1] for c in calls], ["T1", "T1"])
        self.assertEqual(calls[1][2], e.runs[rid]["sessions"]["worker:T1"])  # làm lại nối phiên cũ
        for _ in range(3):
            e.decide(rid, "allow")
            if e.runs[rid]["state"] != "done":
                self.wait(e, rid, {"waiting_gate", "done"})
        run = self.wait(e, rid, {"done"})
        self.assertEqual(run["stages"][0]["tasks_done"], ["T1", "T2", "T3"])

if __name__ == "__main__":
    unittest.main()
