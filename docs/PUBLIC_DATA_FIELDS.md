# 公开数据字段白名单说明（`public-v1`）

校园共享端接口 `GET /api/public/status` 采用**严格白名单重建 + 出站正则/键名双重扫描**，所有未列出的字段均会被丢弃或直接拦截返回 `500 sanitization_blocked`。

## 1. 端点清单
| 方法 | 路径 | 说明 |
|---|---|---|
| `GET` / `HEAD` | `/`、`/public`、`/student` | 学生端自适应 HTML 页面 |
| `GET` / `HEAD` | `/api/public/status` | 脱敏只读状态 JSON（`public-v1`） |
| `GET` / `HEAD` | `/api/public/health` | 极简健康状态（仅 `status` / `service` / `data_available`） |
| 其它所有路径 | — | `404 Not Found`（含路径遍历/敏感参数时 `400 Bad Request`） |
| 其它所有 HTTP 方法 | — | `405 Method Not Allowed`（`Allow: GET, HEAD`） |

## 2. 允许返回的字段（Allowlist）

### 顶层对象
| 字段 | 类型 | 说明 |
|---|---|---|
| `schema_version` | string | 固定为 `"public-v1"` |
| `is_demo` | boolean | 是否为虚构演示数据 |
| `server_now` | string | 服务端当前 UTC ISO-8601 时间 |
| `latest_captured_at` | string \| null | 所有设备中最近一次实际采集 UTC 时间 |
| `data_age_seconds` | int \| null | 最近采集距今秒数（异常未来时钟返回 `null`） |
| `data_freshness` | enum | `LIVE` / `PARTIAL_STALE` / `STALE` / `NO_DATA` / `ERROR` |
| `stale_ttl_seconds` | int | 过期阈值（默认 `420` 秒） |
| `ui_refresh_seconds` | int | 前端自动拉取间隔（默认 `30` 秒） |
| `collection_interval_seconds` | int | 底层采集间隔（默认 `300` 秒） |
| `socket_direction_rule` | string | `"front_view_right_to_left"` |
| `socket_direction_note` | string | 插口正面方向说明（`10 → 01`） |
| `collector` | object | `{state, label, last_success_at, interval_seconds}`（`state` 仅 `MONITORING`/`STOPPED`/`PAUSED`/`ERROR`/`UNKNOWN`） |
| `summary` | object | `{total_devices, fresh_devices, stale_devices, offline_devices, error_devices, total_sockets, confirmed_free, confirmed_occupied, confirmed_fault, confirmed_unknown, unconfirmed_sockets, devices_with_free}` |
| `zones` | array | 监测区域数组 |
| `disclaimer` | string | 非官方校园便民工具声明 |

### `zones[]` / `groups[]` / `devices[]` / `ports[]`
- **Zone**: `zone_key`（`info_north`/`library_east`/`other`）、`zone_name`、`layout_note`、`total_devices`、`fresh_devices`、`stale_devices`、`counts`、`groups`
- **Group**: `group_key`（不透明序号 `g-01`…）、`group_label`、`left_to_right_confirmed`、`direction_note`、`counts`、`devices`
- **Device**: `device_key`（不透明序号 `d-01`…）、`display_name`、`physical_order_from_left`、`physical_order_from_right`、`socket_direction_rule`、`data_state`（`FRESH`/`STALE`/`OFFLINE`/`FETCH_ERROR`/`LOW_CONFIDENCE`/`NO_DATA`）、`data_state_label`、`is_stale`、`last_captured_at`、`age_seconds`、`counts`、`ports`
- **Port**: `port_no`（`1..10`，数组按 `10 → 01` 排序）、`status`（`FREE`/`OCCUPIED`/`FAULT`/`UNKNOWN`）、`status_label`、`is_stale`

## 3. 过期与异常计数字段约束
当 `device.is_stale == true`（包含超时过期、离线、最新采集失败、低置信度、未来时钟偏移或无记录）时：
- `device.counts.confirmed_free` 强制为 **`0`**；
- `device.counts.unconfirmed_sockets` 等于该设备总插口数；
- 每个插口强制 `status = "UNKNOWN"`、`is_stale = true`；
- `summary.confirmed_free` 仅累加 `is_stale == false` 的新鲜设备。

## 4. 明确禁止返回的字段与内容（Denylist）
出站扫描器会硬拦截以下任意键名或模式：
- 完整设备编码、脱敏设备码、二维码内容、原始注册表（`device_code`, `qr_code*`, `controller_id`, `device_id`, `socket_id`, `identifier_id`, `qr_internal_id`, 以及任意 12–18 位连续数字串）；
- 账号密码、哈希、会话 Cookie/Token、认证配置文件（`password`, `passcode`, `salt_b64`, `hash_b64`, `token`, `cookie`, `sid`, `username`, `auth_config*`）；
- 私钥与 TLS 证书路径（`tls_key`, `ca_key`, `private_key`, `server_key`, `BEGIN ... PRIVATE KEY`）；
- 本地文件路径、数据库名、PID、命令行、IPv4 地址（`db_name`, `db_path`, `project_root`, `file_path`, `pid`, `wlan_ipv4`, `C:\...`, `/Users/...`, 任意 IPv4）；
- 原始 UIA、截图、运行日志、原始报错堆栈（`raw_uia`, `screenshot`, `last_error`, `traceback`, `stack`, `operator_name`, `notes`, `dedup_key`, `snapshot_id`）；
- 私人历史查询接口及任何充电、支付、启停或远程控制字段。
