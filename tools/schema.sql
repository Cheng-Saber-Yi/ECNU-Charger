-- ECNU-Charger SQLite Schema (v2)
-- 原则：Controller 为物理设备主键；设备码为平台标识（允许重码）；
--       数据获取状态与业务状态分离；来源隔离（demo/screenshot/manual/realtime）。

PRAGMA foreign_keys = ON;

-- ============ 迁移记录 ============
CREATE TABLE IF NOT EXISTS schema_migrations (
  version    INTEGER PRIMARY KEY,
  applied_at TEXT NOT NULL
);

-- ============ 校区 / 站点 ============
CREATE TABLE IF NOT EXISTS campuses (
  campus_id TEXT PRIMARY KEY,
  name      TEXT NOT NULL UNIQUE
);

CREATE TABLE IF NOT EXISTS stations (
  station_id      TEXT PRIMARY KEY,
  campus_id       TEXT NOT NULL REFERENCES campuses(campus_id),
  name            TEXT NOT NULL,
  location_note   TEXT,
  layout_confirmed INTEGER NOT NULL DEFAULT 0
);

-- ============ 物理主控器（物理设备主键） ============
CREATE TABLE IF NOT EXISTS controllers (
  controller_id  TEXT PRIMARY KEY,
  station_id     TEXT NOT NULL REFERENCES stations(station_id),
  brand          TEXT NOT NULL,
  model          TEXT,
  port_count     INTEGER NOT NULL DEFAULT 10 CHECK (port_count > 0),
  physical_note  TEXT,
  duplicate_group TEXT,                     -- 重码组标记（如 'MX-01'）
  confirm_status TEXT NOT NULL DEFAULT 'unverified'
                 CHECK (confirm_status IN ('confirmed','duplicate_suspect','unverified')),
  created_at     TEXT NOT NULL
);

-- ============ 平台设备标识（非物理主键；重码 = 多行指向同一码） ============
CREATE TABLE IF NOT EXISTS device_identifiers (
  identifier_id      TEXT PRIMARY KEY,
  controller_id      TEXT NOT NULL REFERENCES controllers(controller_id),
  platform           TEXT NOT NULL,
  device_code        TEXT NOT NULL CHECK (length(device_code) >= 8),  -- 字符串，保留前导零
  code_source        TEXT NOT NULL CHECK (code_source IN ('qr_photo','mini_program','operator')),
  verified           INTEGER NOT NULL DEFAULT 0,
  mixed_code_warning INTEGER NOT NULL DEFAULT 0,
  created_at         TEXT NOT NULL,
  UNIQUE (platform, device_code)
);

-- ============ 插座 ============
CREATE TABLE IF NOT EXISTS ports (
  controller_id      TEXT NOT NULL REFERENCES controllers(controller_id),
  port_no            INTEGER NOT NULL CHECK (port_no BETWEEN 1 AND 100),
  panel_position     TEXT,                -- 面板位置描述（上排1-5/下排6-10）
  direction_confirmed INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (controller_id, port_no)
);

-- ============ 状态快照 ============
CREATE TABLE IF NOT EXISTS snapshots (
  snapshot_id     TEXT PRIMARY KEY,
  controller_id   TEXT NOT NULL REFERENCES controllers(controller_id),
  source_type     TEXT NOT NULL
                  CHECK (source_type IN ('demo','screenshot','photo_inferred','manual','realtime','uia')),
  fetch_status    TEXT NOT NULL DEFAULT 'SUCCESS'
                  CHECK (fetch_status IN ('SUCCESS','NETWORK_ERROR','TIMEOUT','AUTH_REQUIRED','RATE_LIMITED','PARSE_ERROR')),
  captured_at     TEXT NOT NULL,           -- 采集时刻（ISO8601）
  imported_at     TEXT NOT NULL,           -- 导入/入库时刻（与采集时刻独立）
  expires_at      TEXT,
  stale           INTEGER NOT NULL DEFAULT 0,
  last_success_at TEXT,                    -- 该设备最后一次成功更新（每台独立）
  device_online   INTEGER,                 -- NULL=未知；0/1=有明确依据
  error           TEXT,
  operator_name   TEXT,
  notes           TEXT,
  dedup_key       TEXT NOT NULL UNIQUE     -- 去重键：controller+captured_at+source+ports哈希
);
CREATE INDEX IF NOT EXISTS idx_snapshots_ctrl_time ON snapshots(controller_id, captured_at);
CREATE INDEX IF NOT EXISTS idx_snapshots_source    ON snapshots(source_type);
CREATE INDEX IF NOT EXISTS idx_snapshots_fetch     ON snapshots(fetch_status);

-- ============ 逐口状态历史 ============
CREATE TABLE IF NOT EXISTS port_status_history (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  snapshot_id   TEXT NOT NULL REFERENCES snapshots(snapshot_id),
  controller_id TEXT NOT NULL,
  port_no       INTEGER NOT NULL,
  status        TEXT NOT NULL
                CHECK (status IN ('FREE','CHARGING','FLOAT','FAULT','OFFLINE','UNKNOWN')),
  UNIQUE (snapshot_id, controller_id, port_no)
);
CREATE INDEX IF NOT EXISTS idx_psh_ctrl_port ON port_status_history(controller_id, port_no);
CREATE INDEX IF NOT EXISTS idx_psh_snapshot  ON port_status_history(snapshot_id);

-- ============ 充电记录（快照差分推导；区间制） ============
CREATE TABLE IF NOT EXISTS charging_sessions (
  session_id         TEXT PRIMARY KEY,
  controller_id      TEXT NOT NULL REFERENCES controllers(controller_id),
  port_no            INTEGER NOT NULL,
  start_interval_start TEXT,               -- 事件发生于 [start, end] 区间内
  start_interval_end   TEXT,
  end_interval_start   TEXT,
  end_interval_end     TEXT,
  start_known        INTEGER NOT NULL DEFAULT 0,  -- 起始区间是否可信（首见充电=0）
  end_known          INTEGER NOT NULL DEFAULT 0,
  end_reason         TEXT,                -- normal / interrupted / still_open / manual_long_gap
  source             TEXT NOT NULL,
  confidence         TEXT NOT NULL DEFAULT 'low' CHECK (confidence IN ('high','medium','low')),
  created_at         TEXT NOT NULL,
  UNIQUE (controller_id, port_no, start_interval_start, start_interval_end)
);
CREATE INDEX IF NOT EXISTS idx_sessions_ctrl_port ON charging_sessions(controller_id, port_no);
CREATE INDEX IF NOT EXISTS idx_sessions_start     ON charging_sessions(start_interval_start);

-- ============ 查询日志（数据获取状态流水） ============
CREATE TABLE IF NOT EXISTS poll_logs (
  poll_id      INTEGER PRIMARY KEY AUTOINCREMENT,
  controller_id TEXT NOT NULL REFERENCES controllers(controller_id),
  requested_at TEXT NOT NULL,
  fetch_status TEXT NOT NULL
               CHECK (fetch_status IN ('SUCCESS','NETWORK_ERROR','TIMEOUT','AUTH_REQUIRED','RATE_LIMITED','PARSE_ERROR')),
  error        TEXT,
  duration_ms  INTEGER,
  snapshot_id  TEXT REFERENCES snapshots(snapshot_id)
);
CREATE INDEX IF NOT EXISTS idx_poll_time ON poll_logs(requested_at);
CREATE INDEX IF NOT EXISTS idx_poll_ctrl ON poll_logs(controller_id, requested_at);
