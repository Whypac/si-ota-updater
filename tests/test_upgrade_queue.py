"""Unit tests for SequentialUpgradeQueue."""

from __future__ import annotations

import asyncio
import unittest
from pathlib import Path
from typing import Optional

from si_ota_updater.models import (
    FirmwareImage,
    OtaCancelledError,
    OtaProgress,
    OtaStage,
    OtaTransferError,
    ScannedDevice,
)
from si_ota_updater.ota_protocol import ProgressCallback
from si_ota_updater.upgrade_queue import SequentialUpgradeQueue


class FakeUpgrader:
    """Scripted upgrader that records execution order and can simulate failures."""

    def __init__(self, fail_addresses: Optional[set[str]] = None) -> None:
        self.fail_addresses = fail_addresses or set()
        self.order: list[str] = []

    async def upgrade(
        self,
        device: ScannedDevice,
        firmware: FirmwareImage,
        progress_cb: Optional[ProgressCallback] = None,
        cancel_event: Optional[asyncio.Event] = None,
    ) -> None:
        self.order.append(device.address)
        if cancel_event is not None and cancel_event.is_set():
            raise OtaCancelledError("cancelled")
        if progress_cb is not None:
            progress_cb(
                OtaProgress(
                    device_address=device.address,
                    device_name=device.display_name,
                    stage=OtaStage.TRANSFERRING,
                    bytes_sent=firmware.size,
                    total_bytes=firmware.size,
                )
            )
        if device.address in self.fail_addresses:
            raise OtaTransferError(f"failed on {device.address}")


class TestSequentialUpgradeQueue(unittest.IsolatedAsyncioTestCase):
    async def test_continues_on_failure_by_default(self) -> None:
        devices = [
            ScannedDevice(address="AA:01", name="Dev1"),
            ScannedDevice(address="AA:02", name="Dev2"),
            ScannedDevice(address="AA:03", name="Dev3"),
        ]
        fw = FirmwareImage(path=Path("app.gbl"), data=b"\x00" * 64)
        fake = FakeUpgrader(fail_addresses={"AA:02"})
        queue = SequentialUpgradeQueue(upgrader=fake, inter_device_delay=0.0, stop_on_error=False)  # type: ignore[arg-type]

        results = await queue.run(devices, fw)

        self.assertEqual(fake.order, ["AA:01", "AA:02", "AA:03"])
        self.assertEqual([r.success for r in results], [True, False, True])

    async def test_stop_on_error_halts_remaining(self) -> None:
        devices = [
            ScannedDevice(address="AA:01", name="Dev1"),
            ScannedDevice(address="AA:02", name="Dev2"),
            ScannedDevice(address="AA:03", name="Dev3"),
        ]
        fw = FirmwareImage(path=Path("app.gbl"), data=b"\x00" * 64)
        fake = FakeUpgrader(fail_addresses={"AA:02"})
        queue = SequentialUpgradeQueue(upgrader=fake, inter_device_delay=0.0, stop_on_error=True)  # type: ignore[arg-type]

        results = await queue.run(devices, fw)

        self.assertEqual(fake.order, ["AA:01", "AA:02"])
        self.assertEqual(len(results), 2)
        self.assertTrue(results[0].success)
        self.assertFalse(results[1].success)

    async def test_cancel_skips_remaining_devices(self) -> None:
        devices = [
            ScannedDevice(address="AA:01", name="Dev1"),
            ScannedDevice(address="AA:02", name="Dev2"),
        ]
        fw = FirmwareImage(path=Path("app.gbl"), data=b"\x00" * 64)
        fake = FakeUpgrader()
        cancel_event = asyncio.Event()
        queue = SequentialUpgradeQueue(upgrader=fake, inter_device_delay=0.0)  # type: ignore[arg-type]

        def _on_finished(_res: object) -> None:
            cancel_event.set()

        results = await queue.run(
            devices,
            fw,
            device_finished_cb=_on_finished,
            cancel_event=cancel_event,
        )

        self.assertEqual(fake.order, ["AA:01"])
        self.assertTrue(results[0].success)
        self.assertTrue(results[1].cancelled)


if __name__ == "__main__":
    unittest.main()
