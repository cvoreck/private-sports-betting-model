-- STAGED ONLY. Apply only after review and isolated validation.
-- No historical payloads. No production activation.
CREATE TABLE sea_archive_internal.batch_journal (
 run_id uuid PRIMARY KEY REFERENCES sea_archive_internal.reservations(run_id),
 approved_ids bigint[] NOT NULL CHECK (cardinality(approved_ids) BETWEEN 1 AND 100),
 raw_bytes bigint NOT NULL CHECK (raw_bytes BETWEEN 1 AND 1000000),
 manifest_sha256 text UNIQUE CHECK (manifest_sha256 ~ '^[0-9a-f]{64}$'),
 object_bytes bigint CHECK (object_bytes BETWEEN 1 AND 1200000),
 manifest_bytes bigint CHECK (manifest_bytes BETWEEN 1 AND 200000),
 gzip_bytes bigint CHECK (gzip_bytes BETWEEN 1 AND 1200000),
 state text NOT NULL CHECK (state IN ('reserved','prepared','verified')),
 created_at timestamptz NOT NULL DEFAULT now(),
 CHECK ((state='reserved' AND manifest_sha256 IS NULL AND object_bytes IS NULL AND manifest_bytes IS NULL AND gzip_bytes IS NULL)
     OR (state IN ('prepared','verified') AND manifest_sha256 IS NOT NULL
         AND object_bytes IS NOT NULL AND manifest_bytes IS NOT NULL AND gzip_bytes IS NOT NULL
         AND object_bytes=manifest_bytes+gzip_bytes))
);
ALTER TABLE sea_archive_internal.batch_journal ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON sea_archive_internal.batch_journal FROM PUBLIC, anon, authenticated;
-- No deletion permissions, scheduler, or storage policy changes.
