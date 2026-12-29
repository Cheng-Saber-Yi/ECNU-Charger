-- ECNU-Charger Schema v5 Reference DDL (Additive Non-Destructive Extension over v4)
-- Round 4.4E · Prepared strictly for isolated staging rehearsal (NEVER run directly on prod DB)
--
-- Design goals:
--   1. Preserve ALL legacy PKs/FKs (controller_id='MX-01..05','DJL-01..04') and historical rows
--      in snapshots, port_status_history, charging_sessions, poll_logs, areas, shelters, stations.
--   2. Add canonical Round 4.4D identity (device_id, socket_id, device_name, manufacturer,
--      building, spatial_group_id, intra_group_order, physical_order_from_left/right,
--      physical_direction='front_view_right_to_left') alongside real-time vs historical status separation.
--   3. Support 13 devices (9 麦希充 + 4 电精灵), 130 sockets (10 per device), 2 areas, 5 library groups.
--   4. Hard-block deprecated/superseded QR codes (999900000000001, 999900000000002) via SQLite triggers.
--   5. Preserve legacy confirm_status / mixed_code_warning flags unchanged unless explicitly approved.
--
-- Note: SQLite ALTER TABLE ADD COLUMN statements are executed conditionally & idempotently
-- by migrations/v5/migrate_v5.py inside a single atomic BEGIN IMMEDIATE ... COMMIT transaction.

PRAGMA foreign_keys = ON;

-- ============ New Table 1: spatial_groups (Info North 1 row + Library East 5 groups) ============
CREATE TABLE IF NOT EXISTS spatial_groups (
  group_id                  TEXT PRIMARY KEY,
  area_id                   TEXT NOT NULL REFERENCES areas(area_id),
  group_label               TEXT NOT NULL,
  brand                     TEXT,
  ordered_device_ids_json   TEXT NOT NULL,
  ordered_device_names_json TEXT NOT NULL,
  intra_group_direction     TEXT NOT NULL
                            CHECK (intra_group_direction IN ('front_view_right_to_left','UNSPECIFIED_DO_NOT_INFER')),
  left_to_right_order_json  TEXT,
  right_to_left_order_json  TEXT,
  shelter_id_binding        TEXT NOT NULL DEFAULT 'PENDING_FIELD_CHECK',
  notes                     TEXT
);

-- ============ New Table 2: deprecated_device_codes (Banned Historical / Typo QR Codes) ============
CREATE TABLE IF NOT EXISTS deprecated_device_codes (
  error_code          TEXT PRIMARY KEY,
  device_id           TEXT NOT NULL,
  device_name         TEXT NOT NULL,
  replacement_qr_code TEXT NOT NULL,
  status              TEXT NOT NULL
                      CHECK (status IN ('DEPRECATED_HISTORICAL_ERROR','SUPERSEDED_USER_TYPO')),
  reason              TEXT NOT NULL,
  source              TEXT NOT NULL,
  recorded_at         TEXT NOT NULL
);

-- ============ New Table 3: v5_migration_log (In-DB Audit Trail & Logical Rollback Snapshot) ============
CREATE TABLE IF NOT EXISTS v5_migration_log (
  run_id                      TEXT PRIMARY KEY,
  migration_version           INTEGER NOT NULL,
  applied_at                  TEXT NOT NULL,
  status                      TEXT NOT NULL
                              CHECK (status IN ('APPLIED','ROLLED_BACK','FAILED')),
  source_registry_version     TEXT,
  pre_migration_backup_path   TEXT,
  pre_migration_db_sha256     TEXT,
  pre_migration_snapshot_json TEXT NOT NULL,
  notes                       TEXT
);

-- ============ Additive Columns (applied conditionally by migrate_v5.py) ============
-- stations:
--   building TEXT
--   notes TEXT
-- areas:
--   building TEXT
-- shelters:
--   description TEXT
--   mapping_status TEXT NOT NULL DEFAULT 'LEGACY_UNMAPPED'
-- controllers:
--   device_id TEXT
--   device_name TEXT
--   community TEXT
--   manufacturer TEXT
--   building TEXT
--   platform TEXT
--   legacy_controller_id TEXT
--   qr_internal_id TEXT
--   qr_code_resolution_status TEXT
--   spatial_group_id TEXT
--   intra_group_order INTEGER
--   intra_group_direction TEXT
--   physical_order_from_right INTEGER
--   physical_order_from_left INTEGER
--   physical_direction TEXT
--   runtime_status TEXT NOT NULL DEFAULT 'PENDING_COLLECTION'
--   status_updated_at TEXT
--   status_source TEXT
--   data_confidence TEXT
--   is_stale INTEGER NOT NULL DEFAULT 1
--   is_newly_added_v5 INTEGER NOT NULL DEFAULT 0
--   has_historical_snapshot INTEGER NOT NULL DEFAULT 0
-- ports:
--   socket_id TEXT
--   device_id TEXT
--   physical_direction TEXT
--   physical_order_from_right INTEGER
--   physical_order_from_left INTEGER
--   current_status TEXT NOT NULL DEFAULT 'PENDING_COLLECTION'
--   status_updated_at TEXT
--   status_source TEXT
--   data_confidence TEXT
--   is_stale INTEGER NOT NULL DEFAULT 1
--   is_newly_added_v5 INTEGER NOT NULL DEFAULT 0
-- snapshots:
--   canonical_device_id TEXT
--   is_historical INTEGER NOT NULL DEFAULT 1
--   data_confidence TEXT
--   freshness_status TEXT NOT NULL DEFAULT 'HISTORICAL_STALE'
--   source_updated_at TEXT
-- port_status_history:
--   canonical_device_id TEXT
--   socket_id TEXT
--   is_historical INTEGER NOT NULL DEFAULT 1
-- charging_sessions:
--   canonical_device_id TEXT
--   socket_id TEXT
-- poll_logs:
--   canonical_device_id TEXT

