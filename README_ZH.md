# ECNU-Charger（中文说明）

一个**独立开发的只读**校园充电桩空闲状态监测系统，内置 Schema v5 数据模型、PC/手机自适应监测面板、可选 HTTPS + 加盐 `scrypt` 口令远程访问控制，以及开箱即用的**模拟演示模式**。

> **免责声明**：`ECNU-Charger` 为个人独立开发工具，**不代表华东师范大学或任何充电桩厂商的官方产品**。系统仅进行**只读状态观测**，不包含任何启动/停止充电、选择插口、选择金额或支付控制功能。

## 四种运行模式一览

| 模式 | 适用人群 | 是否需要真实设备码/微信 | 网络范围 | 启动脚本 |
|---|---|---|---|---|
| **1. 模拟演示模式** | 首次了解界面与 API 的任何用户 | **不需要**（100% 虚构数据） | 仅本机 `127.0.0.1` | `START_DEMO.bat` |
| **2. 真实充电桩监测模式** | 个人电脑本机实时查看自己有权访问的充电桩 | 需要（自备 `data/registry/` + 微信小程序） | 仅本机 `127.0.0.1` | `START_LOCAL_MONITOR.bat` |
| **3. 校园网远程访问模式** | 校内 Wi-Fi 环境下用手机/iPad 查看看板 | 需要（同工位电脑采集） | 校园网 + 单 IP 白名单 + HTTPS + 口令 | `START_MONITOR.bat` |
| **4. 校外 aTrust 访问模式** | 校外通过学校官方 aTrust 查看看板 | 需要（**电脑关 aTrust，手机开 aTrust**） | 官方 aTrust + 单 IP 白名单 + HTTPS + 口令 | `START_MONITOR.bat` |

## 快速体验：模拟演示模式（推荐首次运行）

```bash
git clone https://github.com/Cheng-Saber-Yi/ECNU-Charger.git
cd ECNU-Charger
pip install -r requirements.txt
python tools/init_demo_db.py
```

- **Windows 一键启动**：双击 **`START_DEMO.bat`**
- **命令行启动**（PowerShell）：
  ```powershell
  $env:ECNU_DB = "$PWD\data\demo_ecnu_charger.db"
  python -u tools/server.py
  ```
浏览器访问 `http://127.0.0.1:8765/dashboard`。页面顶部会显示蓝色的 **`DEMO_SIMULATION`** 提示条，所有设备与 `9999...` 编号均为虚构数据，按 `Ctrl+C` 停止。

## 华师大其他同学如何使用真实设备？
- **不必填满 13 台设备**：只需配置自己有权访问且现场核对过的 **1..N 台** 设备即可。
- 公开仓库不含任何真实设备二维码/编号，请对照 `data_demo_template/` 的 JSON 结构，在本地 `.gitignore` 保护的 `data/registry/` 中自行创建配置。
- 完整流程（下载、安装依赖、配置设备、登录麦希充、一键启动、安全停止、修改访问密码及远程 HTTPS/aTrust 设置）请阅读：
  - [安装与配置指南](docs/INSTALL_AND_CONFIG_ZH.md)
  - [用户操作手册](docs/USER_GUIDE_ZH.md)

## 常用维护命令
- **修改看板访问口令**（不重签 TLS 证书、不动数据库、旧会话立即失效）：
  ```powershell
  python tools\auth_tls_setup.py change-password
  ```
- **运行公开测试集**：
  ```bash
  python -m unittest discover -s tests -v
  ```

## 文档导航
- [安装与配置指南](docs/INSTALL_AND_CONFIG_ZH.md)
- [用户操作手册](docs/USER_GUIDE_ZH.md)
- [系统架构说明](docs/ARCHITECTURE.md)
- [安全策略](SECURITY.md)
- [开源许可证（MIT）](LICENSE)
- [变更日志](CHANGELOG.md)

## 当前版本状态（`v1.0.0`）
- 正式采用 **MIT 开源许可证**（见 [LICENSE](LICENSE)）。
- 已通过脱离 Antigravity 与第三方 VPN 的实机独立运行验收（连续 6 轮 `13/13` 完整成功；首轮偶发弹窗/焦点瞬态失败严格拒写并自动恢复）。
- 已知未测项：新版界面 iPad 横屏实拍及校外 iPad + aTrust 组合仍标注为 `NOT_TESTED`。
