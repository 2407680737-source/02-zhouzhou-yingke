from pathlib import Path
import json
import subprocess
import sys
import unittest


class ProcessGuardTests(unittest.TestCase):
    def check_stop(self, extra):
        guard = Path(__file__).resolve().parents[1] / "recorder_app/process_guard.py"
        command = [sys.executable, "-u", "-c",
                   "import sys; print('ready',flush=True); print('stopped:'+sys.stdin.readline().strip(),flush=True)"]
        result = subprocess.run([sys.executable, str(guard)],
                                input=(json.dumps({"command": command}) + "\n" + extra).encode(),
                                capture_output=True, timeout=5)
        self.assertEqual(result.returncode, 0)
        self.assertIn(b"stopped:q", result.stdout)

    def test_gui_pipe_eof_stops_child(self):
        self.check_stop("")

    def test_explicit_stop_is_forwarded(self):
        self.check_stop("q\n")

    def test_malformed_request_never_echoes_private_input(self):
        guard = Path(__file__).resolve().parents[1] / "recorder_app/process_guard.py"
        result = subprocess.run([sys.executable, str(guard)], input=b"private-signed-url\n",
                                capture_output=True, timeout=5)
        self.assertEqual(result.returncode, 2)
        self.assertNotIn(b"private-signed-url", result.stdout + result.stderr)
