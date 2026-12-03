"""General campaign integration with real local RLS, simulated object data, no remote writes."""
import json
import tempfile
from datetime import datetime,timedelta,timezone
from pathlib import Path
from unittest.mock import patch

from archive_campaign import build_plan,persist_plan,refresh_usage,run_cycle,fingerprint,CAMPAIGN
from archive_locked_preflight import rehearse_and_rollback
from archive_campaign_execute import activate,disable
from archive_private_storage import PrivateStorage
from archive_recovery_pilot import restore_local
from test_archive_private_storage import FakeStorage

def main():
    import psycopg
    from psycopg.rows import dict_row
    opts=dict(host="127.0.0.1",port=55432,dbname="archive_rehearsal",
              user="archive_rehearsal",password="local-pilot-only",connect_timeout=10,row_factory=dict_row)
    root=Path(__file__).parent
    ledger={"forecasts":[{"forecast":{"event_start":"2026-11-14T00:10:00+00:00"}}]}
    now=datetime.now(timezone.utc)
    usage=dict(asof=now,period_end=now+timedelta(days=1),egress_bytes=0,storage_bytes=0)
    with psycopg.connect(**opts,autocommit=True) as registry, psycopg.connect(**opts) as source:
        registry.execute("CREATE ROLE anon NOLOGIN")
        registry.execute("CREATE ROLE authenticated NOLOGIN")
        registry.execute((root/"archive_registry.sql").read_text())
        registry.execute((root/"archive_scale_registry.sql").read_text())
        registry.execute("""CREATE TABLE public.historical_snapshots (
         id bigint PRIMARY KEY,collected_at timestamptz NOT NULL,source text NOT NULL,
         sport text NOT NULL,event_id text NOT NULL,category text NOT NULL,item_key text NOT NULL,payload jsonb NOT NULL);
         CREATE TABLE public.canonical_completed_games (
          sport text,event_id text,played_at timestamptz,source_collected_at timestamptz,
          season_type int,home_team_id text,away_team_id text,home_team text,away_team text,
          home_score int,away_score int,PRIMARY KEY(sport,event_id));""")
        for rid in range(1,22):
            payload={"date":"2022-01-01T12:00:00Z","status":{"type":{"completed":True}},
                "season":{"type":3},"competitions":[{"competitors":[
                {"homeAway":"home","team":{"id":"1","displayName":"Home"},"score":"10"},
                {"homeAway":"away","team":{"id":"2","displayName":"Away"},"score":"7"}]}]}
            registry.execute("""INSERT INTO public.historical_snapshots VALUES
                (%s,'2022-01-02T00:00:00Z','espn','baseball_mlb',%s,'game','20220101',%s::jsonb)""",
                (rid,str(rid),json.dumps(payload)))
            registry.execute("""INSERT INTO public.canonical_completed_games VALUES
                ('baseball_mlb',%s,'2022-01-01T12:00:00Z','2022-01-02T00:00:00Z',3,'1','2','Home','Away',10,7)""",(str(rid),))

        registry.execute("CREATE SCHEMA auth; CREATE SCHEMA storage")
        registry.execute("""CREATE FUNCTION auth.uid() RETURNS uuid LANGUAGE sql STABLE AS $$
          SELECT nullif(current_setting('request.jwt.claim.sub',true),'')::uuid $$;
          CREATE TABLE storage.objects(bucket_id text NOT NULL,name text NOT NULL,PRIMARY KEY(bucket_id,name));
          ALTER TABLE storage.objects ENABLE ROW LEVEL SECURITY;
          GRANT USAGE ON SCHEMA storage TO authenticated,anon;
          GRANT SELECT,INSERT ON storage.objects TO authenticated,anon;""")
        registry.execute((root/"archive_campaign.sql").read_text())
        planned=build_plan(source)
        assert sum(len(b["ids"]) for b in planned)==21
        rows=registry.execute("""SELECT id,octet_length(convert_to(row_to_json(h)::text,'UTF8'))+1 AS raw_bytes
            FROM public.historical_snapshots h ORDER BY id""").fetchall()
        batches=[{"ids":[r["id"]],"raw_bytes":r["raw_bytes"]} for r in rows]
        persist_plan(registry,batches,fingerprint(batches),now+timedelta(days=1))
        refresh_usage(registry,usage)
        fake=FakeStorage()
        storage=PrivateStorage("a"*20,"fake-publishable","fake-token",transport=fake)
        with tempfile.TemporaryDirectory() as tmp, psycopg.connect(**opts,autocommit=True) as auth:
            auth.execute("SET ROLE authenticated")
            auth.execute("SELECT set_config('request.jwt.claim.sub','98a5eebe-fcc6-4df2-84ed-368d983c377d',false)")
            from psycopg.errors import InsufficientPrivilege
            def deny(name):
                try:
                    auth.execute("INSERT INTO storage.objects VALUES ('sea-history-archive',%s)",(name,))
                except InsufficientPrivilege:
                    return
                raise AssertionError("Unexpected policy grant")
            deny("v1/"+"a"*64+"/manifest.json")
            directory=Path(tmp)
            try:
                run_cycle(source,registry,storage,directory,ledger,restore_local)
            except ValueError:
                pass
            else:
                raise AssertionError("Disabled campaign ran")
            activate(registry,fingerprint(batches),usage,now+timedelta(days=1))
            def transport(method,url,headers,body,limit):
                path=url.split("/storage/v1",1)[1]
                if method=="POST":
                    bucket,name=path.removeprefix("/object/").split("/",1)
                    auth.execute("INSERT INTO storage.objects VALUES (%s,%s)",(bucket,name))
                elif path.startswith("/object/authenticated/") and "Authorization" in headers:
                    bucket,name=path.removeprefix("/object/authenticated/").split("/",1)
                    assert auth.execute("SELECT count(*) AS n FROM storage.objects WHERE bucket_id=%s AND name=%s",(bucket,name)).fetchone()["n"]==1
                return fake(method,url,headers,body,limit)
            storage.transport=transport
            first=directory/"first"
            first.mkdir()
            result=run_cycle(source,registry,storage,first,ledger,restore_local)
            assert len(result["verified_receipts"])==20 and result["remaining_batches"]==1
            second=directory/"second"
            second.mkdir()
            with patch("archive_campaign.finalize",side_effect=RuntimeError("simulated interruption")):
                try:
                    run_cycle(source,registry,storage,second,ledger,restore_local)
                except RuntimeError as exc:
                    assert str(exc)=="simulated interruption"
                else:
                    raise AssertionError("Interruption not simulated")
            before=sum(method=="POST" for method,_,_ in fake.calls)
            third=directory/"third"
            third.mkdir()
            result=run_cycle(source,registry,storage,third,ledger,restore_local)
            assert result["resumed"] and before==42
            assert sum(method=="POST" for method,_,_ in fake.calls)==before
            fourth=directory/"fourth"
            fourth.mkdir()
            assert run_cycle(source,registry,storage,fourth,ledger,restore_local)["remaining_batches"]==0
            assert registry.execute("SELECT count(*) AS n FROM public.historical_snapshots").fetchone()["n"]==21
            assert registry.execute("SELECT count(*) AS n FROM sea_archive_internal.batch_journal WHERE state='verified'").fetchone()["n"]==21
            # Verified entries remain readable but cannot authorize new writes.
            digest=result["verified_receipts"][0]
            assert auth.execute("SELECT count(*) AS n FROM storage.objects").fetchone()["n"]==42
            deny("v1/"+digest+"/manifest.json")
            auth.execute("SELECT set_config('request.jwt.claim.sub','00000000-0000-4000-8000-000000000001',false)")
            assert auth.execute("SELECT count(*) AS n FROM storage.objects").fetchone()["n"]==0
            auth.execute("RESET ROLE")
            auth.execute("SET ROLE anon")
            assert auth.execute("SELECT count(*) AS n FROM storage.objects").fetchone()["n"]==0
            registry.execute("UPDATE sea_archive_internal.campaign SET usage_asof=now()-interval '25 hours' WHERE id=%s",(CAMPAIGN,))
            try:
                run_cycle(source,registry,storage,directory,ledger,restore_local)
            except ValueError:
                pass
            else:
                raise AssertionError("Stale usage accepted")
            disable(registry)
            assert registry.execute("SELECT enabled FROM sea_archive_internal.campaign WHERE id=%s",(CAMPAIGN,)).fetchone()["enabled"] is False
    print(json.dumps({"campaign_policy_verified":True,"twenty_batch_cap_verified":True,
         "resume_without_reupload_verified":True,"stale_usage_denied":True,
         "source_deleted_rows":0,"production_accessed":False,"real_storage_accessed":False}))

if __name__=="__main__":
    main()
