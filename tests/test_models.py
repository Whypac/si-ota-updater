"""Tests for firmware validation and core models."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from si_ota_updater.models import (
    FirmwareValidationError,
    OtaProgress,
    OtaStage,
    load_firmware,
)


class TestFirmwareLoader(unittest.TestCase):
    def test_load_valid_gbl(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            fw_file = Path(tmpdir) / "app.gbl"
            payload = b"\xeb\x17\xa6\x03" + b"\xaa" * 64
            fw_file.write_bytes(payload)

            image = load_firmware(fw_file)
            self.assertEqual(image.size, len(payload))
            self.assertEqual(image.data, payload)
            self.assertEqual(image.path, fw_file)

    def test_reject_nonexistent_file(self) -> None:
        with self.assertRaises(FirmwareValidationError):
            load_firmware("non_existent_firmware.gbl")

    def test_reject_wrong_extension(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            fw_file = Path(tmpdir) / "app.bin"
            fw_file.write_bytes(b"\x01\x02\x03")
            with self.assertRaises(FirmwareValidationError):
                load_firmware(fw_file)

    def test_reject_empty_gbl(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            fw_file = Path(tmpdir) / "empty.gbl"
            fw_file.write_bytes(b"")
            with self.assertRaises(FirmwareValidationError):
                load_firmware(fw_file)

    def test_progress_percent(self) -> None:
        p = OtaProgress(
            device_address="AA:BB:CC:DD:EE:FF",
            device_name="Test",
            stage=OtaStage.TRANSFERRING,
            bytes_sent=50,
            total_bytes=200,
        )
        self.assertAlmostEqual(p.percent, 25.0)


if __name__ == "__main__":
    unittest.main()
