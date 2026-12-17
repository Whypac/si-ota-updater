# si-ota-updater

针对 Silicon Labs MCU（如 EFR32 / BGM 系列）的蓝牙 OTA（Over-The-Air）固件升级工具。

工具运行于 Windows 10/11 环境，使用 Python 实现，面向运行 **Silicon Labs Bluetooth AppLoader OTA DFU** Bootloader 的目标设备，支持多设备选中后的逐个批量 OTA 升级。

## 功能特性

- **固件选择**：提供文件选择框，用于选择 Silicon Labs `.gbl` 格式固件文件。
- **蓝牙设备扫描**：提供扫描设备按钮，通过本机蓝牙适配器发现周边 BLE 设备。
- **设备列表与多选**：在设备列表中展示扫描到的设备信息（如设备名称、MAC 地址、信号强度 RSSI 等），支持勾选一个或多个目标设备。
- **逐个队列式 OTA 升级**：选中目标设备与 `.gbl` 固件后，按顺序逐个连接设备并执行 OTA 固件升级，实时反馈每个设备的升级进度与结果。

## 环境与前提条件

### PC 端要求
- **操作系统**：Windows 10 / Windows 11
- **硬件**：具备支持 BLE（Bluetooth Low Energy）的蓝牙适配器
- **运行环境**：Python 3.10 及以上版本（桌面界面基于 Python 标准库 `tkinter`，无需额外安装 GUI 框架；BLE 通信基于 `bleak`）

### MCU 端要求
- 目标 Silicon Labs MCU 必须已烧录并运行 **Bluetooth AppLoader OTA DFU** Bootloader（Gecko Bootloader + Bluetooth AppLoader）。
- 应用程序需集成 Silicon Labs OTA Service（或设备已处于 AppLoader DFU 广播模式），以支持通过 BLE 触发进入 DFU 模式并接收 `.gbl` 固件。

## Silicon Labs AppLoader OTA DFU 流程概览

本工具遵循 Silicon Labs 标准 Bluetooth AppLoader OTA DFU 协议：

- **OTA Service UUID**：`1d14d6ee-fd63-4fa1-bfa4-8f47b42119f0`
- **OTA Control Characteristic UUID**：`f7bf3564-fb6d-4e53-88a4-5e37e0326063`
- **OTA Data Characteristic UUID**：`984227f3-34fc-4045-a5d0-2c581f81a153`

单台设备的典型升级步骤：
1. 连接目标 BLE 设备并发现 OTA Service。
2. 若设备当前运行在应用模式（未暴露 OTA Data 特征），向 `OTA Control` 写入 `0x00` 触发重启进入 AppLoader DFU 模式，随后断开并重新扫描/连接该设备。
3. 在 AppLoader DFU 模式下，向 `OTA Control` 写入 `0x00` 开始 OTA 传输。
4. 按协商后的 ATT MTU 分片，将 `.gbl` 固件数据写入 `OTA Data` 特征。
5. 数据传输完成后，向 `OTA Control` 写入 `0x03` 结束 OTA，MCU 校验固件并重启运行新固件。

## 使用流程

1. 启动工具。
2. 点击选择框选取待升级的 `.gbl` 固件文件。
3. 点击**扫描设备**按钮搜索周边 BLE 设备。
4. 在设备列表中勾选需要升级的一台或多台设备。
5. 点击开始升级，工具将按顺序逐个对选中设备执行 OTA 升级并展示状态与日志。

## 目录结构

```text
si-ota-updater/
├── main.py                      # GUI 启动入口
├── pyproject.toml               # 项目元数据与依赖声明
├── requirements.txt             # Python 依赖列表
├── si_ota_updater/
│   ├── models.py                # 协议常量、数据模型、固件校验与异常定义
│   ├── ble_adapter.py           # BLE 抽象接口与 Bleak (WinRT) 实现
│   ├── ota_protocol.py          # Silicon Labs AppLoader OTA DFU 状态机
│   ├── upgrade_queue.py         # 多设备顺序升级队列调度器
│   ├── async_bridge.py          # 后台 asyncio 事件循环线程桥接
│   └── gui.py                   # tkinter / ttk 桌面界面
└── tests/                       # 无硬件 Mock 单元测试
```

## 安装与运行

### 1. 安装依赖

```powershell
pip install -r requirements.txt
```

### 2. 启动工具

```powershell
python main.py
```

### 3. 运行单元测试

```powershell
python -m unittest discover -s tests -v
```

### 4. 打包独立可执行文件（Windows `.exe`）

```powershell
python -m PyInstaller --onefile --windowed --clean --name si-ota-updater --distpath bin --collect-submodules bleak --collect-submodules winrt main.py
```

打包完成后，可直接双击运行 `bin\si-ota-updater.exe`。
