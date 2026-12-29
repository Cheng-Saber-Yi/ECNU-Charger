# ECNU-Charger（中文说明）

一个**独立开发的只读**校园充电桩空闲状态监测系统，内置 Schema v5 数据模型、PC/手机自适应监测面板、可选 HTTPS + `scrypt` 口令远程访问控制，以及开箱即用的**模拟演示模式**。

> **免责声明**：`ECNU-Charger` 为个人独立开发工具，**不代表华东师范大学或任何充电桩厂商的官方产品**。系统仅进行**只读状态观测**，不包含任何启动/停止充电、选择插口、选择金额或支付控制功能。

## 快速体验：模拟演示模式（无需真实二维码 / 微信 / 校园网）

支持 Python 3.11+，直接运行：

```bash
pip install -r requirements.txt
python tools/init_demo_db.py
```

- **Windows 一键启动**：双击 **`START_DEMO.bat`**
- **命令行启动**（PowerShell）：
  ```powershell
  $env:ECNU_DB = "$PWD\data\demo_ecnu_charger.db"
  python -u tools/server.py
  ```

打开浏览器访问 `http://127.0.0.1:8765/dashboard`。页面顶部会显示蓝色的 **`DEMO_SIMULATION`** 提示条，全部 13 台设备、130 个插口及 `9999...` 编号均为 100% 虚构数据，且 `init_demo_db.py` 严格拒绝写入 `ecnu_charger.db` 或 `mock_history.db`。按 `Ctrl+C` 即可停止。

## 核心特性
- **严格隔离公开代码与私人部署**：本仓库不包含真实设备二维码、私有认证配置、TLS 私钥、数据库、截图、日志、个人路径或真实 IP。
- **公开版默认 fail-closed**：`tools/round46_prod_writer.py` 默认 `PRODUCTION_WRITE_ENABLED = False`，避免误写生产库。
- **诚实采集状态展示**：区分“HTTP 看板正常”与“采集器实际运行中”（`MONITORING` / `STOPPED` / `PAUSED` / `ERROR`），过期数据显式标黄，不冒充实时。
- **安全远程访问（可选）**：默认仅绑定 `127.0.0.1:8765`，硬拒绝 `0.0.0.0` / `::`；远程模式强制要求指定网卡 IPv4 + 精确客户端 IP 白名单 + 加盐 `scrypt` 登录口令 + `TLS 1.2+`。
- **移动端适配**：窄屏（`<=700px`）自动切换卡片列表布局，iOS Safari 日期筛选框具备清晰标签。
- **无 AI / IDE 运行依赖**：Windows 启动脚本可独立于 Antigravity 或任何大模型 API 运行。

## 运行公开测试集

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
- 已正式采用 **MIT 开源许可证**（见 [LICENSE](LICENSE)）。
- 已通过脱离 IDE 与第三方 VPN 的实机独立运行验收（连续 6 轮 `13/13` 完整成功；首轮偶发弹窗/焦点瞬态失败严格拒写并自动恢复）。
- 所有敏感部署资产（真实二维码、`private/`、私钥、数据库、截图、日志、个人路径与真实 IP）均已严格剥离。
