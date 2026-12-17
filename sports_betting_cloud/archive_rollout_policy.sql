-- Scoped rollout only. Non-exposed schema; no direct journal access granted.
-- SECURITY DEFINER is required only to check a private journal without exposing it.
CREATE FUNCTION sea_archive_internal.rollout_object_allowed(object_name text, for_write boolean)
RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ''
AS $$
 SELECT coalesce((SELECT auth.uid()) = '98a5eebe-fcc6-4df2-84ed-368d983c377d'::uuid,false)
 AND EXISTS (
   SELECT 1 FROM sea_archive_internal.batch_journal j
   JOIN sea_archive_internal.reservations r ON r.run_id=j.run_id
   WHERE j.state IN ('prepared','verified')
     AND object_name IN ('v1/'||j.manifest_sha256||'/rows.jsonl.gz',
                         'v1/'||j.manifest_sha256||'/manifest.json')
     AND ((j.approved_ids=ARRAY[1173,1174,1175,1176,1177,1445,1478,1479,1480,1481,1482,1483,1536,1550,1551,1552,1555,1556,1893,2054,2055,2058,2149,2150,2547,4324,4555,4773,4774,4775]::bigint[] AND j.raw_bytes=534897)
       OR (j.approved_ids=ARRAY[1178,1179,1180,1181,1182,1484,1485,1486,1487,1488,1557,1558,1559,1560,1561,2151,2152,2362,2363,2364,2548,2549,2550,2552,2553,4776,4777,4778,4779,4780]::bigint[] AND j.raw_bytes=513129))
     AND r.reserved_egress>=3*j.raw_bytes+500000
     AND r.reserved_storage>=j.raw_bytes+100000
     AND (NOT for_write OR (j.state='prepared'
       AND now() < TIMESTAMPTZ '2026-12-04 07:54:00+00'
       AND r.usage_asof BETWEEN now()-interval '24 hours' AND now()
       AND r.period_end>now()))
 );
$$;
REVOKE ALL ON FUNCTION sea_archive_internal.rollout_object_allowed(text,boolean) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION sea_archive_internal.rollout_object_allowed(text,boolean) TO authenticated;
CREATE POLICY sea_archive_worker_rollout_insert ON storage.objects FOR INSERT TO authenticated
WITH CHECK (bucket_id='sea-history-archive' AND sea_archive_internal.rollout_object_allowed(name,true));
CREATE POLICY sea_archive_worker_rollout_read ON storage.objects FOR SELECT TO authenticated
USING (bucket_id='sea-history-archive' AND sea_archive_internal.rollout_object_allowed(name,false));
