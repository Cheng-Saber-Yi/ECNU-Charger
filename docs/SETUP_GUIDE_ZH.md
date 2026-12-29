# 完整安装与独立部署指南（SETUP GUIDE）

本文档说明 `ECNU-Charger v1.2.0` 从下载源码、运行 `SETUP.bat`、使用 Tkinter 图形化配置向导到通过 `START_ECNU_CHARGER.bat` 日常运维的完整步骤。

## 1. 环境要求

| 项目 | 要求 | 说明 |
|---|---|---|
| 操作系统 | Windows 10 / 11（64 位） | 真实 UIA 采集依赖 Windows 桌面与 PowerShell 5.1+ |
| Python | **Python 3.11+**（含 `venv` 与 `tkinter`） | 若缺失，请从 [python.org](https://www.python.org/downloads/windows/) 安装并勾选 **Add python.exe to PATH** |
| 目录兼容性 | 支持中文、空格、非系统盘（如 `D:\`、`E:\`） | 所有脚本均以 `%~dp0` 与 `Path(__file__).resolve()` 自动定位项目根目录 |
| 依赖包 | `cryptography>=42.0,<47.0` | 由 `SETUP.bat` 自动安装到项目独立 `.venv` 中，不污染系统 Python |
| 可选运行环境 | 桌面版微信 + 「麦希充」小程序 | 仅「真实监测模式」需要；「模拟演示」与「只读看板浏览」无需微信 |
| **不需要的软件** | **不需要** Antigravity、Clash Verge、任何 AI API、开发者账号或真实历史数据库（注：关闭 Clash Verge 的独立实机测试本轮尚未实施） | 入口脚本会自动清理父进程遗留的 `ECNU_*` 环境变量 |

## 2. 一键环境安装（`SETUP.bat`）

1. 双击项目根目录下的 **`SETUP.bat`**。
2. 脚本会依次执行：
   - 检测 Python 3.11+（优先 `py -3`，其次 `python`）。若未找到，显示官方网址与 `winget install --id Python.Python.3.13 -e --source winget` 命令后退出（退出码 `2`），**不会静默下载安装软件**。
   - 调用 `tools/setup_env.py`：
     - 创建独立虚拟环境 `.venv`（支持重复运行，已存在则复用）；
     - 安装 `requirements.txt` 并校验 `sqlite3`、`json`、`ssl`、`http.server`、`tkinter`、`cryptography`；
     - 检测可用端口（`8765`–`8769`）、当前 WLAN IPv4、SSID、aTrust 虚拟网卡状态；
     - 探测 PowerShell、微信进程与「麦希充」UIA 窗口（15 秒硬超时，避免挂起）；
     - 生成诊断报告至 `data/logs/setup_env_report.json`（已被 `.gitignore` 忽略）。
   - 自动启动图形化配置向导 `tools/setup_wizard_gui.py`。

> **命令行进阶选项**：`SETUP.bat --check-only --skip-pip --skip-uia --json` 可执行只读无副作用环境检查（不创建 `.venv`、不修改文件、不弹出 GUI）。

## 3. 图形化配置向导四步详解

### 3.1 使用模式
- **模拟演示模式（`demo`）**：100% 虚构数据，零风险体验管理端和学生共享端。
- **私人真实监测模式（`private_live`）**：监测自己有权访问的 `1..N` 台充电桩；默认仅监听 `127.0.0.1:8765`。
- **校园网学生共享模式（`campus_shared`）**：在私人监测基础上额外提供独立端口 `8766` 免登录脱敏共享页。**默认关闭且仅绑定 `127.0.0.1`**，未经学校授权与本人明确配置，不会扩大监听范围。

### 3.2 监测设备配置（消除硬编码 13 台限制）
- 支持 **1..N 台** 自定义设备：点击 **「添加设备 / 编辑选中 / 删除选中 / 导入 JSON/CSV」**。
- 每台设备字段：
  - 所属区域（如「东区车棚」「宿舍楼南侧」，自定义）；
  - 所属车棚/分组（如「第1排」）；
  - 设备展示名称（不可重复，注意区分品牌命名习惯）；
  - 品牌（`麦希充` / `电精灵` / `其他（实验性）`）及型号；
  - 真实设备编码（12–16 位纯数字，界面默认掩码隐藏，勾选「显示编码」可核对；自动拒绝重复编码、缺失字段、`0000...`/`1234...`/`9999...` 及同数字假编码；麦希充/电精灵已验证要求 14 位数字）；
  - 插口数量（1–100，默认 10）；
  - 插口编号方向（`front_view_right_to_left` 即正面 `10→01`，已验证默认；或 `front_view_left_to_right` 即 `01→末尾`）；
  - 正面左起顺序（可选正整数；现场不确定请留空，系统绝不自行推断）。
- **JSON/CSV 导入模板（示例为完全虚构占位结构）**：

```csv
area_name,group_label,display_name,brand,model,qr_code,port_count,physical_direction
东区车棚,第1排,东区1号,麦希充,M10,<替换为现场核验的14位数字编码>,10,front_view_right_to_left
```

- 点击 **「校验并保存注册表」** 后，将原子写入本地 gitignore 文件：
  - `data/registry/device_identity_master.json`
  - `data/registry/socket_identity_master.json`
  - `private/device_codes.json`

### 3.3 数据库自动初始化与安全保护
- **新建 Schema v5 数据库**：自动创建完整表、外键约束、防废弃编码与防跨设备改绑触发器及视图，支持 `1..N` 台设备和 `1..100` 口/台，**严格拒绝覆盖已有文件**。
- **备份并检查升级**：对已有数据库先执行 WAL-safe 在线备份并拷贝至临时目录完成 `integrity_check` + `foreign_key_check` 独立恢复校验，再给出升级建议（绝不自动覆写旧库）。
- **本地真实监测写入授权**：公开仓库默认 `PRODUCTION_WRITE_ENABLED = False`。用户核对无误后，勾选确认框并点击 **「保存本地写入授权」**，写入本地 `private/prod_write_auth.json`（精确绑定目标数据库绝对路径，**拒绝**绑定 `mock_history.db` 或 `demo*` 演示库），从此无需手动编辑 Python 源码。

### 3.4 网络与安全配置（免手改 JSON）
- 自动检测当前 WLAN IPv4、SSID、aTrust 状态与端口占用情况；支持 DHCP 地址漂移提醒。
- 私人远程模式可直接在图形界面完成：
  - **设置 / 重置私人访问口令**：至少 10 位，加盐 `scrypt` 哈希保存至 `private/auth_config.json`（零明文）；
  - **修改访问口令**：校验旧口令后原子更新 `credential_version`，运行中服务旧会话立即失效；
  - **签发本地私有根 CA 与服务器证书**：自动绑定 `SAN=127.0.0.1,<当前IPv4>`；**仅限个人设备安装私有 CA，严禁要求普通同学安装个人 Root CA**；
  - **生成最小权限防火墙命令**：仅显示单 IP、单端口、指定程序路径的 PowerShell 参考命令，**程序绝不自动修改 Windows 防火墙**。

## 4. 统一运行控制面板（`START_ECNU_CHARGER.bat`）

双击 **`START_ECNU_CHARGER.bat`** 即可管理全部组件：

| 按钮 | 功能 | 安全/隔离保证 |
|---|---|---|
| 启动监测 | 启动私人管理端与采集器（默认 300s 间隔） | 检查麦希充窗口可见性、防重复启动、提示多机分工 |
| 停止监测 | 优雅停止本目录所属的监测进程 | 按 `<项目目录>\tools\` 精确归属过滤，绝不误杀其他项目 |
| 打开私人管理端 | 浏览器打开 `http(s)://127.0.0.1:8765/dashboard` | 远程模式下保持 HTTPS + `scrypt` 认证不变 |
| 打开学生共享端 | 浏览器打开 `http://127.0.0.1:8766/public` | 仅展示严格白名单脱敏状态 |
| 启停学生共享端 | 独立启动/停止 `8766` 共享服务 | 不干扰私人端 `8765` 或采集器 |
| 编辑设备配置 | 重新打开 `setup_wizard_gui.py` | 保留既有配置与数据库 |
| 导出脱敏数据 | 导出 `public_status.json` 快照 | 零设备码、零隐私、可物理隔离部署 |
| 数据库备份 | 执行 WAL-safe 在线备份与独立恢复校验 | 输出 SHA-256 与校验清单 |
| 故障诊断 | 运行环境/端口/微信/UIA 全项检查（硬超时） | 无需打开终端 |
| 检查更新 | 只读查询 GitHub Latest Release（5s 超时） | 零遥测，断网不影响本地运行 |

## 5. 停止监测、关闭服务与清理步骤

1. 在 **`START_ECNU_CHARGER.bat`** 控制面板点击 **「停止监测」**（优雅等待当前数据库事务提交并退出）。
2. 如已启用学生共享端，点击 **「启停学生共享端」**（或双击 `STOP_PUBLIC_DASHBOARD.bat`）停止 `8766`。
3. 确认无残留运行进程后再关闭控制面板；如需彻底卸载，备份 `data/*.db` 后直接删除项目文件夹即可（本项目不会修改系统级 Python 或自动修改 Windows 防火墙）。

## 6. 长期校园共享部署说明

若计划将学生共享端由「本机/小范围受控测试」扩展为全校长期服务，请阅读 [管理员部署指南](ADMIN_DEPLOYMENT_GUIDE_ZH.md)，重点评估学校网络管理授权、固定内网域名/IP、学校反向代理或可信 HTTPS（禁止让普通同学安装个人 Root CA）以及主机持续运行策略。
