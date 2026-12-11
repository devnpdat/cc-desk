"""Test uicheck.py với Chrome headless thật + http.server local (bỏ qua nếu máy không có Chrome)."""
import io
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import uicheck  # noqa: E402


class Quiet(SimpleHTTPRequestHandler):
    def log_message(self, *a):
        pass


@unittest.skipUnless(uicheck.find_chrome(), "không có Chrome")
class T(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.mkdtemp()
        (Path(cls.dir) / "bad.html").write_text('<h1>x</h1><script>console.error("boom");fetch("/nope.js");null.x</script>')
        (Path(cls.dir) / "ok.html").write_text("<h1>Xin chao</h1>")
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), partial(Quiet, directory=cls.dir))
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.srv.server_address[1]}"
        cls.shots = []

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        for p in cls.shots:
            Path(p).unlink(missing_ok=True)

    def run_ui(self, *args):
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = uicheck.main(list(args))
        out = buf.getvalue()
        self.shots += [ln[5:].strip() for ln in out.splitlines() if ln.startswith("ảnh: ")]
        return rc, out

    def test_errors_detected(self):
        rc, out = self.run_ui(self.base + "/bad.html", "--wait", "1")
        self.assertEqual(rc, 1, out)
        self.assertIn("console.error: boom", out)
        self.assertIn("HTTP 404", out)
        self.assertIn("JS exception", out)
        self.assertNotIn("favicon", out)
        self.assertTrue(Path(self.shots[-1]).stat().st_size > 1000)

    def test_pass_expect_and_allow(self):
        rc, out = self.run_ui(self.base + "/ok.html", "--expect", "Xin chao", "--wait", "0.5")
        self.assertEqual(rc, 0, out)
        self.assertIn("UICHECK: PASS", out)
        rc, out = self.run_ui(self.base + "/ok.html", "--expect", "khong co", "--wait", "0.5")
        self.assertEqual(rc, 1)
        rc, out = self.run_ui(self.base + "/bad.html", "--allow", "boom|nope|exception|TypeError", "--wait", "1")
        self.assertEqual(rc, 0, out)

    def test_non_local_refused(self):
        rc, out = self.run_ui("https://example.com")
        self.assertEqual(rc, 2)
        self.assertIn("Chỉ mở trang local", out)


if __name__ == "__main__":
    unittest.main()
