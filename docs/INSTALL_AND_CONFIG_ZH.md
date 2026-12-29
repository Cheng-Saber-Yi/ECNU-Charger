# 安装与配置指南

> 本项目为独立开发的只读监测工具，不代表华东师范大学或任何充电桩厂商官方产品。

## 1. 环境要求与下载
- **获取源码**：克隆 `https://github.com/Cheng-Saber-Yi/ECNU-Charger` 或下载 Release 页面中的 `ECNU-Charger-v1.0.0.zip` 并解压。
- **演示模式 & 看板浏览**：Python 3.11+（Windows / macOS / Linux）。
- **实机 UIA 采集模式**：Windows 10/11 + 微信桌面端（已登录并打开「麦希充」小程序首页），电脑接通电源时不自动睡眠。

## 2. 安装依赖
```bash
python -m venv .venv
# Windows PowerShell:
.\.venv\Scripts\Activate.ps1
# macOS / Linux:
source .venv/bin/activate

pip install -r requirements.txt
```
> 唯一第三方运行时依赖为 `cryptography>=42.0,<47.0`（仅在启用可选 HTTPS 证书签发时使用；看板与演示模式仅依赖 Python 标准库）。

## 3. 模式一：模拟演示模式（零真实设备依赖）
```bash
python tools/init_demo_db.py
```
Windows 用户可直接双击 `START_DEMO.bat`，其他系统执行：
```bash
ECNU_DB=./data/demo_ecnu_charger.db python -u tools/server.py
```
浏览器打开 `http://127.0.0.1:8765/dashboard`（顶部可见蓝色 `DEMO_SIMULATION` 横幅）。`init_demo_db.py` 严格拒绝写入 `ecnu_charger.db` / `mock_history.db`。

## 4. 模式二：真实充电桩监测模式（本机 `127.0.0.1`）
### 4.1 华师大同学如何配置自己有权访问的设备？
- **不需要填满 13 台**：你可以仅填写自己实际常用、且现场核验过编号的 **1..N 台** 设备。
- **配置步骤**（所有私人文件均被 `.gitignore` 忽略，**切勿提交至 GitHub**）：
  1. 新建 `data/registry/` 目录。
  2. 复制 `data_demo_template/device_identity_demo.example.json` → `data/registry/device_identity_master.json`，将虚构条目替换为你现场核验的设备名称、品牌、型号、14 位二维码编号及分组顺序（注意部分品牌名称带“机”字、部分不带，请严格保持一致）。
  3. 复制 `data_demo_template/socket_identity_demo.example.json` → `data/registry/socket_identity_master.json`，按实际设备保留每台 1..10 号插口定义（`front_view_right_to_left`）。
  4. 准备本地 Schema v5 SQLite 数据库 `data/ecnu_charger.db`（参考 `migrations/v5/schema_v5.sql`）。
  5. 确认无误后，在本地副本 `tools/round46_prod_writer.py` 中显式将 `PRODUCTION_WRITE_ENABLED` 设为 `True`（公开仓库默认为 `False` 以防误写）。
- **哪些操作目前仍需人工完成？**
  - 现场扫码/核对设备编号并填入本地 `data/registry/`；
  - 桌面端微信登录并把「麦希充」放在主屏幕可见首页；
  - 开启远程访问时手动添加单 IP 防火墙规则并在手机信任私有 CA。
  - *(后续可选简化方向：增加交互式设备清单生成向导，进一步减少手动编辑 JSON。)*

### 4.2 初始化本地配置（可选）
```bash
python tools/monitor_ctl.py init-config
```
生成 `private/monitor_config.json`。仅使用本机模式（`START_LOCAL_MONITOR.bat`）时，即使不创建该文件也会安全回退为 `local_only` / `127.0.0.1:8765`。

## 5. 模式三：校园网远程访问模式（HTTPS + 登录口令）
### 5.1 设置初始访问口令
```powershell
python tools\auth_tls_setup.py init-auth --username owner
```
口令至少 10 位，本机交互输入不回显，仅保存加盐 `scrypt` 哈希至 `private/auth_config.json`。

### 5.2 修改看板访问口令（无需重签证书）
```powershell
python tools\auth_tls_setup.py change-password
```
- 先交互校验当前口令，再两次输入新口令（均不回显、不保存明文、不进日志）；
- 继续采用随机盐 `scrypt` 哈希并递增 `credential_version`；
- **校验或输入失败时原文件字节不变**；
- **不重新生成 TLS 证书、不影响生产数据库与历史数据**；
- **运行中的 `server.py` 会自动热重载并立即使所有旧登录会话失效**。
- *（如遗忘当前口令，可在本机物理终端执行 `python tools\auth_tls_setup.py init-auth --username owner` 重设，同样立即使旧会话失效。）*

### 5.3 生成本地私有根 CA 与服务器证书
```powershell
python tools\auth_tls_setup.py init-tls --ip <YOUR_CAMPUS_IPV4>
```
- **严禁分享或提交** `private/tls/ecnu_local_ca.key` 和 `server.key`；建议签发完成后离线冷备份根 CA 私钥。
- 仅向个人手机/iPad 传输公开证书 `ecnu_local_ca.crt`。
- iOS 信任步骤：保存到「文件」→ 点击安装描述文件 → 设置 → 通用 → 关于本机 → 证书信任设置 → 启用完全信任。
- 撤销方法：设置 → 通用 → VPN 与设备管理 → 删除对应描述文件。

### 5.4 配置 `private/monitor_config.json` 与最小权限防火墙
填写 `expected_ssid`、`last_bound_ipv4`、`allow_client_ips`（仅精确客户端 IP），并将 `mode` 设为 `"remote"`、`auth_enabled` / `tls_enabled` 设为 `true`。
在**管理员 PowerShell** 中放行精确单机 IP（禁止关闭防火墙或放行整个网段）：
```powershell
New-NetFirewallRule -DisplayName "ECNU-Charger Personal HTTPS" `
  -Direction Inbound -Action Allow -Protocol TCP `
  -LocalAddress <YOUR_CAMPUS_IPV4> -LocalPort 8765 `
  -RemoteAddress <YOUR_CLIENT_IPV4> `
  -InterfaceAlias "WLAN" -Profile Public `
  -Program "<PATH_TO_PYTHON_EXE>"
```
随后运行 `START_MONITOR.bat` 启动。

## 6. 模式四：校外 aTrust 访问模式
- **工位电脑端**：保持 **aTrust 关闭**（避免注入 200+ 条分流路由绕行校园网），继续运行 `START_MONITOR.bat`。
- **手机端**：在校外 4G/5G/家庭 Wi-Fi 下开启学校官方 aTrust，在防火墙中额外仅放行手机当前获得的单个 aTrust 虚拟 IPv4，然后在 Safari 无痕标签页访问完整 **`https://<WORKSTATION_CAMPUS_IPV4>:8765/dashboard`**。
- 校外 iPad + aTrust 组合当前标注为 `NOT_TESTED`。

## 7. DHCP 地址变化与证书更新
`python tools/monitor_ctl.py status` 会自动检测网卡 IP 漂移。变化后：
1. 更新 `private/monitor_config.json` 的 `last_bound_ipv4`；
2. 重新执行 `python tools\auth_tls_setup.py init-tls --ip <NEW_CAMPUS_IPV4>`；
3. 删除旧规则并按新 IP 添加精确单 IP 防火墙规则；
4. 重启 `START_MONITOR.bat`。
