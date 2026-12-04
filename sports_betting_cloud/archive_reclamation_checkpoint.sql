-- Read-only pre/post maintenance checkpoint; no maintenance or writes.
-- Run in a quiet window; retained payload hashes are computed server-side.
-- This is not a disk-space measurement or maintenance authorization.
WITH raw AS MATERIALIZED (
    SELECT id, source, category, pg_column_size(payload) AS payload_bytes,
        encode(sha256(convert_to(jsonb_build_array(id,extract(epoch FROM collected_at),
          source,sport,event_id,category,item_key,payload)::text,'UTF8')),'hex') AS row_hash
    FROM public.historical_snapshots
), inventory AS (
    SELECT r.manifest_sha256,r.row_count,r.object_prefix,r.object_bytes,
      count(rr.row_id) AS registered,count(h.id) AS present,l.removed_rows,
      (SELECT count(*) FROM storage.objects o WHERE o.bucket_id='sea-history-archive'
       AND o.name IN(r.object_prefix||'manifest.json',r.object_prefix||'rows.jsonl.gz')) AS files,
      (SELECT coalesce(sum((o.metadata->>'size')::bigint),0) FROM storage.objects o
       WHERE o.bucket_id='sea-history-archive'
       AND o.name IN(r.object_prefix||'manifest.json',r.object_prefix||'rows.jsonl.gz')) AS stored
    FROM sea_archive_internal.receipts r
    JOIN sea_archive_internal.receipt_rows rr USING(manifest_sha256)
    LEFT JOIN public.historical_snapshots h ON h.id=rr.row_id
    LEFT JOIN sea_archive_internal.removal_log l USING(manifest_sha256)
    GROUP BY r.manifest_sha256,r.row_count,r.object_prefix,r.object_bytes,l.removed_rows
), proof AS (
    SELECT count(*) AS receipts,
      count(*) FILTER(WHERE registered=row_count AND files=2 AND stored=object_bytes AND
        ((removed_rows IS NULL AND present=registered) OR
         (removed_rows=registered AND present=0))) AS reconciled,
      count(*) FILTER(WHERE removed_rows IS NOT NULL) AS removed_receipts,
      sum(removed_rows) AS removed_rows,
      count(*) FILTER(WHERE object_prefix='v1/'||manifest_sha256||'/' AND removed_rows IS NULL) AS pending_receipts,
      encode(sha256(convert_to(string_agg(manifest_sha256||':'||row_count::text,chr(10)
       ORDER BY manifest_sha256) FILTER(WHERE object_prefix='v1/'||manifest_sha256||'/'),'UTF8')),'hex') AS scope_digest
    FROM inventory
)
SELECT now() AS measured_at,pg_database_size(current_database()) AS database_bytes,
    pg_total_relation_size('public.historical_snapshots') AS historical_relation_bytes,
    (SELECT count(*) FROM raw) AS retained_rows,
    (SELECT sum(payload_bytes) FROM raw) AS retained_payload_bytes,
    (SELECT encode(sha256(convert_to(coalesce(string_agg(row_hash,'' ORDER BY id),''),'UTF8')),'hex') FROM raw) AS retained_sha256,
    (SELECT jsonb_agg(to_jsonb(x) ORDER BY source,category) FROM
       (SELECT source,category,count(*) AS rows,sum(payload_bytes) AS bytes FROM raw GROUP BY 1,2) x) AS categories,
    (SELECT count(*) FROM public.canonical_completed_games) AS canonical_rows,
    (SELECT count(*) FROM public.picks) AS pick_rows,
    (SELECT count(*) FROM raw WHERE id IN(3749,4795)) AS pilot_rows,
    (SELECT count(*) FROM sea_archive_internal.receipt_rows rr
       JOIN sea_archive_internal.receipts r USING(manifest_sha256)
       JOIN raw h ON h.id=rr.row_id WHERE r.object_prefix LIKE 'bulk-test/v1/%') AS test_rows,
    (SELECT count(*) FROM sea_archive_internal.batch_journal WHERE state<>'verified') AS pending_journals,
    (SELECT enabled FROM sea_archive_internal.campaign) AS campaign_enabled,
    (SELECT public FROM storage.buckets WHERE id='sea-history-archive') AS bucket_public,
    (SELECT count(*) FROM storage.objects WHERE bucket_id='sea-history-archive') AS archive_objects,
    (SELECT coalesce(sum((metadata->>'size')::bigint),0) FROM storage.objects WHERE bucket_id='sea-history-archive') AS archive_bytes,
    proof.*
FROM proof;
