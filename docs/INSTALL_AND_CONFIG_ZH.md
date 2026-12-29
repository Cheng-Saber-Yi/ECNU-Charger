# 安装与配置指南

> 本项目为独立开发的只读监测工具，不代表华东师范大学或充电桩厂商官方产品。

## 1. 环境要求
- **演示模式 & 只读看板**：Python 3.11+（Windows / macOS / Linux），`cryptography>=42.0,<47.0`（仅用于可选的本地 TLS 证书生成；基础看板仅依赖 Python 标准库）。
- **实机 UIA 采集模式**：Windows 10/11 + 微信桌面端及目标小程序，保持目标窗口在主屏幕可见且未最小化，电源设置为接通电源时不休眠。

## 2. 安装依赖
```bash
python -m venv .venv
# Windows PowerShell:
.\.venv\Scripts\Activate.ps1
# macOS / Linux:
source .venv/bin/activate

pip install -r requirements.txt
```

## 3. 模拟演示模式（推荐首次运行）
```bash
python tools/init_demo_db.py
```
然后运行 `START_DEMO.bat` 或：
```powershell
$env:ECNU_DB = "$PWD\data\demo_ecnu_charger.db"
python -u tools/server.py
```
如需重建虚构演示库，可附加 `--force`。

## 4. 本地真实部署（可选，全部敏感文件仅存本地并被 `.gitignore` 排除）
1. 在本地私有目录 `data/registry/` 放置你自己的 `device_identity_master.json` 与 `socket_identity_master.json`（参考 `data_demo_template/` 结构）。
2. 初始化配置模板：
   ```bash
   python tools/monitor_ctl.py init-config
   ```
   将生成的 `private/monitor_config.json` 中的 `expected_ssid`、`last_bound_ipv4`、`allow_client_ips` 按实际环境填写。
3. 公开版 `tools/round46_prod_writer.py` 默认 `PRODUCTION_WRITE_ENABLED = False`。仅在你确认 Schema v5 数据库、备份及设备身份清单就绪后，再于本地自行开启。

## 5. 可选：远程 HTTPS + 口令认证配置
### 5.1 生成加盐 `scrypt` 登录凭据
```bash
python tools/auth_tls_setup.py init-auth --username owner
```
口令长度至少 10 位，交互输入不回显，仅保存加盐 `scrypt` 哈希至 `private/auth_config.json`。

### 5.2 生成本地私有根 CA 与服务器证书
```bash
python tools/auth_tls_setup.py init-tls --ip <YOUR_CAMPUS_IPV4>
```
- `private/tls/ecnu_local_ca.key` 与 `server.key`：**严禁分享或提交**；建议签发完叶证书后将根 CA 私钥离线封存。
- 仅向个人手机/iPad 传输公开证书 `ecnu_local_ca.crt`。
- iOS 信任步骤：保存到「文件」→ 点击描述文件 → 设置「已下载描述文件」安装 → 设置 → 通用 → 关于本机 → 证书信任设置 → 开启完全信任。
- 撤销方法：设置 → 通用 → VPN 与设备管理 → 删除对应描述文件。

### 5.3 最小权限 Windows 防火墙（管理员 PowerShell）
严禁关闭防火墙或放行整个网段；仅放行**精确单机 IP**：
```powershell
New-NetFirewallRule -DisplayName "ECNU-Charger Personal HTTPS" `
  -Direction Inbound -Action Allow -Protocol TCP `
  -LocalAddress <YOUR_CAMPUS_IPV4> -LocalPort 8765 `
  -RemoteAddress <YOUR_CLIENT_IPV4> `
  -InterfaceAlias "WLAN" -Profile Public `
  -Program "<PATH_TO_PYTHON_EXE>"
```
使用完毕或不再需要时删除：
```powershell
Remove-NetFirewallRule -DisplayName "ECNU-Charger Personal HTTPS"
```

## 6. DHCP 地址变化与证书续期
`python tools/monitor_ctl.py status` 会检测 `last_bound_ipv4` 与当前网卡 IP 是否漂移。若发生变化：
1. 更新 `private/monitor_config.json` 中的 `last_bound_ipv4`。
2. 重新执行 `python tools/auth_tls_setup.py init-tls --ip <NEW_CAMPUS_IPV4>`。
3. 删除旧防火墙规则并按新 IP 添加精确单 IP 规则。
4. 重启 `START_MONITOR.bat`。
