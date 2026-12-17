"""Core data models, protocol constants, and exceptions for Silicon Labs OTA."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Optional

# Silicon Labs Bluetooth AppLoader OTA DFU standard UUIDs
OTA_SERVICE_UUID = "1d14d6ee-fd63-4fa1-bfa4-8f47b42119f0"
OTA_CONTROL_CHAR_UUID = "f7bf3564-fb6d-4e53-88a4-5e37e0326063"
OTA_DATA_CHAR_UUID = "984227f3-34fc-4045-a5d0-2c581f81a153"

# OTA Control commands
OTA_CONTROL_BEGIN = b"\x00"
OTA_CONTROL_END = b"\x03"


class OtaError(Exception):
    """Base exception for all OTA upgrade errors."""


class FirmwareValidationError(OtaError):
    """Raised when the selected firmware file is invalid."""


class DeviceConnectionError(OtaError):
    """Raised when connecting to or communicating with a BLE device fails."""


class OtaServiceNotFoundError(OtaError):
    """Raised when required Silicon Labs OTA GATT service/characteristics are missing."""


class DfuRebootTimeoutError(OtaError):
    """Raised when a device fails to reappear in AppLoader DFU mode after reboot."""


class OtaTransferError(OtaError):
    """Raised when writing firmware chunks or finalizing OTA fails."""


class OtaCancelledError(OtaError):
    """Raised when the OTA upgrade is cancelled by the user."""


class OtaStage(str, Enum):
    """Lifecycle stages of a single-device OTA upgrade."""

    PENDING = "pending"
    CONNECTING = "connecting"
    REBOOTING_TO_DFU = "rebooting_to_dfu"
    WAITING_FOR_DFU = "waiting_for_dfu"
    STARTING_DFU = "starting_dfu"
    TRANSFERRING = "transferring"
    FINALIZING = "finalizing"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


@dataclass(frozen=True)
class ScannedDevice:
    """A BLE device discovered during scanning."""

    address: str
    name: str
    rssi: Optional[int] = None
    has_ota_service: bool = False
    service_uuids: tuple[str, ...] = field(default_factory=tuple)

    @property
    def display_name(self) -> str:
        return self.name if self.name else "(未知设备)"


@dataclass(frozen=True)
class FirmwareImage:
    """Validated Silicon Labs .gbl firmware image."""

    path: Path
    data: bytes

    @property
    def size(self) -> int:
        return len(self.data)


def load_firmware(path: str | Path) -> FirmwareImage:
    """Validate and load a .gbl firmware file from disk."""
    fw_path = Path(path)
    if not fw_path.exists() or not fw_path.is_file():
        raise FirmwareValidationError(f"固件文件不存在: {fw_path}")
    if fw_path.suffix.lower() != ".gbl":
        raise FirmwareValidationError(f"固件文件扩展名必须为 .gbl: {fw_path.name}")
    try:
        data = fw_path.read_bytes()
    except OSError as exc:
        raise FirmwareValidationError(f"无法读取固件文件: {exc}") from exc
    if not data:
        raise FirmwareValidationError(f"固件文件为空: {fw_path.name}")
    return FirmwareImage(path=fw_path, data=data)


@dataclass(frozen=True)
class OtaProgress:
    """Progress update emitted during a single-device OTA upgrade."""

    device_address: str
    device_name: str
    stage: OtaStage
    bytes_sent: int = 0
    total_bytes: int = 0
    message: str = ""

    @property
    def percent(self) -> float:
        if self.total_bytes <= 0:
            return 0.0
        return min(100.0, (self.bytes_sent / self.total_bytes) * 100.0)


@dataclass(frozen=True)
class DeviceUpgradeResult:
    """Final outcome of upgrading a single device."""

    device: ScannedDevice
    success: bool
    error: Optional[str] = None
    cancelled: bool = False
    duration_seconds: float = 0.0


@dataclass(frozen=True)
class QueueProgress:
    """Overall progress across a multi-device sequential upgrade queue."""

    current_index: int
    total_devices: int
    current_device: ScannedDevice
    device_progress: OtaProgress
    completed_count: int = 0
    failed_count: int = 0
