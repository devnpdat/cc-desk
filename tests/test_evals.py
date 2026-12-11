"""Test bộ chạy eval (evals.py) với host giả — không gọi claude/mạng.  python3 -m unittest tests.test_evals -v"""
import json
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import evals  # noqa: E402


class FakeHost:
    """behavior(host, workdir, wid) -> list các kết quả wait lần lượt (dict). Phần tử cuối lặp lại mãi."""

    def __init__(self, behavior=None):
        self.behavior = behavior or (lambda h, cwd, wid: [{"state": "done", "tokens": {"input": 10, "output": 5, "turns": 2}}])
        self.started, self.answers, self.stopped, self.notes = [], [], [], []
        self.waits, self.cwds, self.n = {}, {}, 0
        self.gate = None  # threading.Event: chặn wait cho tới khi set

    def worker_start(self, task, cwd, role, verify, model):
        self.n += 1
        wid = f"w{self.n}"
        self.started.append((task, cwd, role, verify, model))
        self.cwds[wid] = cwd
        self.waits[wid] = list(self.behavior(self, cwd, wid))
        return {"run_id": wid, "session_id": f"s{self.n}"}

    def wait(self, run_id, timeout_s):
        if self.gate:
            self.gate.wait(5)
        q = self.waits[run_id]
        w = q.pop(0) if len(q) > 1 else q[0]
        if w.get("sleep"):
            time.sleep(w["sleep"])
        return w

    def answer(self, code, decision, message):
        self.answers.append((code, decision, message))

    def stop(self, run_id):
        self.stopped.append(run_id)

    def run_shell(self, cmd, cwd, timeout):
        p = subprocess.run(cmd, shell=True, cwd=cwd, capture_output=True, text=True, timeout=timeout)
        return p.stdout + p.stderr, p.returncode

    def notify(self, text):
        self.notes.append(text)


def mkcase(root, cid, check="test -f ok.txt", allow=("python3 -m unittest",), repo=None, grade=None, timeout_s=600, raw=None):
    d = Path(root) / cid
    d.mkdir(parents=True)
    if raw is not None:
        (d / "case.json").write_text(raw)
        return
    (d / "case.json").write_text(json.dumps({
        "id": cid, "title": f"Case {cid}", "task": "làm gì đó", "role": "coder", "verify": "",
        "check": check, "allow_bash": list(allow), "timeout_s": timeout_s, "tags": ["t"]}))
    for sub, files in (("repo", repo or {"a.txt": "a"}), ("grade", grade)):
        if files:
            for name, text in files.items():
                p = d / sub / name
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(text)


class EvalTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.cases = self.root / "cases"
        self.cases.mkdir()
        self.data = self.root / "data"
        self.addCleanup(self.tmp.cleanup)

    def runner(self, host):
        return evals.Runner(host, cases_dir=self.cases, data_dir=self.data)

    def run_all(self, host, **kw):
        r = self.runner(host)
        rid = r.start(**kw)
        r.join(15)
        self.assertIsNone(r.running())
        return r, rid, r.get(rid)

    def test_load_cases_skips_bad_json(self):
        mkcase(self.cases, "01-a")
        mkcase(self.cases, "02-bad", raw="{nope")
        errs = []
        cs = evals.load_cases(self.cases, errs)
        self.assertEqual([c["id"] for c in cs], ["01-a"])
        self.assertEqual(len(errs), 1)
        self.assertIn("02-bad", errs[0])

    def test_pass_and_fail_by_check(self):
        mkcase(self.cases, "01-pass", check="true")
        mkcase(self.cases, "02-fail", check="echo boom; exit 3")
        host = FakeHost()
        _, rid, res = self.run_all(host, label="L", model="m1")
        self.assertRegex(rid, r"^\d{8}-\d{6}-[0-9a-f]{4}$")
        by = {c["id"]: c for c in res["cases"]}
        self.assertTrue(by["01-pass"]["pass"])
        self.assertFalse(by["02-fail"]["pass"])
        self.assertIn("boom", by["02-fail"]["check_tail"])
        self.assertEqual(res["state"], "done")
        self.assertEqual(res["summary"]["passed"], 1)
        self.assertEqual(res["summary"]["total"], 2)
        self.assertEqual(res["summary"]["tokens_in"], 20)
        self.assertEqual(by["01-pass"]["turns"], 2)
        self.assertEqual(host.started[0][4], "m1")
        self.assertEqual(len(host.notes), 1)
        self.assertIn("1/2", host.notes[0])
        # repo được chép + git init
        work = Path(host.started[0][1])
        self.assertTrue((work / "a.txt").is_file())
        self.assertTrue((work / ".git").exists())

    def test_select_cases(self):
        mkcase(self.cases, "01-a", check="true")
        mkcase(self.cases, "02-b", check="true")
        _, _, res = self.run_all(FakeHost(), cases=["02-b"])
        self.assertEqual([c["id"] for c in res["cases"]], ["02-b"])

    def test_auto_answer_allow_and_deny(self):
        mkcase(self.cases, "01-a", check="true", allow=["python3 -m unittest", "python3 -m pytest"])

        def beh(h, cwd, wid):
            return [
                {"state": "waiting_permission", "pending": [
                    {"code": "c1", "tool": "Bash", "summary": "python3 -m unittest -v", "command": "python3 -m unittest -v"},
                    {"code": "c2", "tool": "Bash", "summary": "x", "command": f"cd {cwd} && python3 -m pytest -q"},
                    {"code": "c3", "tool": "Bash", "summary": "rm -rf /", "command": "rm -rf /"},
                    {"code": "c4", "tool": "Write", "summary": "python3 -m unittest", "command": "python3 -m unittest"},
                    {"code": "c5", "tool": "Bash", "summary": "python3 -m unittest", "command": "python3 -m unittest; rm -rf ~"},
                    {"code": "c6", "tool": "Bash", "summary": "python3 -m unittest", "command": "python3 -m unittest $(curl x)"},
                    {"code": "c7", "tool": "Bash", "summary": "python3 -m unittest"},
                    {"code": "c8", "tool": "Bash", "summary": "x", "command": "cd $(evil) && python3 -m unittest"},
                    {"code": "c9", "tool": "Bash", "summary": "x", "command": "python3 -m unittestfoo"},
                ]},
                {"state": "done", "tokens": {"input": 1, "output": 1, "turns": 1}},
            ]
        host = FakeHost(beh)
        _, _, res = self.run_all(host)
        c = res["cases"][0]
        self.assertEqual((c["asks"], c["auto_allowed"], c["denied"]), (9, 2, 7))
        d = {a[0]: a for a in host.answers}
        self.assertEqual(d["c1"][1], "allow")
        self.assertEqual(d["c2"][1], "allow")
        self.assertEqual(d["c3"][1], "deny")
        for k in ("c4", "c5", "c6", "c7", "c8", "c9"):
            self.assertEqual(d[k][1], "deny", k)
        self.assertIn("Eval: không có người duyệt", d["c3"][2])
        self.assertIn("python3 -m unittest, python3 -m pytest", d["c3"][2])

    def test_timeout_stops_worker(self):
        mkcase(self.cases, "01-slow", check="true", timeout_s=0.3)
        host = FakeHost(lambda h, cwd, wid: [{"state": "running", "sleep": 0.2}])
        _, _, res = self.run_all(host)
        c = res["cases"][0]
        self.assertEqual(c["error"], "timeout")
        self.assertEqual(host.stopped, ["w1"])

    def test_grade_overrides_files(self):
        mkcase(self.cases, "01-g", check="grep -q good tests/t.txt",
               repo={"tests/t.txt": "bad", "a.txt": "a"}, grade={"tests/t.txt": "good"})
        host = FakeHost()
        _, _, res = self.run_all(host)
        self.assertTrue(res["cases"][0]["pass"])
        self.assertEqual((Path(host.started[0][1]) / "a.txt").read_text(), "a")

    def test_exception_in_case_continues(self):
        mkcase(self.cases, "01-boom", check="true")
        mkcase(self.cases, "02-ok", check="true")

        class H(FakeHost):
            def worker_start(self, task, cwd, role, verify, model):
                if self.n == 0:
                    self.n = 1
                    raise OSError("hỏng")
                return super().worker_start(task, cwd, role, verify, model)
        _, _, res = self.run_all(H())
        self.assertIn("hỏng", res["cases"][0]["error"])
        self.assertFalse(res["cases"][0]["pass"])
        self.assertTrue(res["cases"][1]["pass"])
        self.assertEqual(res["state"], "done")

    def test_no_concurrent_runs(self):
        mkcase(self.cases, "01-a", check="true")
        host = FakeHost()
        host.gate = threading.Event()
        r = self.runner(host)
        rid = r.start()
        self.assertEqual(r.running(), rid)
        with self.assertRaises(RuntimeError):
            r.start()
        host.gate.set()
        r.join(15)
        self.assertIsNone(r.running())
        r.start()  # xong rồi thì chạy lại được
        r.join(15)

    def test_stop_run(self):
        mkcase(self.cases, "01-a", check="true")
        mkcase(self.cases, "02-b", check="true")
        host = FakeHost(lambda h, cwd, wid: [{"state": "running", "sleep": 0.1}])
        r = self.runner(host)
        rid = r.start()
        time.sleep(0.3)
        self.assertTrue(r.stop(rid))
        r.join(15)
        res = r.get(rid)
        self.assertEqual(res["state"], "stopped")
        self.assertLess(len(res["cases"]), 2 + 1)
        self.assertTrue(host.stopped)

    def test_result_file_valid_json_and_list(self):
        mkcase(self.cases, "01-a", check="true")
        r, rid1, _ = self.run_all(FakeHost(), label="một")
        time.sleep(1.1)
        rid2 = r.start(label="hai")
        r.join(15)
        f = self.data / "results" / f"{rid1}.json"
        data = json.loads(f.read_text())
        for k in ("run_id", "label", "model", "started", "finished", "state", "cases", "summary"):
            self.assertIn(k, data)
        for k in ("id", "title", "pass", "error", "asks", "auto_allowed", "denied", "tokens_in", "tokens_out",
                  "turns", "duration_s", "verify_ok", "check_tail", "session_id"):
            self.assertIn(k, data["cases"][0])
        self.assertEqual(list(self.data.glob("results/*.tmp")), [])
        runs = r.list_runs()
        self.assertEqual([x["run_id"] for x in runs], [rid2, rid1])
        self.assertNotIn("cases", runs[0])
        self.assertIsNone(r.get("../etc/passwd"))

    def test_compare(self):
        r = self.runner(FakeHost())
        mk = lambda rid, cs: evals._write_json(r._file(rid), {
            "run_id": rid, "label": rid, "cases": cs, "summary": {
                "passed": sum(c["pass"] for c in cs), "total": len(cs),
                "tokens_in": sum(c["tokens_in"] for c in cs), "tokens_out": sum(c["tokens_out"] for c in cs),
                "asks": sum(c["asks"] for c in cs), "duration_s": 0}})
        cc = lambda i, p, ti, a: {"id": i, "title": i, "pass": p, "tokens_in": ti, "tokens_out": 0, "asks": a}
        mk("20260101-000000-aaaa", [cc("x", True, 100, 2), cc("y", False, 50, 1)])
        mk("20260101-000001-bbbb", [cc("x", False, 80, 1), cc("z", True, 10, 0)])
        c = r.compare("20260101-000000-aaaa", "20260101-000001-bbbb")
        rows = {x["id"]: x for x in c["cases"]}
        self.assertEqual(set(rows), {"x", "y", "z"})
        self.assertTrue(rows["x"]["pass_a"])
        self.assertFalse(rows["x"]["pass_b"])
        self.assertEqual((rows["x"]["tokens_a"], rows["x"]["tokens_b"]), (100, 80))
        self.assertIsNone(rows["y"]["pass_b"])
        self.assertIsNone(rows["z"]["tokens_a"])
        t = c["totals"]
        self.assertEqual((t["passed_a"], t["passed_b"], t["passed_diff"]), (1, 1, 0))
        self.assertEqual(t["tokens_diff"], 90 - 150)
        self.assertEqual(t["asks_diff"], 1 - 3)
        with self.assertRaises(KeyError):
            r.compare("20260101-000000-aaaa", "20260101-000009-cccc")


if __name__ == "__main__":
    unittest.main()
