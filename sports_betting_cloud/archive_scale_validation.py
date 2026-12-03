"""Local PostgreSQL and in-memory Storage integration rehearsal.
No production DSN or storage credentials are accepted or used.
"""
import json
import tempfile
from datetime import datetime,timedelta,timezone
from pathlib import Path
from unittest.mock import patch

from archive_scale import page,run_reviewed_batches,resume_prepared
from archive_locked_preflight import rehearse_and_rollback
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
        for rid in (1,2):
            payload={"date":"2022-01-01T12:00:00Z","status":{"type":{"completed":True}},
                "season":{"type":3},"competitions":[{"competitors":[
                {"homeAway":"home","team":{"id":"1","displayName":"Home"},"score":"10"},
                {"homeAway":"away","team":{"id":"2","displayName":"Away"},"score":"7"}]}]}
            registry.execute("""INSERT INTO public.historical_snapshots VALUES
                (%s,'2022-01-02T00:00:00Z','espn','baseball_mlb',%s,'game','20220101',%s::jsonb)""",
                (rid,str(rid),json.dumps(payload)))
            registry.execute("""INSERT INTO public.canonical_completed_games VALUES
                ('baseball_mlb',%s,'2022-01-01T12:00:00Z','2022-01-02T00:00:00Z',3,'1','2','Home','Away',10,7)""",(str(rid),))
        # Plan exact byte counts for each row individually.
        all_batch=page(source,90)["batches"][0]
        rows=registry.execute("""SELECT id,octet_length(convert_to(row_to_json(h)::text,'UTF8'))+1 AS raw_bytes
             FROM public.historical_snapshots h ORDER BY id""").fetchall()
        assert all_batch["raw_bytes"]==sum(r["raw_bytes"] for r in rows)
        batches=[{"ids":[r["id"]],"raw_bytes":r["raw_bytes"]} for r in rows]
        fake=FakeStorage()
        storage=PrivateStorage("a"*20,"fake-publishable","fake-token",transport=fake)
        with tempfile.TemporaryDirectory() as tmp:
            directory=Path(tmp)
            first=directory/"first"
            first.mkdir()
            result=run_reviewed_batches(source,registry,storage,[batches[0]],90,first,ledger,usage,restore_local)
            assert len(result)==1
            second=directory/"second"
            second.mkdir()
            with patch("archive_scale.finalize",side_effect=RuntimeError("simulated interruption after upload")):
                try:
                    run_reviewed_batches(source,registry,storage,[batches[1]],90,second,ledger,usage,restore_local)
                except RuntimeError as exc:
                    assert str(exc)=="simulated interruption after upload"
                else:
                    raise AssertionError("Interruption not simulated")
            before=sum(method=="POST" for method,_,_ in fake.calls)
            recovered=resume_prepared(source,registry,storage,90,directory/"resumed",ledger,usage,restore_local)
            assert sum(method=="POST" for method,_,_ in fake.calls)==before==4
            assert page(source,90)["rows"]==0
            entries=[{"id":r["row_id"],"sha256":r["row_sha256"]} for r in registry.execute(
                "SELECT row_id,row_sha256 FROM sea_archive_internal.receipt_rows WHERE manifest_sha256=%s",(recovered,)).fetchall()]
            checked=rehearse_and_rollback(source,entries,recovered,90,ledger)
            assert checked["locked_source_matches"] and checked["deleted_rows"]==0
            assert registry.execute("SELECT count(*) AS n FROM public.historical_snapshots").fetchone()["n"]==2
            assert registry.execute("SELECT count(*) AS n FROM sea_archive_internal.batch_journal WHERE state='verified'").fetchone()["n"]==2
            assert registry.execute("SELECT count(*) AS n FROM sea_archive_internal.reservations").fetchone()["n"]==3
    print(json.dumps({"isolated_journal_verified":True,"resume_without_reupload_verified":True,
        "locked_source_rollback_verified":True,"source_deleted_rows":0,
        "production_database_accessed":False,"real_storage_accessed":False}))

if __name__=="__main__":
    main()
