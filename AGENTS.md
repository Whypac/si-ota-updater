# AGENTS.md

本文件为参与 `si-ota-updater` 开发的 AI Agent 提供项目上下文、协议约定与工程规范。

## 项目目标

构建一个运行在 **Windows 10/11** 下的 **Python** 桌面工具，通过 PC 蓝牙适配器对 **Silicon Labs MCU**（如 EFR32 / BGM 系列）执行 BLE OTA 固件升级。

### 核心功能需求
1. **选择 `.gbl` 固件文件**：提供文件选择框，校验文件存在且扩展名为 `.gbl`。
2. **扫描 BLE 设备**：提供“扫描设备”按钮，调用系统蓝牙扫描周边 BLE 设备。
3. **设备选择列表**：展示扫描结果（设备名、BLE 地址、RSSI、是否包含 OTA Service 等），支持多选。
4. **逐个顺序 OTA 升级**：选中目标设备与 `.gbl` 固件后，按顺序**逐个**执行 OTA 升级（不并发连接多台设备，避免 Windows 蓝牙栈稳定性问题），并在界面上反馈整体进度、单设备进度、状态与错误日志；单台设备失败时应记录原因并能继续或按策略处理后续设备。

## 目标平台与技术约束

- **操作系统**：Windows 10 / 11（基于 WinRT BLE 栈）。
- **语言**：Python 3.10+。
- **BLE 通信**：使用 `bleak`（对 Windows WinRT BLE 支持成熟，基于 `asyncio`）。
- **GUI 框架**：使用 Python 标准库自带的 `tkinter`（配合 `tkinter.ttk`），保持零额外 GUI 依赖，且界面层与核心 BLE/OTA 逻辑解耦。由于 `bleak` 基于 `asyncio`，GUI 主线程与 `asyncio` 事件循环的桥接应采用**后台线程运行独立 `asyncio` 事件循环 + 线程安全队列（`queue.Queue`）配合 `root.after()` 定时刷新 UI**，避免阻塞主线程或跨线程直接操作 `tkinter` 控件。
- **终端环境**：开发与测试脚本需兼容 Windows PowerShell。

## Silicon Labs Bluetooth AppLoader OTA DFU 协议要点

目标 MCU 运行 **Bluetooth AppLoader OTA DFU** Bootloader，实现时必须遵循以下协议细节：

### 标准 UUID
- **OTA Service**：`1d14d6ee-fd63-4fa1-bfa4-8f47b42119f0`
- **OTA Control Characteristic**：`f7bf3564-fb6d-4e53-88a4-5e37e0326063`
- **OTA Data Characteristic**：`984227f3-34fc-4045-a5d0-2c581f81a153`

### 升级状态机
1. **连接与模式判断**：
   - 连接设备并获取 GATT 服务。
   - 若仅存在 `OTA Control` 而不存在 `OTA Data`，说明设备处于 **Application 模式**；若同时存在 `OTA Data`，说明已处于 **AppLoader DFU 模式**。
2. **从应用模式切换至 AppLoader 模式**：
   - 向 `OTA Control` 写入 `0x00`（Write With Response）。
   - 设备会主动断开并重启进入 AppLoader（通常保持相同 MAC 地址，设备名可能变为 `OTA` 或仅广播 OTA Service）。
   - 需等待断开完成，并在超时范围内重新扫描/等待设备重新广播后再建立连接。注意 Windows BLE GATT 缓存问题：重新连接后应确保获取最新的服务与特征列表。
3. **开始传输**：
   - 在 AppLoader 模式下，向 `OTA Control` 写入 `0x00`（Write With Response）开启 DFU。
4. **分片发送 `.gbl` 数据**：
   - 将 `.gbl` 文件按有效载荷大小分片写入 `OTA Data`（通常 `chunk_size = max(20, mtu - 3)`，具体受 `bleak` 客户端 `mtu_size` 与特征属性限制）。
   - 根据 `OTA Data` 特征支持的属性选择 `Write Without Response`（优先，速度更快）或 `Write With Response`；必要时注意发送节流或分批同步，避免 Windows BLE 写队列溢出导致丢包。
   - 实时汇报已发送字节数与总字节数。
5. **结束传输**：
   - 所有数据写入完成后，向 `OTA Control` 写入 `0x03`（Write With Response）通知 MCU 结束 OTA、校验镜像并重启。
   - 正确关闭连接并留出短暂间隔再进行下一台设备的升级。

### 常见异常处理
- 连接超时、设备重启后未重新出现、GATT 特征缺失、写入失败或中途断连均应抛出结构化异常并清理连接资源。
- 取消升级操作应能安全中断当前任务并释放 BLE 连接。

## 架构与编码规范

- **分层设计**：
  - **BLE / OTA 核心层**：纯异步 Python 模块，不依赖任何 GUI 库，负责设备扫描、AppLoader OTA 协议状态机、顺序队列调度及进度回调。
  - **UI 层**：仅负责用户交互（文件选择、扫描按钮、设备列表、升级控制、进度与日志显示），通过回调或事件队列接收核心层状态。
- **可测试性**：
  - BLE 客户端交互应便于抽象与 Mock，使 OTA 状态机、分片逻辑、队列调度与错误处理可以在无实体硬件的环境中通过单元测试验证。
- **日志与可观测性**：
  - 使用 Python 标准 `logging` 模块记录关键阶段（扫描、连接、模式切换、MTU、分片进度、结束码、异常堆栈），便于现场排查 BLE 问题。
- **文档同步**：
  - 当确定依赖列表、目录结构、打包方式或运行命令后，应及时更新 `README.md` 与本文件。
