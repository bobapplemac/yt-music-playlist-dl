import os
import pty
import select
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

import common

MAIN = Path(common.__file__).with_name("main.py")
HEADERS = (
    b"authorization: SAPISIDHASH synthetic_auth_value\n"
    b"cookie: __Secure-3PAPISID=synthetic_cookie_value\n"
    b"x-goog-authuser: 0\n"
    b"x-origin: https://music.youtube.com\n"
)


class BrowserPasteTests(unittest.TestCase):
    def start(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        data = Path(temporary.name)
        terminal, stdin = pty.openpty()
        self.addCleanup(os.close, terminal)
        try:
            process = subprocess.Popen(
                [sys.executable, str(MAIN), "auth"],
                env=os.environ | {"DATA_DIR": str(data), "KUMA_ENABLED": "false"},
                stdin=stdin, stdout=stdin, stderr=stdin,
            )
        finally:
            os.close(stdin)

        def finish():
            if process.poll() is None:
                process.kill()
                process.wait()

        self.addCleanup(finish)
        output = bytearray()
        self.wait_for(terminal, output, b"Ctrl+C cancels.")
        return process, terminal, output, data / "browser.json"

    def wait_for(self, terminal, output, marker):
        deadline = time.monotonic() + 5
        while marker not in output and time.monotonic() < deadline:
            if select.select([terminal], [], [], 0.1)[0]:
                try:
                    output.extend(os.read(terminal, 4096))
                except OSError:
                    break
        self.assertIn(marker, output)

    def test_paste_shows_receipt_and_saves_only_after_enter(self):
        process, terminal, output, auth = self.start()
        os.write(terminal, b"\x1b[200~" + HEADERS + b"\x1b[201~")
        self.wait_for(terminal, output, b"Press Enter to save")
        self.assertIn(b"Found authorization, cookie, x-goog-authuser, and origin.", output)
        self.assertFalse(auth.exists())
        os.write(terminal, b"\r")
        self.wait_for(terminal, output, b"Browser credential file saved.")
        self.assertEqual(process.wait(timeout=5), 0)
        self.assertEqual(auth.stat().st_mode & 0o777, 0o600)
        self.assertNotIn(b"synthetic_cookie_value", output)
        self.assertNotIn(b"synthetic_auth_value", output)

    def test_plain_terminal_uses_blank_line_enter(self):
        process, terminal, output, auth = self.start()
        os.write(terminal, HEADERS + b"\r")
        self.wait_for(terminal, output, b"Browser credential file saved.")
        self.assertEqual(process.wait(timeout=5), 0)
        self.assertTrue(auth.exists())
        self.assertNotIn(b"synthetic_cookie_value", output)

    def test_incomplete_paste_names_missing_headers_without_saving(self):
        process, terminal, output, auth = self.start()
        os.write(terminal, b"\x1b[200~cookie: synthetic_cookie_value\x1b[201~")
        self.wait_for(terminal, output, b"Missing required headers: authorization")
        self.assertEqual(process.wait(timeout=5), 1)
        self.assertFalse(auth.exists())
        self.assertNotIn(b"synthetic_cookie_value", output)
