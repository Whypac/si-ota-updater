"""Tkinter desktop GUI for Silicon Labs BLE OTA firmware updater."""

from __future__ import annotations

import asyncio
import logging
import queue
import tkinter as tk
from dataclasses import dataclass
from tkinter import filedialog, messagebox, scrolledtext, ttk
from typing import Any, Optional

from .async_bridge import AsyncLoopThread
from .ble_adapter import BleakBackend, BleBackendProtocol
from .models import (
    DeviceUpgradeResult,
    FirmwareImage,
    FirmwareValidationError,
    OtaStage,
    QueueProgress,
    ScannedDevice,
    load_firmware,
)
from .ota_protocol import OtaConfig, SiliconLabsOtaUpgrader
from .upgrade_queue import SequentialUpgradeQueue

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class _UiEvent:
    kind: str
    payload: Any = None


class _QueueLogHandler(logging.Handler):
    """Forwards Python logging records to the UI event queue."""

    def __init__(self, event_queue: queue.Queue[_UiEvent]) -> None:
        super().__init__()
        self._event_queue = event_queue

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = self.format(record)
            self._event_queue.put(_UiEvent("log", msg))
        except Exception:
            self.handleError(record)


class OtaUpdaterApp:
    """Main Tkinter application window for si-ota-updater."""

    def __init__(
        self,
        root: tk.Tk,
        backend: Optional[BleBackendProtocol] = None,
    ) -> None:
        self._root = root
        self._root.title("Silicon Labs BLE OTA 固件升级工具")
        self._root.geometry("920x680")
        self._root.minsize(780, 560)

        self._backend: BleBackendProtocol = backend or BleakBackend()
        self._async_loop = AsyncLoopThread()
        self._async_loop.start()

        self._event_queue: queue.Queue[_UiEvent] = queue.Queue()
        self._devices: dict[str, ScannedDevice] = {}
        self._selected_addresses: set[str] = set()
        self._device_statuses: dict[str, str] = {}

        self._firmware: Optional[FirmwareImage] = None
        self._is_scanning = False
        self._is_upgrading = False
        self._cancel_event: Optional[asyncio.Event] = None

        self._firmware_path_var = tk.StringVar()
        self._firmware_info_var = tk.StringVar(value="未选择固件文件")
        self._filter_ota_var = tk.BooleanVar(value=False)
        self._stop_on_error_var = tk.BooleanVar(value=False)
        self._scan_timeout_var = tk.IntVar(value=5)

        self._overall_label_var = tk.StringVar(value="总进度: 空闲")
        self._overall_progress_var = tk.DoubleVar(value=0.0)
        self._device_label_var = tk.StringVar(value="当前设备: 无")
        self._device_progress_var = tk.DoubleVar(value=0.0)

        self._setup_logging()
        self._build_ui()

        self._root.protocol("WM_DELETE_WINDOW", self._on_close)
        self._root.after(100, self._poll_events)

    def _setup_logging(self) -> None:
        root_logger = logging.getLogger("si_ota_updater")
        root_logger.setLevel(logging.INFO)
        handler = _QueueLogHandler(self._event_queue)
        handler.setFormatter(
            logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", datefmt="%H:%M:%S")
        )
        root_logger.addHandler(handler)
        self._log_handler = handler

    def _build_ui(self) -> None:
        main_frame = ttk.Frame(self._root, padding=10)
        main_frame.pack(fill=tk.BOTH, expand=True)

        # 1. Firmware selection
        fw_frame = ttk.LabelFrame(main_frame, text="1. 选择固件 (.gbl)", padding=8)
        fw_frame.pack(fill=tk.X, pady=(0, 8))

        fw_entry = ttk.Entry(fw_frame, textvariable=self._firmware_path_var, state="readonly")
        fw_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 8))

        self._browse_btn = ttk.Button(fw_frame, text="浏览...", command=self._on_browse_firmware)
        self._browse_btn.pack(side=tk.LEFT, padx=(0, 8))

        ttk.Label(fw_frame, textvariable=self._firmware_info_var).pack(side=tk.LEFT)

        # 2. Device scan & selection
        dev_frame = ttk.LabelFrame(main_frame, text="2. 扫描并选择目标 BLE 设备（支持多选）", padding=8)
        dev_frame.pack(fill=tk.BOTH, expand=True, pady=(0, 8))

        toolbar = ttk.Frame(dev_frame)
        toolbar.pack(fill=tk.X, pady=(0, 6))

        self._scan_btn = ttk.Button(toolbar, text="扫描设备", command=self._on_scan_devices)
        self._scan_btn.pack(side=tk.LEFT, padx=(0, 8))

        ttk.Label(toolbar, text="扫描时长(秒):").pack(side=tk.LEFT)
        self._timeout_spin = ttk.Spinbox(
            toolbar,
            from_=2,
            to=30,
            width=4,
            textvariable=self._scan_timeout_var,
        )
        self._timeout_spin.pack(side=tk.LEFT, padx=(4, 12))

        self._filter_check = ttk.Checkbutton(
            toolbar,
            text="仅显示含 OTA 服务",
            variable=self._filter_ota_var,
            command=self._refresh_device_tree,
        )
        self._filter_check.pack(side=tk.LEFT, padx=(0, 12))

        self._select_all_btn = ttk.Button(toolbar, text="全选", command=self._on_select_all)
        self._select_all_btn.pack(side=tk.LEFT, padx=(0, 6))

        self._clear_sel_btn = ttk.Button(toolbar, text="取消全选", command=self._on_clear_selection)
        self._clear_sel_btn.pack(side=tk.LEFT)

        tree_container = ttk.Frame(dev_frame)
        tree_container.pack(fill=tk.BOTH, expand=True)

        columns = ("selected", "name", "address", "rssi", "ota", "status")
        self._tree = ttk.Treeview(
            tree_container,
            columns=columns,
            show="headings",
            selectmode="browse",
            height=9,
        )
        self._tree.heading("selected", text="选中")
        self._tree.heading("name", text="设备名称")
        self._tree.heading("address", text="BLE 地址")
        self._tree.heading("rssi", text="RSSI (dBm)")
        self._tree.heading("ota", text="OTA 服务")
        self._tree.heading("status", text="状态")

        self._tree.column("selected", width=55, anchor=tk.CENTER, stretch=False)
        self._tree.column("name", width=190, anchor=tk.W)
        self._tree.column("address", width=160, anchor=tk.W)
        self._tree.column("rssi", width=90, anchor=tk.CENTER, stretch=False)
        self._tree.column("ota", width=85, anchor=tk.CENTER, stretch=False)
        self._tree.column("status", width=180, anchor=tk.W)

        scrollbar = ttk.Scrollbar(tree_container, orient=tk.VERTICAL, command=self._tree.yview)
        self._tree.configure(yscrollcommand=scrollbar.set)
        self._tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)

        self._tree.bind("<ButtonRelease-1>", self._on_tree_click)

        # 3. Upgrade controls & progress
        ctrl_frame = ttk.LabelFrame(main_frame, text="3. 顺序 OTA 升级控制与进度", padding=8)
        ctrl_frame.pack(fill=tk.X, pady=(0, 8))

        btn_row = ttk.Frame(ctrl_frame)
        btn_row.pack(fill=tk.X, pady=(0, 6))

        self._start_btn = ttk.Button(btn_row, text="开始升级", command=self._on_start_upgrade)
        self._start_btn.pack(side=tk.LEFT, padx=(0, 8))

        self._cancel_btn = ttk.Button(
            btn_row,
            text="取消升级",
            command=self._on_cancel_upgrade,
            state=tk.DISABLED,
        )
        self._cancel_btn.pack(side=tk.LEFT, padx=(0, 12))

        self._stop_on_err_check = ttk.Checkbutton(
            btn_row,
            text="单台失败时停止后续设备",
            variable=self._stop_on_error_var,
        )
        self._stop_on_err_check.pack(side=tk.LEFT)

        ttk.Label(ctrl_frame, textvariable=self._overall_label_var).pack(anchor=tk.W)
        ttk.Progressbar(
            ctrl_frame,
            variable=self._overall_progress_var,
            maximum=100.0,
        ).pack(fill=tk.X, pady=(2, 6))

        ttk.Label(ctrl_frame, textvariable=self._device_label_var).pack(anchor=tk.W)
        ttk.Progressbar(
            ctrl_frame,
            variable=self._device_progress_var,
            maximum=100.0,
        ).pack(fill=tk.X, pady=(2, 0))

        # 4. Logs
        log_frame = ttk.LabelFrame(main_frame, text="运行日志", padding=8)
        log_frame.pack(fill=tk.BOTH, expand=True)

        log_toolbar = ttk.Frame(log_frame)
        log_toolbar.pack(fill=tk.X, pady=(0, 4))
        ttk.Button(log_toolbar, text="清空日志", command=self._on_clear_log).pack(side=tk.RIGHT)

        self._log_text = scrolledtext.ScrolledText(
            log_frame,
            height=8,
            state=tk.DISABLED,
            font=("Consolas", 9),
        )
        self._log_text.pack(fill=tk.BOTH, expand=True)

    # ------------------------------------------------------------------
    # User Actions
    # ------------------------------------------------------------------
    def _on_browse_firmware(self) -> None:
        file_path = filedialog.askopenfilename(
            title="选择 Silicon Labs 固件文件 (.gbl)",
            filetypes=[("Silicon Labs GBL 固件", "*.gbl"), ("所有文件", "*.*")],
        )
        if not file_path:
            return
        try:
            fw = load_firmware(file_path)
        except FirmwareValidationError as exc:
            messagebox.showerror("固件校验失败", str(exc))
            return

        self._firmware = fw
        self._firmware_path_var.set(str(fw.path))
        self._firmware_info_var.set(f"{fw.size:,} 字节")
        logger.info("已选择固件: %s (%d 字节)", fw.path.name, fw.size)

    def _on_scan_devices(self) -> None:
        if self._is_scanning or self._is_upgrading:
            return
        timeout = max(2, min(30, int(self._scan_timeout_var.get() or 5)))
        self._is_scanning = True
        self._update_controls_state()

        async def _scan_task() -> None:
            try:
                devices = await self._backend.scan(timeout=float(timeout))
                self._event_queue.put(_UiEvent("scan_done", devices))
            except Exception as exc:
                logger.exception("BLE 扫描失败")
                self._event_queue.put(_UiEvent("scan_error", str(exc)))

        self._async_loop.submit(_scan_task())

    def _on_tree_click(self, event: tk.Event) -> None:  # type: ignore[type-arg]
        if self._is_upgrading:
            return
        row_id = self._tree.identify_row(event.y)
        if not row_id:
            return
        if row_id in self._selected_addresses:
            self._selected_addresses.remove(row_id)
        else:
            self._selected_addresses.add(row_id)
        self._refresh_device_tree()

    def _on_select_all(self) -> None:
        if self._is_upgrading:
            return
        for dev in self._visible_devices():
            self._selected_addresses.add(dev.address)
        self._refresh_device_tree()

    def _on_clear_selection(self) -> None:
        if self._is_upgrading:
            return
        self._selected_addresses.clear()
        self._refresh_device_tree()

    def _on_start_upgrade(self) -> None:
        if self._is_upgrading or self._is_scanning:
            return
        if self._firmware is None:
            messagebox.showwarning("提示", "请先选择有效的 .gbl 固件文件。")
            return

        selected_devices = [
            dev for dev in self._visible_devices() if dev.address in self._selected_addresses
        ]
        if not selected_devices:
            messagebox.showwarning("提示", "请至少勾选一台目标 BLE 设备。")
            return

        self._is_upgrading = True
        self._cancel_event = self._async_loop.create_event()
        self._overall_progress_var.set(0.0)
        self._device_progress_var.set(0.0)
        self._overall_label_var.set(f"总进度: 0 / {len(selected_devices)}")
        self._device_label_var.set("当前设备: 准备中...")

        for dev in selected_devices:
            self._device_statuses[dev.address] = "等待中"
        self._refresh_device_tree()
        self._update_controls_state()

        firmware = self._firmware
        stop_on_error = self._stop_on_error_var.get()
        cancel_event = self._cancel_event

        async def _upgrade_task() -> None:
            upgrader = SiliconLabsOtaUpgrader(self._backend, config=OtaConfig())
            queue_runner = SequentialUpgradeQueue(
                upgrader=upgrader,
                stop_on_error=stop_on_error,
            )
            results = await queue_runner.run(
                devices=selected_devices,
                firmware=firmware,
                progress_cb=lambda qp: self._event_queue.put(_UiEvent("queue_progress", qp)),
                device_finished_cb=lambda res: self._event_queue.put(_UiEvent("device_finished", res)),
                cancel_event=cancel_event,
            )
            self._event_queue.put(_UiEvent("upgrade_done", results))

        self._async_loop.submit(_upgrade_task())

    def _on_cancel_upgrade(self) -> None:
        if not self._is_upgrading or self._cancel_event is None:
            return
        logger.warning("正在请求取消当前 OTA 升级...")
        self._cancel_btn.configure(state=tk.DISABLED)
        self._async_loop.call_soon_threadsafe(self._cancel_event.set)

    def _on_clear_log(self) -> None:
        self._log_text.configure(state=tk.NORMAL)
        self._log_text.delete("1.0", tk.END)
        self._log_text.configure(state=tk.DISABLED)

    def _on_close(self) -> None:
        if self._is_upgrading and self._cancel_event is not None:
            self._async_loop.call_soon_threadsafe(self._cancel_event.set)
        logging.getLogger("si_ota_updater").removeHandler(self._log_handler)
        self._async_loop.stop()
        self._root.destroy()

    # ------------------------------------------------------------------
    # UI Event Loop & Helpers
    # ------------------------------------------------------------------
    def _poll_events(self) -> None:
        try:
            while True:
                event = self._event_queue.get_nowait()
                self._handle_ui_event(event)
        except queue.Empty:
            pass
        finally:
            if self._root.winfo_exists():
                self._root.after(100, self._poll_events)

    def _handle_ui_event(self, event: _UiEvent) -> None:
        if event.kind == "log":
            self._append_log(str(event.payload))
        elif event.kind == "scan_done":
            devices: list[ScannedDevice] = event.payload
            self._devices = {d.address: d for d in devices}
            self._selected_addresses.intersection_update(self._devices.keys())
            self._device_statuses = {
                addr: self._device_statuses.get(addr, "待升级") for addr in self._devices
            }
            self._is_scanning = False
            self._refresh_device_tree()
            self._update_controls_state()
        elif event.kind == "scan_error":
            self._is_scanning = False
            self._update_controls_state()
            messagebox.showerror("扫描失败", f"BLE 扫描出错:\n{event.payload}")
        elif event.kind == "queue_progress":
            qp: QueueProgress = event.payload
            dp = qp.device_progress
            addr = dp.device_address
            if dp.stage == OtaStage.TRANSFERRING:
                status_text = f"传输中 {dp.percent:.1f}%"
            elif dp.stage == OtaStage.REBOOTING_TO_DFU:
                status_text = "切换 DFU 模式..."
            elif dp.stage == OtaStage.WAITING_FOR_DFU:
                status_text = "等待重启广播..."
            elif dp.stage == OtaStage.CONNECTING:
                status_text = "连接中..."
            elif dp.stage == OtaStage.STARTING_DFU:
                status_text = "启动 DFU..."
            elif dp.stage == OtaStage.FINALIZING:
                status_text = "校验并重启..."
            elif dp.stage == OtaStage.COMPLETED:
                status_text = "升级成功"
            elif dp.stage == OtaStage.CANCELLED:
                status_text = "已取消"
            elif dp.stage == OtaStage.FAILED:
                status_text = "升级失败"
            else:
                status_text = dp.message or dp.stage.value

            self._device_statuses[addr] = status_text
            self._update_tree_status(addr, status_text)

            self._device_progress_var.set(dp.percent)
            self._device_label_var.set(
                f"当前设备 ({qp.current_index + 1}/{qp.total_devices}): "
                f"{dp.device_name} [{addr}] - {dp.message or status_text}"
            )

            overall_pct = (
                (qp.current_index + (dp.percent / 100.0)) / max(1, qp.total_devices)
            ) * 100.0
            self._overall_progress_var.set(min(100.0, overall_pct))
            self._overall_label_var.set(
                f"总进度: {qp.current_index + 1} / {qp.total_devices} "
                f"(成功 {qp.completed_count}, 失败 {qp.failed_count})"
            )
        elif event.kind == "device_finished":
            res: DeviceUpgradeResult = event.payload
            if res.success:
                status = f"成功 ({res.duration_seconds:.1f}s)"
            elif res.cancelled:
                status = "已取消"
            else:
                status = f"失败: {res.error or '未知错误'}"
            self._device_statuses[res.device.address] = status
            self._update_tree_status(res.device.address, status)
        elif event.kind == "upgrade_done":
            results: list[DeviceUpgradeResult] = event.payload
            self._is_upgrading = False
            self._cancel_event = None
            self._update_controls_state()

            ok = sum(1 for r in results if r.success)
            cancelled = sum(1 for r in results if r.cancelled)
            failed = sum(1 for r in results if not r.success and not r.cancelled)
            self._overall_progress_var.set(100.0 if cancelled == 0 else self._overall_progress_var.get())
            self._overall_label_var.set(
                f"总进度: 完成 (成功 {ok}, 失败 {failed}, 取消 {cancelled})"
            )
            self._device_label_var.set("当前设备: 空闲")
            messagebox.showinfo(
                "升级结束",
                f"批量 OTA 升级结束：\n成功: {ok}\n失败: {failed}\n取消: {cancelled}",
            )

    def _visible_devices(self) -> list[ScannedDevice]:
        devices = list(self._devices.values())
        if self._filter_ota_var.get():
            devices = [d for d in devices if d.has_ota_service]
        return devices

    def _refresh_device_tree(self) -> None:
        self._tree.delete(*self._tree.get_children())
        for dev in self._visible_devices():
            checked = "[x]" if dev.address in self._selected_addresses else "[ ]"
            rssi_text = str(dev.rssi) if dev.rssi is not None else "-"
            ota_text = "是" if dev.has_ota_service else "否"
            status_text = self._device_statuses.get(dev.address, "待升级")
            self._tree.insert(
                "",
                tk.END,
                iid=dev.address,
                values=(checked, dev.display_name, dev.address, rssi_text, ota_text, status_text),
            )

    def _update_tree_status(self, address: str, status_text: str) -> None:
        if self._tree.exists(address):
            self._tree.set(address, "status", status_text)

    def _update_controls_state(self) -> None:
        busy = self._is_scanning or self._is_upgrading
        normal_if_idle = tk.DISABLED if busy else tk.NORMAL
        self._browse_btn.configure(state=normal_if_idle)
        self._scan_btn.configure(state=normal_if_idle)
        self._select_all_btn.configure(state=normal_if_idle)
        self._clear_sel_btn.configure(state=normal_if_idle)
        self._start_btn.configure(state=normal_if_idle)
        self._filter_check.configure(state=normal_if_idle)
        self._stop_on_err_check.configure(state=normal_if_idle)
        self._timeout_spin.configure(state=normal_if_idle)
        self._cancel_btn.configure(state=tk.NORMAL if self._is_upgrading else tk.DISABLED)
        self._scan_btn.configure(text="扫描中..." if self._is_scanning else "扫描设备")

    def _append_log(self, line: str) -> None:
        self._log_text.configure(state=tk.NORMAL)
        self._log_text.insert(tk.END, line + "\n")
        self._log_text.see(tk.END)
        self._log_text.configure(state=tk.DISABLED)


def main() -> None:
    """Launch the si-ota-updater GUI application."""
    root = tk.Tk()
    OtaUpdaterApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
