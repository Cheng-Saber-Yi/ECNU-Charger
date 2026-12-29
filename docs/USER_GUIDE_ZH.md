# 用户操作手册（独立运行版）

本系统**不依赖 Antigravity 或任何 AI API**。日常运行只需项目根目录下的脚本。

## 1. 四种模式与对应脚本
| 使用场景 | 启动脚本 | 停止方式 | 是否需要 `private/` 配置 |
|---|---|---|---|
| **模拟演示模式**（虚构数据体验） | `START_DEMO.bat` | `Ctrl+C` | 否 |
| **本机真实监测模式**（`127.0.0.1`） | `START_LOCAL_MONITOR.bat` | `STOP_MONITOR.bat` | 否（需本地 `data/registry/` 与 DB） |
| **校园网远程访问模式**（HTTPS+口令） | `START_MONITOR.bat` | `STOP_MONITOR.bat` | 是 |
| **校外 aTrust 访问模式**（电脑关、手机开 aTrust） | `START_MONITOR.bat` | `STOP_MONITOR.bat` | 是 |

查看当前运行状态、心跳、DHCP 漂移及数据库健康：**`STATUS_MONITOR.bat`**。

## 2. 本机真实监测一键操作流程
1. 登录桌面端微信，打开「麦希充」小程序并停留在**首页**（可见“输入编码充电”和“扫码用电”）。
2. 将小程序窗口留在主屏幕**可见、未最小化**，底边位于任务栏上方，尽量不要遮挡。
3. **在你的部署根目录**双击 `START_LOCAL_MONITOR.bat`（不要点进模板/发布子目录）。
   - 启动器会自动清空继承的 `ECNU_*` 环境变量，并依次校验数据库完整性、目录归属、端口冲突与窗口状态；
   - 若窗口最小化或数据库缺失，会立即报错退出且不启动无效采集。
4. 浏览器打开 `http://127.0.0.1:8765/dashboard`，确认顶部状态条显示绿色 **“正常监测中”**。
5. 如需停止，双击 `STOP_MONITOR.bat`（会先等待当前数据库事务提交再关闭服务；若提示 `still_exiting`，等待 10–30 秒再运行一次即可，切勿强杀）。

## 3. 看板顶部状态条含义
HTTP 看板打开成功 **不代表** 采集器正在实时抓取：
- **正常监测中（`MONITORING`）**：采集器存活且心跳新鲜。
- **采集已停止（`STOPPED`）**：采集器未运行，当前展示历史最近快照。
- **采集暂停（`PAUSED`）**：人工或安全暂停。
- **采集异常（`ERROR`）**：心跳超时或出现连续异常，请查看脱敏日志 `data/logs/r47_scheduler.log`。

## 4. 手机 / iPad 远程访问与修改密码
- **Safari 访问提示**：首次请在无痕标签页输入完整 **`https://<CAMPUS_IPV4>:8765/dashboard`**（不要省略 `https://`，避免浏览器补全为 `http://` 触发连接重置）。
- **修改访问口令**：
  ```powershell
  python tools\auth_tls_setup.py change-password
  ```
  按提示在本机交互输入当前口令与两次新口令（≥10 位、不回显）。修改后无需重新生成 TLS 证书、不会影响数据库，所有旧登录会话会在下一次请求时立即失效。

## 5. 日志与自动备份
- `data/logs/r47_scheduler.log`：轮转脱敏运行日志（屏蔽 12–16 位数字设备码）。
- `data/logs/r47_alerts.jsonl`：结构化告警记录（如遇瞬态弹窗或焦点抖动会被门控拒写并记录，下一轮自动恢复）。
- `data/backups/round47_auto_backups/`：第 1 轮起每 12 轮自动执行 WAL-safe SQLite 备份。
