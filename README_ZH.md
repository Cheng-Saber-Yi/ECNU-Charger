# ECNU-Charger（中文说明）

一个**独立开发的只读**校园充电桩空闲状态监测系统。`v1.1.0` 在完整保留 `v1.0.0` 私人管理端（HTTPS + 加盐 `scrypt` 登录认证，端口 `8765`）的基础上，正式新增**进程隔离的免登录校园学生共享端**（端口 `8766`，**默认关闭**）。

> **免责声明**：本项目为**个人开发的非官方校园便民工具**，数据来源于麦希充小程序状态展示，仅供参考，实际情况以现场为准。不代表华东师范大学或任何充电运营商官方产品；仅提供只读状态展示，不包含任何充电启停、选口、金额选择或支付控制功能。

## 四种使用方式一览

| 使用方式 | 适用对象 | 登录 / 证书要求 | 网络与默认状态 | 入口脚本 |
|---|---|---|---|---|
| **1. 模拟演示** | 开发者/同学体验界面与 API（100% 虚构数据） | **不需要** | `127.0.0.1:8765` / `127.0.0.1:8766` | `START_DEMO.bat` / `START_PUBLIC_DASHBOARD.bat --demo` |
| **2. 私人真实监测** | 本人电脑或本人手机/iPad 监测已授权设备 | 本机免登；远程强制 HTTPS + `scrypt` 口令 | `127.0.0.1:8765`（或单 IP 校园网/aTrust HTTPS） | `START_LOCAL_MONITOR.bat` / `START_MONITOR.bat` |
| **3. 校园网免登录共享** | 连接 `ECNU-1X` 的同学浏览器直看（免装 Python/GitHub） | **免登录、免装个人 Root CA** | 端口 `8766`，**默认关闭**、仅回环；需明确授权后再扩大监听 | `START_PUBLIC_DASHBOARD.bat` |
| **4. 校外官方 aTrust 访问** | 校外通过学校官方 `aTrust` 访问共享端 | 页面免登录（由学校官方 `aTrust` 负责接入认证） | **采集机保持 `aTrust` 关闭**；须遵守学校网络管理及资源授权要求 | `START_PUBLIC_DASHBOARD.bat` |

## 核心特性（`v1.2.0`）
- **一键安装与独立部署向导（新）**：新增 `SETUP.bat` + `tools/setup_env.py`（检测 Python 3.11+、自动创建 `.venv`、兼容中文/空格/非系统盘路径、端口与 WLAN 检测、硬超时 UIA 探测，支持幂等重跑）及轻量 Tkinter 图形向导 `tools/setup_wizard_gui.py`（模式选择 → 1..N 台设备增删改与 JSON/CSV 导入 → Schema v5 自动建库与备份保护 → 网络/口令/本地 TLS 配置）。
- **统一运行控制面板（新）**：新增 `START_ECNU_CHARGER.bat` + `tools/app_launcher_gui.py`，集成启停监测、打开私人/学生端、编辑设备、导出脱敏数据、数据库备份、故障诊断与只读更新检查；采用有序关闭事件（`_closing`）与 `_safe_after` 守卫防止关窗线程竞争。
- **消除硬编码 13 台假设与实验性隔离（新）**：采集计划、共享与私人接口、双端前端均支持自定义区域、`1..N` 台设备及 `1..100` 插口。**当前实机自动采集仅验证 14 位编码、10 口「麦希充」及「电精灵」（正面 `10→01`）设备**；其余设备类型、插口数或方向仍属实验性配置，已硬排除出真实采集队列。
- **显式本地写入授权（新）**：公开仓库仍保持 `PRODUCTION_WRITE_ENABLED = False`；本地真实监测可通过向导写入 `private/prod_write_auth.json`（精确绑定目标库路径，拒绝 `mock_history.db` / `demo*`），免改 Python 源码。
- **双端进程严格隔离**：共享端 `tools/public_server.py`（`8766`）与私人端 `tools/server.py`（`8765`）完全解耦，共享端**默认关闭**、仅允许 `GET`/`HEAD`（其余方法返回 `405`），校园网长期共享需获得学校适当授权。
- **零敏感信息暴露**：共享接口通过 `tools/public_status_schema.py` 以 `?mode=ro` + `PRAGMA query_only=ON` 只读读取，严格按白名单输出并拦截设备码（含脱敏码）、二维码、内部 ID、凭证、私钥、路径、IPv4、PID、日志与历史接口；另提供 `tools/public_status_exporter.py` 支持物理隔离快照导出。
- **移动端 / iPad 响应式页面**：适配 `375px`/`390px`/`768px`/`1024px`/`1440px` 无横向滚动，保留信息楼北侧 `2→1→3` 与图书馆东侧 5 组确认布局（不推断组内左右），正面视图 `10→01`，支持“仅看有空闲”筛选与快速跳转芯片，内联 SVG 图标（消除 `/favicon.ico` `404`），页面每 30 秒读取共享数据、底层每 300 秒采集一次。
- **过期与部分失败诚实处理**：数据过期（`>420s`）、采集停止、离线、部分失败或低置信度设备**绝不计入当前确认空闲数量**，醒目标示 `过期` / `PARTIAL_STALE`；内置 5s 内存 TTL 缓存、单 IP 限流（`429`）与最大并发信号量。
- **安全默认值**：公开仓库 `PRODUCTION_WRITE_ENABLED = False`，共享端 `enabled: false` 且仅绑定 `127.0.0.1:8766`，拒绝通配绑定，未经显式授权标志拒绝非回环监听，不自动修改 Windows 防火墙。

