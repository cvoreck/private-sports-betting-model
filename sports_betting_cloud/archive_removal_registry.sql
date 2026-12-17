-- STAGED ONLY: never apply without separate removal approval.
CREATE TABLE sea_archive_internal.removal_log (
 manifest_sha256 text PRIMARY KEY REFERENCES sea_archive_internal.receipts(manifest_sha256),
 removed_rows integer NOT NULL CHECK (removed_rows BETWEEN 1 AND 100),
 approval_ref text NOT NULL CHECK (length(approval_ref) BETWEEN 1 AND 200),
 removed_at timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE sea_archive_internal.removal_log ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON sea_archive_internal.removal_log FROM PUBLIC,anon,authenticated;
