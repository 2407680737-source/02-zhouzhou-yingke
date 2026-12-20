from pathlib import Path
import struct
import tempfile
import unittest

from scripts.macho_inspect import inspect, ARM64


class MachOInspectorTests(unittest.TestCase):
    def test_detects_minimum_system_and_signature_without_executing(self):
        header = struct.pack("<8I", 0xfeedfacf, ARM64, 0, 2, 2, 40, 0, 0)
        version = struct.pack("<6I", 0x32, 24, 1, 0x000c0000, 0x000f0000, 0)
        signature = struct.pack("<4I", 0x1d, 16, 100, 10)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "fixture"
            path.write_bytes(header + version + signature)
            result = inspect(path)
            self.assertEqual(result["architectures"], [ARM64])
            self.assertEqual(result["minimum_macos"], (12, 0, 0))
            self.assertTrue(result["has_code_signature"])

    def test_rejects_invalid_load_command_size(self):
        header = struct.pack("<8I", 0xfeedfacf, ARM64, 0, 2, 1, 8, 0, 0)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "fixture"
            path.write_bytes(header + struct.pack("<2I", 0x32, 0))
            with self.assertRaises(ValueError):
                inspect(path)
