"""Silicon Labs Bluetooth AppLoader OTA DFU protocol state machine."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Callable, Optional

from .ble_adapter import BleBackendProtocol, BleCharacteristicInfo, BleClientProtocol
from .models import (
    DeviceConnectionError,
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

logger = logging.getLogger(__name__)

ProgressCallback = Callable[[OtaProgress], None]


@dataclass(frozen=True)
class OtaConfig:
    """Timing and transfer parameters for Silicon Labs AppLoader OTA."""

    connect_timeout: float = 15.0
    reboot_disconnect_timeout: float = 10.0
    dfu_rescan_timeout: float = 20.0
    post_disconnect_delay: float = 1.0
    post_reboot_connect_delay: float = 0.5
    prefer_write_without_response: bool = True
    write_without_response_pace_interval: int = 8
    write_without_response_pace_delay: float = 0.015


class SiliconLabsOtaUpgrader:
    """Executes Silicon Labs Bluetooth AppLoader OTA DFU for a single device."""

    def __init__(
        self,
        backend: BleBackendProtocol,
        config: Optional[OtaConfig] = None,
    ) -> None:
        self._backend = backend
        self._config = config or OtaConfig()

    async def upgrade(
        self,
        device: ScannedDevice,
        firmware: FirmwareImage,
        progress_cb: Optional[ProgressCallback] = None,
        cancel_event: Optional[asyncio.Event] = None,
    ) -> None:
        """Run the full AppLoader OTA DFU state machine for one device."""
        total_bytes = firmware.size
        client: Optional[BleClientProtocol] = None
        disconnected_event = asyncio.Event()

        def _on_disconnect(_client: object) -> None:
            logger.info("设备 %s 已断开连接", device.address)
            disconnected_event.set()

        def _emit(stage: OtaStage, bytes_sent: int = 0, message: str = "") -> None:
            if progress_cb is not None:
                progress_cb(
                    OtaProgress(
                        device_address=device.address,
                        device_name=device.display_name,
                        stage=stage,
                        bytes_sent=bytes_sent,
                        total_bytes=total_bytes,
                        message=message,
                    )
                )

        def _check_cancel() -> None:
            if cancel_event is not None and cancel_event.is_set():
                raise OtaCancelledError("用户已取消升级")

        try:
            _check_cancel()
            _emit(OtaStage.CONNECTING, message=f"正在连接 {device.address}...")
            logger.info("开始升级设备 %s (%s)，固件大小 %d 字节", device.address, device.display_name, total_bytes)

            client = self._backend.create_client(
                device.address,
                disconnected_callback=_on_disconnect,
            )
            await client.connect(timeout=self._config.connect_timeout)
            _check_cancel()

            control_char = client.get_characteristic(OTA_CONTROL_CHAR_UUID)
            data_char = client.get_characteristic(OTA_DATA_CHAR_UUID)

            if control_char is None:
                raise OtaServiceNotFoundError(
                    f"设备 {device.address} 未发现 OTA Control 特征 ({OTA_CONTROL_CHAR_UUID})"
                )

            # If OTA Data is absent, device is in Application mode -> reboot into AppLoader DFU
            if data_char is None:
                logger.info("设备 %s 处于应用模式，写入 0x00 切换至 AppLoader DFU 模式", device.address)
                _emit(OtaStage.REBOOTING_TO_DFU, message="正在重启进入 AppLoader DFU 模式...")
                disconnected_event.clear()

                try:
                    await client.write_gatt_char(
                        OTA_CONTROL_CHAR_UUID,
                        OTA_CONTROL_BEGIN,
                        response=True,
                    )
                except Exception as exc:
                    # Some Silicon Labs devices reset immediately upon receiving 0x00
                    # before the ATT Write Response is sent.
                    logger.info("写入切换 DFU 命令时连接断开（预期行为）: %s", exc)

                await self._wait_for_disconnect(client, disconnected_event)
                client = None
                _check_cancel()

                _emit(OtaStage.WAITING_FOR_DFU, message="等待设备以 AppLoader 模式重新广播...")
                if self._config.post_disconnect_delay > 0:
                    await asyncio.sleep(self._config.post_disconnect_delay)
                _check_cancel()

                dfu_device = await self._backend.find_device_by_address(
                    device.address,
                    timeout=self._config.dfu_rescan_timeout,
                )
                if dfu_device is None:
                    raise DfuRebootTimeoutError(
                        f"设备 {device.address} 重启后在 {self._config.dfu_rescan_timeout:.0f}s 内未重新广播"
                    )
                _check_cancel()

                if self._config.post_reboot_connect_delay > 0:
                    await asyncio.sleep(self._config.post_reboot_connect_delay)

                _emit(OtaStage.CONNECTING, message="正在重新连接 AppLoader DFU 设备...")
                disconnected_event.clear()
                client = self._backend.create_client(
                    device.address,
                    disconnected_callback=_on_disconnect,
                )
                await client.connect(timeout=self._config.connect_timeout)
                _check_cancel()

                control_char = client.get_characteristic(OTA_CONTROL_CHAR_UUID)
                data_char = client.get_characteristic(OTA_DATA_CHAR_UUID)
                if control_char is None or data_char is None:
                    raise OtaServiceNotFoundError(
                        f"设备 {device.address} 重连后仍缺少 OTA Control 或 OTA Data 特征"
                    )

            # Now in AppLoader DFU mode: start DFU
            _emit(OtaStage.STARTING_DFU, message="发送 OTA 开始命令 (0x00)...")
            logger.info("设备 %s 已处于 AppLoader DFU 模式，发送开始命令 0x00", device.address)
            try:
                await client.write_gatt_char(
                    OTA_CONTROL_CHAR_UUID,
                    OTA_CONTROL_BEGIN,
                    response=True,
                )
            except Exception as exc:
                raise OtaTransferError(f"发送 OTA 开始命令失败: {exc}") from exc

            _check_cancel()

            # Determine chunk size and write mode
            use_response, chunk_size = self._select_transfer_params(client, data_char)
            logger.info(
                "设备 %s 传输参数: MTU=%d, chunk_size=%d, write_with_response=%s",
                device.address,
                client.mtu_size,
                chunk_size,
                use_response,
            )

            # Transfer .gbl firmware data
            bytes_sent = 0
            packet_index = 0
            data = firmware.data
            _emit(OtaStage.TRANSFERRING, bytes_sent=0, message=f"正在传输固件 (分片 {chunk_size}B)...")

            while bytes_sent < total_bytes:
                _check_cancel()
                if disconnected_event.is_set() or not client.is_connected:
                    raise OtaTransferError(
                        f"固件传输中途连接断开 (已发送 {bytes_sent}/{total_bytes} 字节)"
                    )

                chunk = data[bytes_sent : bytes_sent + chunk_size]
                try:
                    await client.write_gatt_char(
                        OTA_DATA_CHAR_UUID,
                        chunk,
                        response=use_response,
                    )
                except Exception as exc:
                    raise OtaTransferError(
                        f"写入固件分片失败 (偏移 {bytes_sent}/{total_bytes}): {exc}"
                    ) from exc

                bytes_sent += len(chunk)
                packet_index += 1
                _emit(
                    OtaStage.TRANSFERRING,
                    bytes_sent=bytes_sent,
                    message=f"正在传输固件 {bytes_sent}/{total_bytes} 字节",
                )

                if (
                    not use_response
                    and self._config.write_without_response_pace_interval > 0
                    and packet_index % self._config.write_without_response_pace_interval == 0
                    and bytes_sent < total_bytes
                ):
                    await asyncio.sleep(self._config.write_without_response_pace_delay)

            _check_cancel()

            # Finalize OTA
            _emit(OtaStage.FINALIZING, bytes_sent=total_bytes, message="发送 OTA 结束命令 (0x03)...")
            logger.info("设备 %s 固件数据发送完成，发送结束命令 0x03", device.address)
            try:
                await client.write_gatt_char(
                    OTA_CONTROL_CHAR_UUID,
                    OTA_CONTROL_END,
                    response=True,
                )
            except Exception as exc:
                # Some bootloaders reboot immediately upon receiving 0x03
                if disconnected_event.is_set() or not client.is_connected:
                    logger.info("发送结束命令后设备立即断开重启: %s", exc)
                else:
                    raise OtaTransferError(f"发送 OTA 结束命令失败: {exc}") from exc

            _emit(OtaStage.COMPLETED, bytes_sent=total_bytes, message="升级完成")
            logger.info("设备 %s 固件升级成功", device.address)

        except OtaCancelledError:
            _emit(OtaStage.CANCELLED, message="升级已取消")
            logger.warning("设备 %s 升级被取消", device.address)
            raise
        except Exception as exc:
            _emit(OtaStage.FAILED, message=f"升级失败: {exc}")
            logger.error("设备 %s 升级失败: %s", device.address, exc)
            raise
        finally:
            if client is not None:
                await client.disconnect()

    async def _wait_for_disconnect(
        self,
        client: BleClientProtocol,
        disconnected_event: asyncio.Event,
    ) -> None:
        if not client.is_connected or disconnected_event.is_set():
            return
        try:
            await asyncio.wait_for(
                disconnected_event.wait(),
                timeout=self._config.reboot_disconnect_timeout,
            )
        except asyncio.TimeoutError:
            logger.info("等待设备主动断开超时，尝试主动断开连接")
            await client.disconnect()

    def _select_transfer_params(
        self,
        client: BleClientProtocol,
        data_char: BleCharacteristicInfo,
    ) -> tuple[bool, int]:
        props = set(data_char.properties)
        can_write_no_resp = "write-without-response" in props
        can_write_resp = "write" in props

        if self._config.prefer_write_without_response and can_write_no_resp:
            use_response = False
        elif can_write_resp:
            use_response = True
        elif can_write_no_resp:
            use_response = False
        else:
            use_response = False

        chunk_size = max(20, client.mtu_size - 3)
        if not use_response and data_char.max_write_without_response_size:
            chunk_size = max(20, min(chunk_size, data_char.max_write_without_response_size))

        return use_response, chunk_size