-- ============ Uniqueness & Lookup Indexes ============
CREATE UNIQUE INDEX IF NOT EXISTS idx_controllers_device_id   ON controllers(device_id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_controllers_device_name ON controllers(device_name);
CREATE UNIQUE INDEX IF NOT EXISTS idx_di_device_code          ON device_identifiers(device_code);
CREATE UNIQUE INDEX IF NOT EXISTS idx_ports_socket_id         ON ports(socket_id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_ports_device_port       ON ports(device_id, port_no);
CREATE INDEX        IF NOT EXISTS idx_controllers_group       ON controllers(spatial_group_id, intra_group_order);
CREATE INDEX        IF NOT EXISTS idx_psh_socket_id           ON port_status_history(socket_id);
CREATE INDEX        IF NOT EXISTS idx_snapshots_canonical_dev ON snapshots(canonical_device_id, captured_at);

-- ============ Integrity Triggers ============
CREATE TRIGGER IF NOT EXISTS trg_di_reject_deprecated_insert
BEFORE INSERT ON device_identifiers
WHEN EXISTS (SELECT 1 FROM deprecated_device_codes WHERE error_code = NEW.device_code)
BEGIN
  SELECT RAISE(ABORT, 'REJECTED_DEPRECATED_OR_SUPERSEDED_QR_CODE');
END;

CREATE TRIGGER IF NOT EXISTS trg_di_reject_deprecated_update
BEFORE UPDATE OF device_code ON device_identifiers
WHEN EXISTS (SELECT 1 FROM deprecated_device_codes WHERE error_code = NEW.device_code)
BEGIN
  SELECT RAISE(ABORT, 'REJECTED_DEPRECATED_OR_SUPERSEDED_QR_CODE');
END;

CREATE TRIGGER IF NOT EXISTS trg_ports_validate_direction_insert
BEFORE INSERT ON ports
WHEN NEW.physical_direction IS NOT NULL AND NEW.physical_direction != 'front_view_right_to_left'
BEGIN
  SELECT RAISE(ABORT, 'INVALID_SOCKET_PHYSICAL_DIRECTION');
END;

CREATE TRIGGER IF NOT EXISTS trg_ports_validate_direction_update
BEFORE UPDATE OF physical_direction ON ports
WHEN NEW.physical_direction IS NOT NULL AND NEW.physical_direction != 'front_view_right_to_left'
BEGIN
  SELECT RAISE(ABORT, 'INVALID_SOCKET_PHYSICAL_DIRECTION');
END;

CREATE TRIGGER IF NOT EXISTS trg_ports_no_cross_device_reassign
BEFORE UPDATE OF controller_id, device_id, socket_id ON ports
WHEN (OLD.controller_id != NEW.controller_id)
  OR (OLD.device_id IS NOT NULL AND NEW.device_id IS NOT OLD.device_id)
  OR (OLD.socket_id IS NOT NULL AND NEW.socket_id IS NOT OLD.socket_id)
BEGIN
  SELECT RAISE(ABORT, 'SOCKET_CROSS_DEVICE_REASSIGN_FORBIDDEN');
END;

-- ============ Convenience Views for Round 4.5 Read Paths ============
CREATE VIEW IF NOT EXISTS v_device_identity_v5 AS
SELECT
  c.device_id,
  c.controller_id,
  c.legacy_controller_id,
  c.device_name,
  c.community,
  c.brand,
  c.manufacturer,
  c.model,
  c.port_count,
  di.device_code AS qr_code,
  di.verified AS qr_verified,
  di.mixed_code_warning,
  c.confirm_status,
  c.duplicate_group,
  c.qr_internal_id,
  c.qr_code_resolution_status,
  c.building,
  c.station_id,
  s.name AS station_name,
  c.area_id,
  a.name AS area_name,
  c.spatial_group_id,
  sg.group_label,
  c.intra_group_order,
  c.intra_group_direction,
  c.physical_order_from_left,
  c.physical_order_from_right,
  c.physical_direction,
  c.runtime_status,
  c.status_updated_at,
  c.status_source,
  c.data_confidence,
  c.is_stale,
  c.is_newly_added_v5,
  c.has_historical_snapshot
FROM controllers c
LEFT JOIN device_identifiers di ON di.controller_id = c.controller_id
LEFT JOIN stations s ON s.station_id = c.station_id
LEFT JOIN areas a ON a.area_id = c.area_id
LEFT JOIN spatial_groups sg ON sg.group_id = c.spatial_group_id;

CREATE VIEW IF NOT EXISTS v_socket_identity_v5 AS
SELECT
  p.socket_id,
  p.device_id,
  p.controller_id,
  c.device_name,
  di.device_code AS qr_code,
  p.port_no AS socket_number,
  p.physical_direction,
  p.physical_order_from_right,
  p.physical_order_from_left,
  p.direction_confirmed,
  p.panel_position,
  c.building,
  a.name AS area_name,
  c.area_id,
  c.spatial_group_id,
  c.brand,
  c.model,
  c.manufacturer,
  p.current_status,
  p.status_updated_at,
  p.status_source,
  p.data_confidence,
  p.is_stale,
  p.is_newly_added_v5
FROM ports p
JOIN controllers c ON c.controller_id = p.controller_id
LEFT JOIN device_identifiers di ON di.controller_id = c.controller_id
LEFT JOIN areas a ON a.area_id = c.area_id;
