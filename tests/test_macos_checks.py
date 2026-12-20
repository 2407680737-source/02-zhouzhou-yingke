import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from studio_app.macos_checks import run_checks


class MacComponentCheckTests(unittest.TestCase):
    def test_macos_check_rejects_offline_only_ffmpeg(self):
        outputs = [b"Supported file protocols:\nInput:\nfile\npipe\nOutput:\nfile\n", b"ffprobe 9.0.2", b"v22.23.4"]
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "check.json"
            with patch("studio_app.macos_checks.sys.platform", "darwin"), \
                 patch("studio_app.macos_checks.platform.machine", return_value="arm64"), \
                 patch("studio_app.macos_checks.subprocess.run", side_effect=[subprocess.CompletedProcess([], 0, value, b"") for value in outputs]):
                result = run_checks(target)
            self.assertFalse(result["passed"])
            self.assertFalse(result["checks"]["ffmpeg"]["network_protocols"]["https"])
            self.assertNotIn("Cookie", target.read_text())

    def test_macos_check_accepts_required_network_protocols(self):
        outputs = [b"Input:\nfile\nhttp\nhttps\ntcp\ntls\nOutput:\nfile\n", b"ffprobe 9.0.2", b"v22.23.4"]
        with tempfile.TemporaryDirectory() as folder:
            with patch("studio_app.macos_checks.sys.platform", "darwin"), \
                 patch("studio_app.macos_checks.platform.machine", return_value="arm64"), \
                 patch("studio_app.macos_checks.subprocess.run", side_effect=[subprocess.CompletedProcess([], 0, value, b"") for value in outputs]):
                self.assertTrue(run_checks(Path(folder) / "check.json")["passed"])
