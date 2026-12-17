"""Sequential multi-device OTA upgrade queue manager."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Callable, Optional, Sequence

from .models import (
    DeviceUpgradeResult,
    FirmwareImage,
    OtaCancelledError,
    OtaProgress,
    QueueProgress,
    ScannedDevice,
)
from .ota_protocol import SiliconLabsOtaUpgrader

logger = logging.getLogger(__name__)

QueueProgressCallback = Callable[[QueueProgress], None]
DeviceFinishedCallback = Callable[[DeviceUpgradeResult], None]


class SequentialUpgradeQueue:
    """Runs OTA upgrades one device at a time to keep the Windows BLE stack stable."""

    def __init__(
        self,
        upgrader: SiliconLabsOtaUpgrader,
        inter_device_delay: float = 1.5,
        stop_on_error: bool = False,
    ) -> None:
        self._upgrader = upgrader
        self._inter_device_delay = inter_device_delay
        self._stop_on_error = stop_on_error

    async def run(
        self,
        devices: Sequence[ScannedDevice],
        firmware: FirmwareImage,
        progress_cb: Optional[QueueProgressCallback] = None,
        device_finished_cb: Optional[DeviceFinishedCallback] = None,
        cancel_event: Optional[asyncio.Event] = None,
    ) -> list[DeviceUpgradeResult]:
        """Upgrade all selected devices sequentially."""
        results: list[DeviceUpgradeResult] = []
        total = len(devices)
        completed_count = 0
        failed_count = 0

        logger.info("开始顺序批量 OTA 升级，共 %d 台设备", total)

        for idx, device in enumerate(devices):
            if cancel_event is not None and cancel_event.is_set():
                logger.info("队列升级已取消，跳过剩余 %d 台设备", total - idx)
                for remaining in devices[idx:]:
                    res = DeviceUpgradeResult(
                        device=remaining,
                        success=False,
                        error="已取消",
                        cancelled=True,
                        duration_seconds=0.0,
                    )
                    results.append(res)
                    if device_finished_cb is not None:
                        device_finished_cb(res)
                break

            start_ts = time.monotonic()

            def _on_device_progress(dp: OtaProgress, _idx: int = idx, _dev: ScannedDevice = device) -> None:
                if progress_cb is not None:
                    progress_cb(
                        QueueProgress(
                            current_index=_idx,
                            total_devices=total,
                            current_device=_dev,
                            device_progress=dp,
                            completed_count=completed_count,
                            failed_count=failed_count,
                        )
                    )

            try:
                await self._upgrader.upgrade(
                    device=device,
                    firmware=firmware,
                    progress_cb=_on_device_progress,
                    cancel_event=cancel_event,
                )
                elapsed = time.monotonic() - start_ts
                completed_count += 1
                result = DeviceUpgradeResult(
                    device=device,
                    success=True,
                    duration_seconds=elapsed,
                )
            except OtaCancelledError as exc:
                elapsed = time.monotonic() - start_ts
                result = DeviceUpgradeResult(
                    device=device,
                    success=False,
                    error=str(exc),
                    cancelled=True,
                    duration_seconds=elapsed,
                )
            except Exception as exc:
                elapsed = time.monotonic() - start_ts
                failed_count += 1
                logger.exception("设备 %s 升级异常", device.address)
                result = DeviceUpgradeResult(
                    device=device,
                    success=False,
                    error=str(exc),
                    duration_seconds=elapsed,
                )

            results.append(result)
            if device_finished_cb is not None:
                device_finished_cb(result)

            if result.cancelled:
                # Cancel remaining devices on next loop iteration
                if cancel_event is not None:
                    cancel_event.set()
                continue

            if not result.success and self._stop_on_error:
                logger.warning("因 stop_on_error=True，中止后续设备升级")
                break

            if idx + 1 < total and self._inter_device_delay > 0:
                if cancel_event is not None and cancel_event.is_set():
                    continue
                logger.info("等待 %.1fs 后开始下一台设备升级...", self._inter_device_delay)
                await asyncio.sleep(self._inter_device_delay)

        logger.info(
            "批量 OTA 升级结束: 成功 %d / 失败 %d / 总计 %d",
            completed_count,
            failed_count,
            total,
        )
        return results
