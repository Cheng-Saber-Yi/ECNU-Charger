# 管理员部署指南（校园共享版 v1.1.0）

> ⚠️ **合规与安全提示**：校园学生共享服务 **默认关闭（`enabled: false`）**，测试时默认仅监听 **`127.0.0.1:8766`**。未经校园网络管理部门授权确认及管理员审批，请勿将监听地址扩大至校园网接口或修改 Windows 防火墙开放多机访问，也严禁开放公网端口。

## 1. 服务组件与职责隔离
| 文件 | 职责 | 端口/数据 |
|---|---|---|
| `tools/server.py` | 私人管理端（保持 `v1.0.0` 不变） | `8765`，HTTPS + `scrypt` 登录 |
| `tools/public_server.py` | 校园学生共享端（免登录只读） | `8766`，仅 `GET`/`HEAD` |
| `tools/public_status_schema.py` | 严格白名单脱敏与出站泄漏拦截 | 只读 SQLite / 快照 JSON |
| `tools/public_status_exporter.py` | 可选：原子导出脱敏 `public_status.json` | 零敏感字段、供隔离部署 |
| `tools/public_ctl.py` | 共享端独立启停/状态/IP 漂移检查 | 不启动采集器、不改防火墙 |
| `START_PUBLIC_DASHBOARD.bat` | 一键启动共享端（清理 `ECNU_PUBLIC_*`） | 默认拒绝启动（防误开） |
| `STOP_PUBLIC_DASHBOARD.bat` | 仅停止共享端进程 | 不影响 `8765` 与采集器 |
| `STATUS_PUBLIC_DASHBOARD.bat` | 查看共享端状态与 DHCP 漂移 | 只读检查 |

## 2. 本机离线体验与测试（推荐）
```powershell
python tools\init_demo_db.py
START_PUBLIC_DASHBOARD.bat --demo
```
浏览器打开 `http://127.0.0.1:8766/public`。完成后运行 `STOP_PUBLIC_DASHBOARD.bat`。

## 3. 初始化配置（默认关闭）
```powershell
python tools\public_ctl.py init-config
```
生成 `.gitignore` 保护的 `private\public_dashboard_config.json`。默认关键字段：
```json
{
  "enabled": false,
  "host": "127.0.0.1",
  "port": 8766,
  "allow_campus_bind": false,
  "campus_network_approved": false,
  "allow_client_cidrs": [],
  "stale_ttl_seconds": 420,
  "cache_ttl_seconds": 5,
  "ui_refresh_seconds": 30,
  "collection_interval_seconds": 300,
  "rate_limit_requests": 30,
  "rate_limit_window_seconds": 10,
  "max_concurrent_requests": 64
}
```

## 4. 受控校园网共享模式（仅在获得授权后启用）
`public_server.py` 采用 fail-closed 策略：当 `host` 不是 `127.0.0.1` 时，必须**同时**满足以下条件才会启动：
1. `enabled: true`
2. `allow_campus_bind: true`
3. `campus_network_approved: true`
4. `host` 为网卡上精确的校园网 IPv4（拒绝 `0.0.0.0`、`::`、`*`）
5. `port` 不得为 `8765`
6. 如配置了 `last_bound_ipv4`，检测到 DHCP 漂移时拒绝启动并提示人工确认。

同时建议配置 `allow_client_cidrs`（仅允许学校授权的校园网/aTrust 网段，拒绝 `0.0.0.0/0`）。

## 5. 可选：物理隔离快照模式（推荐长期方案）
若希望 Web 服务完全不接触生产数据库文件 `ecnu_charger.db`：
1. 在采集端定时运行（或由调度器触发）导出器：
   ```powershell
   python tools\public_status_exporter.py --db data\ecnu_charger.db --out data\public\public_status.json
   ```
2. 在共享端配置 `"snapshot_path": "data/public/public_status.json"`。
3. 即使导出器停止，`public_server.py` 仍会按 `last_captured_at` 与 `stale_ttl_seconds` 动态重新判定过期，并将过期设备的 `confirmed_free` 归零。

## 6. 长期校内合规部署评估要点（不要求同学装个人 Root CA）
- **不要要求普通同学安装个人私有 Root CA 证书**。
- 面向多人的长期部署应评估：
  1. 学校信息化部门授权的固定内网地址/域名（或学校内网反向代理）与可信证书（校内 PKI / 合法公共 CA 证书 / 学校统一反代终止 TLS）。
  2. 明确学校网络管理对校园网服务器监听及 aTrust 资源发布的授权范围。
  3. 仅在必要最小范围内放行反向代理或授权源地址，绝不关闭 Windows 防火墙，绝不开放公网端口。
  4. 持续保持独立采集机与 Web 展示服务分离、零控制接口、默认定期备份。

## 7. 故障排查与回滚
- **端口冲突**：报错退出码 `14`，不会强杀或覆盖已有进程；请运行 `STATUS_PUBLIC_DASHBOARD.bat` 检查。
- **DHCP IPv4 变化**：`STATUS_PUBLIC_DASHBOARD.bat` 会显式报告 `drifted: true`，不会自动改写防火墙或配置文件。
- **一键回滚至 v1.0.0 行为**：只需运行 `STOP_PUBLIC_DASHBOARD.bat` 并保持 `enabled: false`，私人端 `8765` 与生产数据库完全不受影响。

## 8. 长期校园共享部署关键条件（基于 Round 5.2 实测）
- **动态 IP 问题**：校园网 DHCP 可能变更主机 IPv4（`STATUS_PUBLIC_DASHBOARD.bat` 会自动检测漂移）；长期对外服务须向学校申请固定内网地址/域名或托管在稳定节点。
- **可信 HTTPS**：受控临时试点可仅对公开脱敏只读页测试 HTTP；面向全校长期提供服务时，应通过学校反向代理/PKI 或合法 CA 签发受信任 HTTPS，**禁止要求普通同学安装个人 Root CA**。
- **学校授权与主机续航**：需取得校园网监听及 aTrust 资源授权；建议将采集机（Windows + 微信桌面端，接电不休眠，关闭电脑端 aTrust）与共享 Web 展示端通过 `public_status_exporter.py` 导出的脱敏 `public_status.json` 彻底解耦。
- **部分采集失败联动**：Round 5.2 第 1 轮实测确认：单台设备遇瞬态 UI 错误被门控拒写后，共享端自动切换为 `PARTIAL_STALE`、`collector: ERROR`，严格剔除过期设备不计入 `confirmed_free`，待下一轮采集自动恢复为 `LIVE`。
