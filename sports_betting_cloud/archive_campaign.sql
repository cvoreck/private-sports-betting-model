-- Staged generalized campaign authorization. No campaign is enabled by this DDL.
-- Apply only after local policy and execution rehearsal.
CREATE TABLE sea_archive_internal.campaign (
 id text PRIMARY KEY CHECK (id='phase3-history-v1'),
 plan_sha256 text NOT NULL CHECK (plan_sha256 ~ '^[0-9a-f]{64}$'),
 approved_rows integer NOT NULL CHECK (approved_rows BETWEEN 1 AND 40000),
 approved_batches integer NOT NULL CHECK (approved_batches BETWEEN 1 AND 2000),
 approved_raw_bytes bigint NOT NULL CHECK (approved_raw_bytes BETWEEN 1 AND 1000000000),
 enabled boolean NOT NULL DEFAULT false,
 expires_at timestamptz NOT NULL,
 usage_asof timestamptz,
 period_end timestamptz,
 egress_bytes bigint CHECK (egress_bytes>=0 AND egress_bytes<=4000000000),
 storage_bytes bigint CHECK (storage_bytes>=0 AND storage_bytes<=800000000),
 CHECK (NOT enabled OR (usage_asof IS NOT NULL AND period_end IS NOT NULL
   AND egress_bytes IS NOT NULL AND storage_bytes IS NOT NULL AND period_end>usage_asof))
);
CREATE TABLE sea_archive_internal.campaign_plan (
 campaign_id text NOT NULL REFERENCES sea_archive_internal.campaign(id),
 ordinal integer NOT NULL CHECK (ordinal BETWEEN 1 AND 2000),
 approved_ids bigint[] NOT NULL CHECK (cardinality(approved_ids) BETWEEN 1 AND 100),
 raw_bytes bigint NOT NULL CHECK (raw_bytes BETWEEN 1 AND 1000000),
 run_id uuid UNIQUE REFERENCES sea_archive_internal.batch_journal(run_id),
 PRIMARY KEY(campaign_id,ordinal)
);
ALTER TABLE sea_archive_internal.campaign ENABLE ROW LEVEL SECURITY;
ALTER TABLE sea_archive_internal.campaign_plan ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON sea_archive_internal.campaign,sea_archive_internal.campaign_plan FROM PUBLIC,anon,authenticated;

-- No direct journal or campaign access by authenticated users.
CREATE FUNCTION sea_archive_internal.campaign_object_allowed(object_name text, for_write boolean)
RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER SET search_path=''
AS $$
 SELECT coalesce((SELECT auth.uid())='98a5eebe-fcc6-4df2-84ed-368d983c377d'::uuid,false)
 AND EXISTS (
   SELECT 1 FROM sea_archive_internal.campaign_plan p
   JOIN sea_archive_internal.campaign c ON c.id=p.campaign_id
   JOIN sea_archive_internal.batch_journal j ON j.run_id=p.run_id
   JOIN sea_archive_internal.reservations r ON r.run_id=j.run_id
   WHERE j.state IN ('prepared','verified')
   AND j.approved_ids=p.approved_ids AND j.raw_bytes=p.raw_bytes
   AND p.ordinal<=c.approved_batches
   AND object_name IN ('v1/'||j.manifest_sha256||'/rows.jsonl.gz',
                       'v1/'||j.manifest_sha256||'/manifest.json')
   AND r.reserved_egress>=3*j.raw_bytes+500000
   AND r.reserved_storage>=j.raw_bytes+100000
   AND j.object_bytes<=r.reserved_storage
   AND (NOT for_write OR (c.enabled AND j.state='prepared' AND now()<c.expires_at
       AND c.usage_asof BETWEEN now()-interval '24 hours' AND now()
       AND c.period_end>now() AND r.usage_asof=c.usage_asof AND r.period_end=c.period_end
       AND r.usage_asof BETWEEN now()-interval '24 hours' AND now()
       AND c.egress_bytes+(SELECT coalesce(sum(a.reserved_egress),0)
             FROM sea_archive_internal.reservations a WHERE a.period_end>now())<=4000000000
       AND c.storage_bytes+(SELECT coalesce(sum(a.reserved_storage),0)
             FROM sea_archive_internal.reservations a)<=800000000))
 );
$$;
REVOKE ALL ON FUNCTION sea_archive_internal.campaign_object_allowed(text,boolean) FROM PUBLIC,anon,authenticated;
GRANT EXECUTE ON FUNCTION sea_archive_internal.campaign_object_allowed(text,boolean) TO authenticated;
CREATE POLICY sea_archive_worker_campaign_insert ON storage.objects FOR INSERT TO authenticated
WITH CHECK(bucket_id='sea-history-archive' AND sea_archive_internal.campaign_object_allowed(name,true));
CREATE POLICY sea_archive_worker_campaign_read ON storage.objects FOR SELECT TO authenticated
USING(bucket_id='sea-history-archive' AND sea_archive_internal.campaign_object_allowed(name,false));
-- No UPDATE/DELETE storage grants. Disabled campaigns retain readback access.
