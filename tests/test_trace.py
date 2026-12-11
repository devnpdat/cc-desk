import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import tracing as tr  # noqa: E402


def asst(mid, blocks, ts, inp=10, cr=0, cc=0, out=5, model="claude-x"):
    return {"type": "assistant", "uuid": "u-" + mid + str(len(blocks)), "timestamp": ts,
            "message": {"id": mid, "model": model, "content": blocks,
                        "usage": {"input_tokens": inp, "cache_read_input_tokens": cr,
                                  "cache_creation_input_tokens": cc, "output_tokens": out}}}


def tu(tid, name, **inp):
    return {"type": "tool_use", "id": tid, "name": name, "input": inp}


def result(tid, text):
    return {"type": "user", "message": {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": tid, "content": text}]}}


def ts(sec):
    return "2026-12-01T10:%02d:%02dZ" % (sec // 60, sec % 60)


class TraceTest(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.dir = Path(self.td.name)

    def tearDown(self):
        self.td.cleanup()

    def write(self, lines, name="s1.jsonl", raw=None):
        p = self.dir / name
        body = raw if raw is not None else "\n".join(json.dumps(x) if not isinstance(x, str) else x for x in lines)
        p.write_text(body, encoding="utf-8")
        return p

    def test_empty_and_corrupt(self):
        t = tr.trace(self.write([], raw=""))
        self.assertEqual(t["totals"]["steps"], 0)
        self.assertEqual(t["advice"], [])
        t = tr.trace(self.write(["{bad json", "", asst("m1", [tu("a", "Read", file_path="/x")], ts(0)), "[1,2]", "{"]))
        self.assertEqual(t["totals"]["steps"], 1)
        self.assertEqual(tr.trace(self.dir / "missing.jsonl")["totals"]["steps"], 0)

    def test_merge_by_message_id_and_tool_result(self):
        p = self.write([
            asst("m1", [{"type": "text", "text": "hi"}], ts(0), inp=5, cr=100, cc=20, out=7),
            asst("m1", [tu("t1", "Read", file_path="/a.py", offset=10)], ts(0), inp=5, cr=100, cc=20, out=7),
            result("t1", "x" * 123),
            asst("m2", [tu("t2", "Bash", command="ls")], ts(12), inp=1, cr=200, out=3),
            result("t2", [{"type": "text", "text": "ab"}, {"type": "text", "text": "cde"}]),
            asst("m3", [{"type": "text", "text": "xong"}], ts(15), inp=1, out=2),
        ])
        t = tr.trace(p)
        self.assertEqual(t["session_id"], "s1")
        self.assertEqual(t["model"], "claude-x")
        s = t["steps"]
        self.assertEqual([x["tool"] for x in s], ["Read", "Bash", "text"])
        self.assertEqual(s[0]["in_tokens"], 125)  # usage tính 1 lần
        self.assertEqual(s[0]["cache_read"], 100)
        self.assertEqual(s[0]["out_tokens"], 7)
        self.assertEqual(s[0]["result_chars"], 123)
        self.assertEqual(s[0]["summary"], "/a.py offset=10")
        self.assertEqual(s[1]["result_chars"], 5)
        self.assertEqual(s[1]["dt_s"], 12)
        self.assertEqual(s[2]["dt_s"], 3)
        self.assertEqual(s[2]["summary"], "xong")
        tt = t["totals"]
        self.assertEqual(tt["in_tokens"], 125 + 201 + 1)
        self.assertEqual(tt["out_tokens"], 12)
        self.assertEqual(tt["duration_s"], 15)
        self.assertEqual(tt["avg_context"], (125 + 201 + 1) // 3)
        self.assertEqual(t["by_tool"][0]["tool"], "Read")
        self.assertEqual(t["top_results"][0]["i"], 1)

    def test_multiple_tool_use_in_one_message(self):
        p = self.write([
            asst("m1", [tu("a", "Read", file_path="/a"), tu("b", "Grep", pattern="foo"),
                        tu("c", "Edit", file_path="/c")], ts(0), inp=50, cr=1000, out=9),
            result("a", "1"), result("b", "22"), result("c", "333"),
        ])
        t = tr.trace(p)
        s = t["steps"]
        self.assertEqual([x["in_tokens"] for x in s], [1050, 0, 0])
        self.assertEqual([x["out_tokens"] for x in s], [9, 0, 0])
        self.assertEqual([x["result_chars"] for x in s], [1, 2, 3])
        self.assertEqual(s[1]["summary"], "foo")
        self.assertEqual(t["totals"]["in_tokens"], 1050)
        self.assertEqual(t["totals"]["avg_context"], 1050)

    def test_compactions(self):
        p = self.write([
            {"type": "system", "subtype": "compact_boundary"},
            {"type": "system", "subtype": "stop_hook_summary"},
            {"type": "system", "subtype": "compact_boundary"},
        ])
        self.assertEqual(tr.trace(p)["totals"]["compactions"], 2)

    def bash_steps(self, cmds):
        lines = []
        for n, c in enumerate(cmds):
            lines.append(asst("m%d" % n, [tu("t%d" % n, "Bash", command=c)], ts(n)))
        return tr.trace(self.write(lines))

    def test_advice_bash_read(self):
        t = self.bash_steps(["cat a", "cd /x && grep y z", "head -5 f", "ls"])
        self.assertTrue(any("Read/Grep/Glob" in a and "4" in a for a in t["advice"]))
        t = self.bash_steps(["cat a", "grep y z", "head -5 f"])  # đúng 3: chưa bắn
        self.assertFalse(any("Read/Grep/Glob" in a for a in t["advice"]))
        t = self.bash_steps(["git status", "pytest", "npm test", "make", "docker ps"])
        self.assertEqual(t["advice"], [])

    def test_advice_big_result(self):
        p = self.write([asst("m1", [tu("a", "Read", file_path="/big.log")], ts(0)), result("a", "x" * 20001)])
        t = tr.trace(p)
        self.assertTrue(any("offset/limit" in a and "Read" in a and "/big.log" in a for a in t["advice"]))
        p = self.write([asst("m1", [tu("a", "Read", file_path="/big.log")], ts(0)), result("a", "x" * 20000)])
        self.assertFalse(any("offset/limit" in a for a in tr.trace(p)["advice"]))

    def test_advice_avg_context(self):
        p = self.write([asst("m1", [tu("a", "Glob", pattern="*")], ts(0), inp=1, cr=60000)])
        self.assertTrue(any("compact" in a for a in tr.trace(p)["advice"]))
        p = self.write([asst("m1", [tu("a", "Glob", pattern="*")], ts(0), inp=0, cr=60000)])
        self.assertFalse(any("compact" in a for a in tr.trace(p)["advice"]))

    def test_advice_reread(self):
        def run(n):
            return tr.trace(self.write([asst("m%d" % i, [tu("t%d" % i, "Read", file_path="/same.py", offset=i)], ts(i))
                                        for i in range(n)]))
        self.assertTrue(any("/same.py" in a and "3 lần" in a for a in run(3)["advice"]))
        self.assertFalse(any("Đọc lại" in a for a in run(2)["advice"]))

    def test_advice_bash_write(self):
        for cmd in ["cat > f.txt <<'EOF'\nhi\nEOF", "python3 -c \"open('a','w').write('x')\"", "sed -i '' 's/a/b/' f"]:
            t = self.bash_steps([cmd])
            self.assertTrue(any("Edit/Write" in a for a in t["advice"]), cmd)
            self.assertFalse(any("Read/Grep/Glob" in a for a in t["advice"]), cmd)
        t = self.bash_steps(["python3 -c \"print(open('a').read())\"", "sed -n 1,5p f"])
        self.assertFalse(any("Edit/Write" in a for a in t["advice"]))

    def test_summary(self):
        t = tr.trace(self.write([asst("m1", [tu("a", "Bash", command="x" * 300)], ts(0))]))
        self.assertEqual(len(t["steps"][0]["summary"]), 120)
        s = tr.summary(t)
        self.assertNotIn("steps", s)
        self.assertIn("totals", s)
        self.assertIn("advice", s)

    def test_find_session(self):
        (self.dir / "proj-a").mkdir()
        f = self.dir / "proj-a" / "abc-123.jsonl"
        f.write_text("")
        self.assertEqual(tr.find_session("abc-123", self.dir), f)
        self.assertIsNone(tr.find_session("nope", self.dir))
        self.assertIsNone(tr.find_session("../x", self.dir))
        self.assertIsNone(tr.find_session("", self.dir))
        self.assertIsNone(tr.find_session("abc-123", self.dir / "missing"))


if __name__ == "__main__":
    unittest.main()
