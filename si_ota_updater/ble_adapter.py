"""BLE backend abstraction and Bleak implementation for Windows WinRT."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Callable, Optional, Protocol

from .models import DeviceConnectionError, OTA_SERVICE_UUID, ScannedDevice

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class BleCharacteristicInfo:
    """Metadata for a discovered GATT characteristic."""

    uuid: str
    properties: tuple[str, ...]
    max_write_without_response_size: Optional[int] = None


class BleClientProtocol(Protocol):
    """Abstract async BLE client interface for testability and decoupling."""

    @property
    def is_connected(self) -> bool: ...

    @property
    def mtu_size(self) -> int: ...

    async def connect(self, timeout: float = 15.0) -> None: ...

    async def disconnect(self) -> None: ...

    def get_characteristic(self, uuid: str) -> Optional[BleCharacteristicInfo]: ...

    async def write_gatt_char(self, uuid: str, data: bytes, response: bool = True) -> None: ...


class BleBackendProtocol(Protocol):
    """Abstract BLE backend for scanning and creating clients."""

    async def scan(self, timeout: float = 5.0) -> list[ScannedDevice]: ...

    async def find_device_by_address(
        self, address: str, timeout: float = 15.0
    ) -> Optional[ScannedDevice]: ...

    def create_client(
        self,
        address: str,
        disconnected_callback: Optional[Callable[[Any], None]] = None,
    ) -> BleClientProtocol: ...


class BleakClientWrapper:
    """Thin wrapper around bleak.BleakClient implementing BleClientProtocol."""

    def __init__(
        self,
        address: str,
        disconnected_callback: Optional[Callable[[Any], None]] = None,
    ) -> None:
        from bleak import BleakClient

        self._address = address
        self._disconnected_callback = disconnected_callback
        # Request uncached GATT services on Windows WinRT so mode switches
        # (Application -> AppLoader DFU) expose fresh characteristics.
        try:
            self._client = BleakClient(
                address,
                disconnected_callback=disconnected_callback,
                winrt={"use_cached_services": False},
            )
        except TypeError:
            self._client = BleakClient(
                address,
                disconnected_callback=disconnected_callback,
            )

    @property
    def is_connected(self) -> bool:
        return bool(self._client.is_connected)

    @property
    def mtu_size(self) -> int:
        mtu = getattr(self._client, "mtu_size", None)
        if isinstance(mtu, int) and mtu >= 23:
            return mtu
        return 23

    async def connect(self, timeout: float = 15.0) -> None:
        try:
            await self._client.connect(timeout=timeout)
        except Exception as exc:
            raise DeviceConnectionError(f"连接设备 {self._address} 失败: {exc}") from exc

    async def disconnect(self) -> None:
        try:
            if self._client.is_connected:
                await self._client.disconnect()
        except Exception as exc:
            logger.warning("断开设备 %s 时出现异常: %s", self._address, exc)

    def get_characteristic(self, uuid: str) -> Optional[BleCharacteristicInfo]:
        services = getattr(self._client, "services", None)
        if services is None:
            return None
        char = services.get_characteristic(uuid)
        if char is None:
            return None
        props = tuple(getattr(char, "properties", ()))
        max_wo_resp = getattr(char, "max_write_without_response_size", None)
        return BleCharacteristicInfo(
            uuid=str(char.uuid).lower(),
            properties=props,
            max_write_without_response_size=max_wo_resp,
        )

    async def write_gatt_char(self, uuid: str, data: bytes, response: bool = True) -> None:
        await self._client.write_gatt_char(uuid, data, response=response)


class BleakBackend:
    """Bleak-based BLE backend for Windows 10/11."""

    async def scan(self, timeout: float = 5.0) -> list[ScannedDevice]:
        from bleak import BleakScanner

        logger.info("开始扫描 BLE 设备 (timeout=%.1fs)...", timeout)
        discovered = await BleakScanner.discover(timeout=timeout, return_adv=True)

        devices: list[ScannedDevice] = []
        for address, (ble_device, adv_data) in discovered.items():
            service_uuids = tuple(
                u.lower() for u in (getattr(adv_data, "service_uuids", None) or ())
            )
            has_ota = OTA_SERVICE_UUID.lower() in service_uuids
            name = (
                getattr(adv_data, "local_name", None)
                or getattr(ble_device, "name", None)
                or ""
            )
            rssi = getattr(adv_data, "rssi", None)
            devices.append(
                ScannedDevice(
                    address=ble_device.address or address,
                    name=name,
                    rssi=rssi,
                    has_ota_service=has_ota,
                    service_uuids=service_uuids,
                )
            )

        # Sort: OTA-advertising devices first, then by RSSI descending
        devices.sort(
            key=lambda d: (
                not d.has_ota_service,
                -(d.rssi if d.rssi is not None else -999),
                d.address,
            )
        )
        logger.info("扫描完成，共发现 %d 台 BLE 设备", len(devices))
        return devices

    async def find_device_by_address(
        self, address: str, timeout: float = 15.0
    ) -> Optional[ScannedDevice]:
        from bleak import BleakScanner

        logger.info("等待设备 %s 重新广播 (timeout=%.1fs)...", address, timeout)
        ble_device = await BleakScanner.find_device_by_address(address, timeout=timeout)
        if ble_device is None:
            return None
        return ScannedDevice(
            address=ble_device.address,
            name=ble_device.name or "",
        )

    def create_client(
        self,
        address: str,
        disconnected_callback: Optional[Callable[[Any], None]] = None,
    ) -> BleClientProtocol:
        return BleakClientWrapper(
            address=address,
            disconnected_callback=disconnected_callback,
        )
