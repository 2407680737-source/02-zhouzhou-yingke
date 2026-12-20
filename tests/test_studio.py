import tempfile
from pathlib import Path
import unittest

from studio_app.core import Studio
from studio_app.settings import Channel, Settings, load_settings, save_settings


class StudioTests(unittest.TestCase):
    def test_eight_channels_persist_without_private_stream_state(self):
        with tempfile.TemporaryDirectory() as folder:
            destination = Path(folder)
            settings = Settings(folder, [Channel(f"主播{i}", f"https://live.platform.example.invalid/test{i}") for i in range(8)])
            save_settings(settings, destination)
            loaded = load_settings(destination)
            self.assertEqual(len(loaded.channels), 8)
            self.assertEqual(loaded.channels[7].link, settings.channels[7].link)
            self.assertNotIn("Cookie", (destination / "settings.json").read_text(encoding="utf-8"))

    def test_capacity_duplicates_and_per_channel_paths(self):
        with tempfile.TemporaryDirectory() as folder:
            studio = Studio(Settings(folder), Path(folder) / "settings")
            first = studio.add("示例主播", "https://v.platform.example.invalid/test000/")
            with self.assertRaisesRegex(ValueError, "已经"):
                studio.add("重复", "https://v.platform.example.invalid/test000/")
            for i in range(1, 8):
                studio.add("同名主播", f"https://v.platform.example.invalid/test{i:03}/")
            self.assertEqual(len({studio.output_for(c) for c in studio.settings.channels}), 8)
            with self.assertRaisesRegex(ValueError, "8"):
                studio.add("第九位", "https://v.platform.example.invalid/test009/")
            studio.remove(first)
            self.assertEqual(len(studio.snapshot()), 7)

    def test_malformed_saved_channels_do_not_escape_destination(self):
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / "settings.json").write_text('{"channels":[{"id":"../../evil","name":"x","link":"x"}]}')
            settings = load_settings(Path(folder))
            self.assertEqual(settings.channels, [])


if __name__ == "__main__":
    unittest.main()
