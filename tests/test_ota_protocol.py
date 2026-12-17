"""Unit tests for Silicon Labs Bluetooth AppLoader OTA DFU state machine."""

from __future__ import annotations

import asyncio
import unittest
from pathlib import Path
from typing import Any, Callable, Optional

from si_ota_updater.ble_adapter import BleCharacteristicInfo
from si_ota_updater.models import (
    DfuRebootTimeoutError,
    FirmwareImage,
    OTA_CONTROL_BEGIN,
    OTA_CONTROL_CHAR_UUID,
    OTA_CONTROL_END,
    OTA_DATA_CHAR_UUID,
    OtaCancelledError,
    OtaProgress,
    OtaServiceNotFoundError,
    OtaStage,
    OtaTransferError,
    ScannedDevice,
)
from si_ota_updater.ota_protocol import OtaConfig, SiliconLabsOtaUpgrader


class FakeBleClient:
    """In-memory mock BLE client for testing AppLoader OTA flows."""

    def __init__(
        self,
        address: str,
        characteristics: dict[str, BleCharacteristicInfo],
        mtu: int = 247,
        disconnected_callback: Optional[Callable[[Any], None]] = None,
        disconnect_on_control_begin: bool = False,
        fail_after_data_writes: Optional[int] = None,
    ) -> None:
        self.address = address
        self._chars = {k.lower(): v for k, v in characteristics.items()}
        self._mtu = mtu
        self._disconnected_callback = disconnected_callback
        self._disconnect_on_control_begin = disconnect_on_control_begin
        self._fail_after_data_writes = fail_after_data_writes
        self._connected = False
        self.writes: list[tuple[str, bytes, bool]] = []
        self._data_write_count = 0

    @property
    def is_connected(self) -> bool:
        return self._connected

    @property
    def mtu_size(self) -> int:
        return self._mtu

    async def connect(self, timeout: float = 15.0) -> None:
        self._connected = True

    async def disconnect(self) -> None:
        was_connected = self._connected
        self._connected = False
        if was_connected and self._disconnected_callback is not None:
            self._disconnected_callback(self)

    def get_characteristic(self, uuid: str) -> Optional[BleCharacteristicInfo]:
        return self._chars.get(uuid.lower())

    async def write_gatt_char(self, uuid: str, data: bytes, response: bool = True) -> None:
        uuid_l = uuid.lower()
        self.writes.append((uuid_l, data, response))

        if uuid_l == OTA_CONTROL_CHAR_UUID and data == OTA_CONTROL_BEGIN and self._disconnect_on_control_begin:
            await self.disconnect()
            return

        if uuid_l == OTA_DATA_CHAR_UUID:
            self._data_write_count += 1
            if (
                self._fail_after_data_writes is not None
                and self._data_write_count > self._fail_after_data_writes
            ):
                await self.disconnect()
                raise RuntimeError("Simulated BLE disconnect during transfer")


class FakeBleBackend:
    """Mock BLE backend returning scripted FakeBleClient instances."""

    def __init__(
        self,
        clients_factory: list[Callable[[str, Optional[Callable[[Any], None]]], FakeBleClient]],
        rescan_device: Optional[ScannedDevice] = None,
    ) -> None:
        self._factories = list(clients_factory)
        self._rescan_device = rescan_device
        self.created_clients: list[FakeBleClient] = []

    async def scan(self, timeout: float = 5.0) -> list[ScannedDevice]:
        return []

    async def find_device_by_address(
        self, address: str, timeout: float = 15.0
    ) -> Optional[ScannedDevice]:
        return self._rescan_device

    def create_client(
        self,
        address: str,
        disconnected_callback: Optional[Callable[[Any], None]] = None,
    ) -> FakeBleClient:
        factory = self._factories.pop(0)
        client = factory(address, disconnected_callback)
        self.created_clients.append(client)
        return client


def _fast_config() -> OtaConfig:
    return OtaConfig(
        connect_timeout=1.0,
        reboot_disconnect_timeout=1.0,
        dfu_rescan_timeout=1.0,
        post_disconnect_delay=0.0,
        post_reboot_connect_delay=0.0,
        write_without_response_pace_interval=0,
        write_without_response_pace_delay=0.0,
    )


