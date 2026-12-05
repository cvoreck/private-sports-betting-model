-- Staged installation only. Do not apply on a live database until approved.
-- This stores metadata, never historical payloads or credentials.
CREATE SCHEMA IF NOT EXISTS sea_archive_internal;
REVOKE ALL ON SCHEMA sea_archive_internal FROM PUBLIC, anon, authenticated;
CREATE TABLE IF NOT EXISTS sea_archive_internal.reservations (
 run_id uuid PRIMARY KEY, created_at timestamptz NOT NULL DEFAULT now(),
 usage_asof timestamptz NOT NULL, period_end timestamptz NOT NULL,
 reserved_egress bigint NOT NULL CHECK (reserved_egress > 0),
 reserved_storage bigint NOT NULL CHECK (reserved_storage > 0),
 CHECK (period_end > usage_asof)
);
CREATE TABLE IF NOT EXISTS sea_archive_internal.receipts (
 manifest_sha256 text PRIMARY KEY CHECK (manifest_sha256 ~ '^[0-9a-f]{64}$'),
 run_id uuid NOT NULL REFERENCES sea_archive_internal.reservations(run_id),
 object_bytes bigint NOT NULL CHECK (object_bytes > 0),
 object_prefix text NOT NULL UNIQUE,
 verified_at timestamptz NOT NULL DEFAULT now(),
 row_count integer NOT NULL CHECK (row_count BETWEEN 1 AND 500),
 restore_verified boolean NOT NULL CHECK (restore_verified),
 source_revalidated boolean NOT NULL CHECK (source_revalidated)
);
CREATE TABLE IF NOT EXISTS sea_archive_internal.receipt_rows (
 row_id bigint PRIMARY KEY,
 manifest_sha256 text NOT NULL REFERENCES sea_archive_internal.receipts(manifest_sha256),
 row_sha256 text NOT NULL CHECK (row_sha256 ~ '^[0-9a-f]{64}$')
);
ALTER TABLE sea_archive_internal.reservations ENABLE ROW LEVEL SECURITY;
ALTER TABLE sea_archive_internal.receipts ENABLE ROW LEVEL SECURITY;
ALTER TABLE sea_archive_internal.receipt_rows ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON ALL TABLES IN SCHEMA sea_archive_internal FROM PUBLIC, anon, authenticated;
-- No mutation/deletion, grants to app roles, or automatic scheduler installation.