## 快速开始（`v1.2.0` 简化 6 步流程）

1. 从 GitHub Release 下载 **`ECNU-Charger-v1.2.0.zip`** 并解压（支持中文路径、空格与非系统盘）。
2. 双击 **`SETUP.bat`**（自动检测 Python 3.11+、创建独立 `.venv` 并安装依赖）。
3. 按图形化向导配置自己的设备（`1..N` 台，默认支持导入 JSON/CSV）。
4. 自动初始化全新 **Schema v5** 数据库（如需真实采集，在向导第 3 步勾选本地写入授权）。
5. 双击 **`START_ECNU_CHARGER.bat`** 打开统一运行控制面板。
6. 启动独立监测（推荐首次先用「模拟演示模式」体验）。

> 详细图文流程请直接查看：[快速入门](docs/QUICK_START_ZH.md) · [完整安装指南](docs/SETUP_GUIDE_ZH.md) · [故障排查](docs/TROUBLESHOOTING_ZH.md)。

### 命令行快速体验（演示模式）

```bash
git clone https://github.com/Cheng-Saber-Yi/ECNU-Charger.git
cd ECNU-Charger
pip install -r requirements.txt
python tools/init_demo_db.py
START_PUBLIC_DASHBOARD.bat --demo
```
访问 `http://127.0.0.1:8766/public`；状态检查 `STATUS_PUBLIC_DASHBOARD.bat`，独立停止 `STOP_PUBLIC_DASHBOARD.bat`。

## 实测验收状态与长期部署说明
- **已完成（受控小范围实机测试）**：
  - 校园网 `ECNU-1X` 下手机与 iPad 免登录、免装证书访问（含微信内置浏览器）；
  - 校外 4G/5G + 官方 `aTrust` 免登录访问共享端（私人端 `8765` 不可达）；
  - 3 轮 × 300 秒真实采集联动：实际成功率为 **`38/39` 台次（`97.4%`）**、`380/390` 插口次、`0` 重复、`0` 异常写入。其中第 1 轮 `12/13`（1 台遇瞬态 `expected_modal_got_home` 被写门控安全拦截，共享端诚实切换 `PARTIAL_STALE` / `collector: ERROR`），第 2–3 轮自动恢复至 **`13/13`（`100%`）**（`LIVE`），实时监测到空闲数变化 `13 → 16 → 19`，双端新鲜设备零差异、零敏感信息泄漏。
- **尚未实施（长期全校部署）**：
  - 全校范围开放监听、固定内网地址/域名与可信 HTTPS（学校反向代理/PKI，禁止要求普通同学安装个人 Root CA）均**尚未实施**，需在符合华师大网络管理与资源授权要求后再行推进。

## 自动化测试与验证边界（`v1.2.0`）

```bash
python -m unittest discover -s tests -v
```
- **自动化测试**：通过 **`49/49`** 项测试（`v1.1.0` 全部 `32` 项回归 + `17` 项一键安装、向导、建库、验证、实验性排除与关窗线程安全测试）。
- **独立目录实机采集**：在跨盘符隔离目录（含中文 + 空格路径）使用 2 台已核验 10 口设备（麦希充 + 电精灵）运行 3 轮 × 300s 采集，实际成功率 **`5/6`（`83.3%`）**（第 1 轮遇瞬态 `expected_modal_got_home` 安全拦截，后续两轮均为 **`2/2`**，`8765`/`8766` 逐口 `0` 差异）。
- **尚未验证项目（诚实标注）**：
  - 真正另一台全新物理 Windows 电脑：**尚未实测**（仅在当前电脑跨盘符隔离目录验证）；
  - 无 Python 环境安装引导：**仅完成模拟验证**（通过 `cmd.exe` 收缩 `PATH`）；
  - 关闭 Clash Verge 的独立运行测试：**本轮尚未实施**（代码零代理/AI API 依赖）。

## 文档导航
- [快速入门指南（v1.2.0）](docs/QUICK_START_ZH.md)
- [完整安装与独立部署指南](docs/SETUP_GUIDE_ZH.md)
- [常见故障排查指南](docs/TROUBLESHOOTING_ZH.md)
- [学生使用指南](docs/STUDENT_GUIDE_ZH.md)
- [管理员部署指南](docs/ADMIN_DEPLOYMENT_GUIDE_ZH.md)
- [公开数据字段说明](docs/PUBLIC_DATA_FIELDS.md)
- [系统架构说明](docs/ARCHITECTURE.md)
- [安装与配置指南（私人端）](docs/INSTALL_AND_CONFIG_ZH.md)
- [用户操作手册（私人端）](docs/USER_GUIDE_ZH.md)
- [安全策略](SECURITY.md)
- [变更日志](CHANGELOG.md)
- [开源许可证（MIT）](LICENSE)