class TestSiliconLabsOtaUpgrader(unittest.IsolatedAsyncioTestCase):
    async def test_upgrade_already_in_dfu_mode(self) -> None:
        fw_bytes = bytes(range(256)) * 3  # 768 bytes
        firmware = FirmwareImage(path=Path("test.gbl"), data=fw_bytes)
        device = ScannedDevice(address="AA:BB:CC:DD:EE:01", name="OTA", has_ota_service=True)

        dfu_chars = {
            OTA_CONTROL_CHAR_UUID: BleCharacteristicInfo(OTA_CONTROL_CHAR_UUID, ("write",)),
            OTA_DATA_CHAR_UUID: BleCharacteristicInfo(
                OTA_DATA_CHAR_UUID,
                ("write-without-response", "write"),
                max_write_without_response_size=244,
            ),
        }

        backend = FakeBleBackend(
            [lambda addr, cb: FakeBleClient(addr, dfu_chars, mtu=247, disconnected_callback=cb)]
        )
        upgrader = SiliconLabsOtaUpgrader(backend, config=_fast_config())
        stages: list[OtaStage] = []

        await upgrader.upgrade(device, firmware, progress_cb=lambda p: stages.append(p.stage))

        self.assertEqual(len(backend.created_clients), 1)
        client = backend.created_clients[0]
        # First write: OTA Control 0x00 (with response)
        self.assertEqual(client.writes[0], (OTA_CONTROL_CHAR_UUID, OTA_CONTROL_BEGIN, True))
        # Last write: OTA Control 0x03 (with response)
        self.assertEqual(client.writes[-1], (OTA_CONTROL_CHAR_UUID, OTA_CONTROL_END, True))
        # Middle writes: reassembled firmware data, written without response
        data_writes = client.writes[1:-1]
        self.assertTrue(all(u == OTA_DATA_CHAR_UUID and resp is False for u, _, resp in data_writes))
        reassembled = b"".join(chunk for _, chunk, _ in data_writes)
        self.assertEqual(reassembled, fw_bytes)
        self.assertIn(OtaStage.COMPLETED, stages)
        self.assertFalse(client.is_connected)

    async def test_upgrade_from_application_mode_reboots_to_dfu(self) -> None:
        fw_bytes = b"\x55" * 100
        firmware = FirmwareImage(path=Path("test.gbl"), data=fw_bytes)
        device = ScannedDevice(address="AA:BB:CC:DD:EE:02", name="MySensor", has_ota_service=True)

        app_chars = {
            OTA_CONTROL_CHAR_UUID: BleCharacteristicInfo(OTA_CONTROL_CHAR_UUID, ("write",)),
        }
        dfu_chars = {
            OTA_CONTROL_CHAR_UUID: BleCharacteristicInfo(OTA_CONTROL_CHAR_UUID, ("write",)),
            OTA_DATA_CHAR_UUID: BleCharacteristicInfo(OTA_DATA_CHAR_UUID, ("write",)),
        }

        backend = FakeBleBackend(
            clients_factory=[
                lambda addr, cb: FakeBleClient(
                    addr,
                    app_chars,
                    mtu=23,
                    disconnected_callback=cb,
                    disconnect_on_control_begin=True,
                ),
                lambda addr, cb: FakeBleClient(
                    addr,
                    dfu_chars,
                    mtu=67,
                    disconnected_callback=cb,
                ),
            ],
            rescan_device=ScannedDevice(address=device.address, name="OTA", has_ota_service=True),
        )

        upgrader = SiliconLabsOtaUpgrader(backend, config=_fast_config())
        stages: list[OtaStage] = []
        await upgrader.upgrade(device, firmware, progress_cb=lambda p: stages.append(p.stage))

        self.assertEqual(len(backend.created_clients), 2)
        self.assertIn(OtaStage.REBOOTING_TO_DFU, stages)
        self.assertIn(OtaStage.WAITING_FOR_DFU, stages)
        self.assertIn(OtaStage.COMPLETED, stages)

        # Second client only has "write" property -> must use response=True
        dfu_client = backend.created_clients[1]
        data_writes = dfu_client.writes[1:-1]
        self.assertTrue(all(resp is True for _, _, resp in data_writes))
        self.assertEqual(b"".join(c for _, c, _ in data_writes), fw_bytes)

    async def test_missing_ota_control_raises(self) -> None:
        firmware = FirmwareImage(path=Path("test.gbl"), data=b"\x01" * 32)
        device = ScannedDevice(address="AA:BB:CC:DD:EE:03", name="NoOTA")

        backend = FakeBleBackend([lambda addr, cb: FakeBleClient(addr, {}, disconnected_callback=cb)])
        upgrader = SiliconLabsOtaUpgrader(backend, config=_fast_config())

        with self.assertRaises(OtaServiceNotFoundError):
            await upgrader.upgrade(device, firmware)

    async def test_dfu_reboot_timeout_raises(self) -> None:
        firmware = FirmwareImage(path=Path("test.gbl"), data=b"\x01" * 32)
        device = ScannedDevice(address="AA:BB:CC:DD:EE:04", name="AppOnly")
        app_chars = {
            OTA_CONTROL_CHAR_UUID: BleCharacteristicInfo(OTA_CONTROL_CHAR_UUID, ("write",)),
        }
        backend = FakeBleBackend(
            [
                lambda addr, cb: FakeBleClient(
                    addr, app_chars, disconnected_callback=cb, disconnect_on_control_begin=True
                )
            ],
            rescan_device=None,
        )
        upgrader = SiliconLabsOtaUpgrader(backend, config=_fast_config())

        with self.assertRaises(DfuRebootTimeoutError):
            await upgrader.upgrade(device, firmware)

    async def test_mid_transfer_disconnect_raises_transfer_error(self) -> None:
        firmware = FirmwareImage(path=Path("test.gbl"), data=b"\x11" * 200)
        device = ScannedDevice(address="AA:BB:CC:DD:EE:05", name="Flaky")
        dfu_chars = {
            OTA_CONTROL_CHAR_UUID: BleCharacteristicInfo(OTA_CONTROL_CHAR_UUID, ("write",)),
            OTA_DATA_CHAR_UUID: BleCharacteristicInfo(OTA_DATA_CHAR_UUID, ("write-without-response",)),
        }
        backend = FakeBleBackend(
            [
                lambda addr, cb: FakeBleClient(
                    addr, dfu_chars, mtu=23, disconnected_callback=cb, fail_after_data_writes=2
                )
            ]
        )
        upgrader = SiliconLabsOtaUpgrader(backend, config=_fast_config())

        with self.assertRaises(OtaTransferError):
            await upgrader.upgrade(device, firmware)

    async def test_cancellation_stops_upgrade(self) -> None:
        firmware = FirmwareImage(path=Path("test.gbl"), data=b"\x22" * 200)
        device = ScannedDevice(address="AA:BB:CC:DD:EE:06", name="CancelMe")
        dfu_chars = {
            OTA_CONTROL_CHAR_UUID: BleCharacteristicInfo(OTA_CONTROL_CHAR_UUID, ("write",)),
            OTA_DATA_CHAR_UUID: BleCharacteristicInfo(OTA_DATA_CHAR_UUID, ("write-without-response",)),
        }
        backend = FakeBleBackend([lambda addr, cb: FakeBleClient(addr, dfu_chars, mtu=23, disconnected_callback=cb)])
        upgrader = SiliconLabsOtaUpgrader(backend, config=_fast_config())
        cancel_event = asyncio.Event()

        def _on_progress(p: OtaProgress) -> None:
            if p.stage == OtaStage.TRANSFERRING and p.bytes_sent >= 20:
                cancel_event.set()

        with self.assertRaises(OtaCancelledError):
            await upgrader.upgrade(device, firmware, progress_cb=_on_progress, cancel_event=cancel_event)

        self.assertFalse(backend.created_clients[0].is_connected)


if __name__ == "__main__":
    unittest.main()
