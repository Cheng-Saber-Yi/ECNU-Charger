# 用户操作手册（独立运行版）

本系统**不依赖 Antigravity 或任何 AI API**，日常使用只需项目根目录下的脚本。

## 1. 脚本一览
| 脚本 | 用途 | 是否需要远程证书/口令 |
|---|---|---|
| `START_DEMO.bat` | 一键初始化虚构演示库并启动本机只读看板 | 否 |
| `START_LOCAL_MONITOR.bat` | 启动本机模式（`127.0.0.1:8765`）+ 5 分钟采集器 | 否 |
| `START_MONITOR.bat` | 启动远程 HTTPS+口令模式看板 + 5 分钟采集器 | 是（`private/`） |
| `STATUS_MONITOR.bat` | 查看服务、采集器心跳、DHCP 漂移、数据库状态 | 否 |
| `STOP_MONITOR.bat` | 优雅停止采集器（等待当前事务提交）及 HTTP 服务 | 否 |

## 2. 看板采集状态说明
HTTP 看板能打开 **不代表** 采集器正在实时抓取数据。页面顶部状态条严格区分：
- **正常监测中（`MONITORING`）**：采集器进程存活且心跳新鲜。
- **采集已停止（`STOPPED`）**：未检测到活跃采集器，当前显示历史最近快照。
- **采集暂停（`PAUSED`）**：处于人工暂停或安全暂停。
- **采集异常（`ERROR`）**：心跳超时或出现连续异常，请查看脱敏日志 `data/logs/r47_scheduler.log`。

## 3. 手机 / iPad 访问小贴士
- 首次在 iOS Safari 访问时，请在无痕标签页明确输入完整 **`https://<CAMPUS_IPV4>:8765/dashboard`**（不要只输 IP，防止 Safari 默认补全为 `http://` 导致连接重置）。
- 仅在受信任的个人设备上安装公开的 `ecnu_local_ca.crt`。

## 4. 独立运行终验清单（关闭第三方 VPN 实测）
若你日常使用第三方代理工具（例如 Clash Verge），在正式认定“完全独立运行”前，请按以下步骤手动实测一次：
1. 确认已退出 Antigravity，关闭第三方 VPN 软件。
2. 确认目标小程序位于主屏幕前台首页且未最小化。
3. 双击 `START_LOCAL_MONITOR.bat`，等待至少 3 轮（约 15 分钟）。
4. 双击 `STATUS_MONITOR.bat` 确认 3 轮采集均完成且无异常；访问 `http://127.0.0.1:8765/dashboard` 确认状态更新正常。
5. 双击 `STOP_MONITOR.bat` 安全停止，确认状态条变为“采集已停止”。
6. 随后按需重新开启你的 VPN 工具。

## 5. 日志与备份管理
- `data/logs/r47_scheduler.log`：自动轮转的脱敏调度日志（自动屏蔽 12–16 位数字设备码）。
- `data/logs/r47_alerts.jsonl`：结构化异常告警日志。
- `data/backups/round47_auto_backups/`：每 12 轮自动执行 WAL-safe SQLite 备份并保留最近备份，不覆盖历史备份。
