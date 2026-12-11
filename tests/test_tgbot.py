"""Bot Telegram riêng + chạy tiếp phiên nhân viên Kiro (29/11). Chạy: python3 -m unittest tests.test_tgbot -v"""
import importlib.util
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def load_app(home):
    os.environ["HOME"] = home
    spec = importlib.util.spec_from_file_location("ccd_app_tg", ROOT / "app.py")
    m = importlib.util.module_from_spec(spec)
    sys.modules["ccd_app_tg"] = m
    spec.loader.exec_module(m)
    return m


class TgBot(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.home = tempfile.mkdtemp()
        cls.app = load_app(cls.home)

    def setUp(self):
        a = self.app
        self.calls, self.sent = [], []
        a.CFG["telegram_bot"] = {"chat_id": "-1001234567890", "token": "TEST"}
        a.CODES.clear()
        a.CODES["a1b2"] = {"kind": "ask", "rid": "r1", "request_id": "q1", "at": time.time()}
        a.CODES["c3d4"] = {"kind": "reply", "session_id": "s" * 8, "at": time.time()}
        self._orig = (a.mcp_call, a.mcp_reply, a.tg_send)
        # webpush nạp 1 lần cho cả bộ test (có thể lúc HOME còn là thư mục thật) → dùng prefs/subs tạm, không đọc pref Telegram thật
        self._wp = (a.webpush.PREFS_FILE, a.webpush.SUBS_FILE)
        a.webpush.PREFS_FILE, a.webpush.SUBS_FILE = Path(self.home) / "push-prefs.json", Path(self.home) / "push-subs.json"
        a.mcp_call = lambda n, x: self.calls.append((n, x)) or {"ok": True}
        a.mcp_reply = lambda c, m: self.calls.append(("reply", c, m)) or {"session_id": "ssssssss"}
        a.tg_send = lambda t, reply_to=None: self.sent.append(t)

    def tearDown(self):
        self.app.mcp_call, self.app.mcp_reply, self.app.tg_send = self._orig
        self.app.webpush.PREFS_FILE, self.app.webpush.SUBS_FILE = self._wp

    def msg(self, text, chat="-1001234567890", quoted=None, age=0):
        m = {"chat": {"id": int(chat)}, "from": {"id": 1, "is_bot": False}, "text": text, "message_id": 9,
             "date": time.time() - age}
        if quoted:
            m["reply_to_message"] = {"text": quoted}
        return m

    def test_ok_always_no(self):
        a = self.app
        a.tg_handle(self.msg("ok a1b2"))
        a.tg_handle(self.msg("/always@cc_desk_bot a1b2"))
        a.tg_handle(self.msg("no a1b2 đừng xoá file"))
        self.assertEqual([c[1]["decision"] for c in self.calls], ["allow", "always", "deny"])
        self.assertEqual(self.calls[2][1]["message"], "đừng xoá file")

    def test_reply_by_code_and_by_quote(self):
        a = self.app
        a.tg_handle(self.msg("reply c3d4 làm tiếp phần 2"))
        a.tg_handle(self.msg("sửa thêm test", quoted="✅ [ccd:c3d4] web xong"))
        a.tg_handle(self.msg("ok", quoted="🔐 [ccd:a1b2] web · Bash: ls"))
        self.assertEqual(self.calls[0], ("reply", "c3d4", "làm tiếp phần 2"))
        self.assertEqual(self.calls[1], ("reply", "c3d4", "sửa thêm test"))
        self.assertEqual(self.calls[2][1]["decision"], "allow")

    def test_ignores_other_chat_old_and_chatter(self):
        a = self.app
        self.assertIsNone(a.tg_handle(self.msg("ok a1b2", chat="-100")))
        self.assertIsNone(a.tg_handle(self.msg("ok a1b2", age=3600)))
        a.TG_BOT["last_code"] = ""
        self.assertIn("Chưa có phiên", a.tg_handle(self.msg("chào cả nhà")))
        self.assertEqual(self.calls, [])
        self.assertIn("Lệnh", a.tg_command("/help"))

    def test_free_text_goes_to_latest_notified_session(self):
        a = self.app
        a.notify("✅ [ccd:c3d4] cc-desk xong")
        time.sleep(0.1)
        out = a.tg_handle(self.msg("làm bot mình thôi"))
        self.assertEqual(self.calls, [("reply", "c3d4", "làm bot mình thôi")])
        self.assertIn("đã gửi vào phiên", out)
        self.assertEqual(a.tg_command("/status@x") is not None, True)
        a.TG_BOT["last_code"] = ""

    def test_reply_codes_survive_restart(self):
        a = self.app
        c = a.new_code("reply", session_id="e" * 8, cwd="/tmp")
        a.notify(f"✅ [ccd:{c}] xong")
        time.sleep(0.1)
        a.CODES.clear()
        a.TG_BOT["last_code"] = ""
        a.load_codes()  # như lúc main() chạy lại
        self.assertEqual(a.CODES[c]["session_id"], "e" * 8)
        self.assertEqual(a.TG_BOT["last_code"], c)
        a.notify("🔐 [ccd:a1b2] xin quyền")  # mã hỏi quyền không chiếm chỗ phiên gần nhất
        a.tg_handle(self.msg("làm tiếp"))
        self.assertEqual(self.calls, [("reply", c, "làm tiếp")])
        a.TG_BOT["last_code"] = ""

    def test_web_token_persists_and_ask_waits_for_web(self):
        a = self.app
        b = load_app(self.home)  # như khởi động lại
        self.assertEqual(a.TOKEN, b.TOKEN)
        sys.modules["ccd_app_tg"] = a

        class P:
            def poll(self):
                return None

        class J:
            ask_codes, tg_sent, proc, source, pipe, rid = {}, set(), P(), "mcp", "", "r9"

            def project(self):
                return "x"
        a.ASK_TG_DELAY = 0.2
        j = J()
        a.on_ask(j, "q9", {"tool_name": "Bash", "input": {"command": "ls"}})
        j.ask_codes.pop("q9")  # anh duyệt trên web trước khi hết giờ chờ
        time.sleep(0.4)
        self.assertEqual(self.sent, [])
        a.on_ask(j, "q10", {"tool_name": "Bash", "input": {"command": "ls"}})
        time.sleep(0.4)
        self.assertEqual(len(self.sent), 1)
        self.assertIn("🔐", self.sent[0])

    def test_reply_to_ask_code_is_rejected(self):
        out = self.app.tg_command("reply a1b2 abc")
        self.assertIn("câu hỏi quyền", out)
        self.assertEqual(self.calls, [])

    def test_allowed_users(self):
        a = self.app
        a.CFG["telegram_bot"]["allowed_users"] = ["2"]
        self.assertIsNone(a.tg_handle(self.msg("ok a1b2")))
        self.assertEqual(self.calls, [])

    def test_notify_uses_bot_when_ready(self):
        e = self.app.notify("xin chào")
        time.sleep(0.2)
        self.assertEqual(e["via"], "bot")
        self.assertEqual(self.sent, ["xin chào"])


class WorkerSessionFromWeb(unittest.TestCase):
    def test_typing_into_kiro_session_runs_as_worker(self):
        a = TgBot.app if hasattr(TgBot, "app") else load_app(tempfile.mkdtemp())
        sid = "32dc05ae-5c2e-4174-a310-7bad0ad6e338"
        a.WORKER_SESSIONS[sid] = {"model": "kr/claude-sonnet-5.5", "role": "coder", "mode": "acceptEdits"}
        seen = {}

        class Stop(Exception):
            pass

        real = a.subprocess.Popen

        def fake_popen(cmd, *args, **kw):
            if cmd[0] != "claude":  # git rev-parse… của worker_system
                return real(cmd, *args, **kw)
            seen["cmd"], seen["env"] = cmd, kw["env"]
            raise Stop

        orig = (a.subprocess.Popen, a.claude_bin, a.worker_env)
        a.subprocess.Popen, a.claude_bin = fake_popen, lambda: "claude"
        a.worker_env = lambda: {"ANTHROPIC_BASE_URL": "http://localhost:20128"}
        try:
            with self.assertRaises(Stop):
                a.start_run({"prompt": "x", "session_id": sid, "cwd": "/tmp"}, "web")
            self.assertIn("kr/claude-sonnet-5.5", seen["cmd"])
            self.assertEqual(seen["env"].get("ANTHROPIC_BASE_URL"), "http://localhost:20128")
            with self.assertRaises(Stop):  # chọn hẳn sonnet → tài khoản Claude
                a.start_run({"prompt": "x", "session_id": sid, "cwd": "/tmp", "model": "sonnet"}, "web")
            self.assertNotIn("kr/claude-sonnet-5.5", seen["cmd"])
            self.assertNotEqual(seen["env"].get("ANTHROPIC_BASE_URL"), "http://localhost:20128")
        finally:
            a.subprocess.Popen, a.claude_bin, a.worker_env = orig


if __name__ == "__main__":
    unittest.main()
