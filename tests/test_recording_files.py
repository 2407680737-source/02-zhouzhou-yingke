from pathlib import Path
import tempfile
import unittest

from studio_app.core import Studio
from studio_app.settings import Settings, Channel
from studio_app.bridge import Bridge


class RecordingFilesTests(unittest.TestCase):
    def test_only_final_mp4s_are_listed(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            channel = Channel("主播", "https://live.platform.example.invalid/example")
            studio = Studio(Settings(str(root), [channel]), root / "settings")
            output = studio.output_for(channel)
            session = output / "old-session"
            session.mkdir(parents=True)
            (output / "主播_2026-10-27.mp4").write_bytes(b"final")
            (session / ".part_00000.tmp.mp4").write_bytes(b"audio-only-temp")
            (session / "part_00000.ts").write_bytes(b"recovery")
            (session / ".session.json").write_text("{}")
            bridge = Bridge(studio)
            bridge.refreshFiles()
            self.assertEqual([item["fileName"] for item in bridge.recentFiles], ["主播_2026-10-27.mp4"])
