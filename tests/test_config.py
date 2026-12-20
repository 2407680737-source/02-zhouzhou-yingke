import os
import json
from pathlib import Path
import tempfile
import unittest

from recorder_app.config import AppConfig, load_config, load_cookie, save_config, save_cookie
from recorder_app.runtime import SingleInstance


class ConfigTests(unittest.TestCase):
    def test_config_round_trip(self):
        with tempfile.TemporaryDirectory() as folder:
            config = AppConfig(link="https://www.platform.example.invalid/user/test", output_dir=folder)
            config.validate()
            save_config(config, Path(folder))
            self.assertEqual(load_config(Path(folder)), config)

    def test_invalid_config_falls_back(self):
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / "config.json").write_text('{"poll_seconds":"wrong"}', encoding="utf-8")
            self.assertEqual(load_config(Path(folder)), AppConfig())

    def test_existing_settings_enable_whole_recording_without_resetting_link(self):
        with tempfile.TemporaryDirectory() as folder:
            saved = {"link": "https://v.platform.example.invalid/old/", "output_dir": folder,
                     "segment_seconds": 600, "poll_seconds": 60, "auto_monitor": True}
            (Path(folder) / "config.json").write_text(json.dumps(saved), encoding="utf-8")
            config = load_config(Path(folder))
            self.assertTrue(config.single_file)
            self.assertEqual(config.link, saved["link"])
            self.assertEqual(config.output_dir, folder)
            self.assertEqual(config.poll_seconds, 60)

    @unittest.skipUnless(os.name == "nt", "Windows DPAPI")
    def test_cookie_dpapi_no_plaintext_and_delete(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)
            secret = "sessionid=EXAMPLE_COOKIE; key=EXAMPLE"
            save_cookie(secret, path)
            self.assertNotIn(b"EXAMPLE_COOKIE", (path / "cookie.dat").read_bytes())
            self.assertEqual(load_cookie(path), secret)
            save_cookie("", path)
            self.assertEqual(load_cookie(path), "")

    @unittest.skipUnless(os.name == "nt", "Windows mutex")
    def test_single_instance_mutex(self):
        first = SingleInstance("test-unique-mutex-123")
        second = SingleInstance("test-unique-mutex-123")
        try:
            self.assertFalse(first.already_running)
            self.assertTrue(second.already_running)
        finally:
            second.close()
            first.close()


if __name__ == "__main__":
    unittest.main()
