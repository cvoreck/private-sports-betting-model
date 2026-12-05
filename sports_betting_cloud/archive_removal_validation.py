"""Disposable PostgreSQL rehearsal of actual removal transaction; no production credentials."""
import json
from pathlib import Path
from datetime import datetime,timezone,timedelta
from archive_removal import _remove_verified
from archive_dependency_guard import refuse_if_archived_sources_removed

def main():
    import psycopg
    from psycopg.rows import dict_row
    from psycopg.errors import CheckViolation
    root=Path(__file__).parent
    opts=dict(host="127.0.0.1",port=55432,dbname="archive_rehearsal",user="archive_rehearsal",
              password="local-pilot-only",connect_timeout=10,row_factory=dict_row,autocommit=True)
    ledger={"forecasts":[{"forecast":{"event_start":"2026-11-14T00:10:00+00:00"}}]}
    with psycopg.connect(**opts) as c:
        c.execute("CREATE ROLE anon NOLOGIN; CREATE ROLE authenticated NOLOGIN")
        for name in ("archive_registry.sql","archive_scale_registry.sql","archive_removal_registry.sql"):
            c.execute((root/name).read_text())
        c.execute("""CREATE TABLE sea_archive_internal.campaign(enabled boolean NOT NULL);
            INSERT INTO sea_archive_internal.campaign VALUES(false);
            CREATE TABLE public.historical_snapshots(
              id bigint PRIMARY KEY,collected_at timestamptz NOT NULL,source text NOT NULL,
              sport text NOT NULL,event_id text NOT NULL,category text NOT NULL,item_key text NOT NULL,payload jsonb NOT NULL);
            CREATE TABLE public.canonical_completed_games(
              sport text,event_id text,played_at timestamptz,source_collected_at timestamptz,
              season_type int,home_team_id text,away_team_id text,home_team text,away_team text,
              home_score int,away_score int,PRIMARY KEY(sport,event_id));""")
        for rid in (1,2,3,4):
            payload={"date":"2022-01-01T12:00:00Z","status":{"type":{"completed":True}},
                "season":{"type":3},"competitions":[{"competitors":[
                {"homeAway":"home","team":{"id":"1","displayName":"Home"},"score":"10"},
                {"homeAway":"away","team":{"id":"2","displayName":"Away"},"score":"7"}]}]}
            c.execute("""INSERT INTO public.historical_snapshots VALUES
                (%s,'2022-01-02T00:00:00Z','espn','baseball_mlb',%s,'game','20220101',%s::jsonb)""",
                (rid,str(rid),json.dumps(payload)))
            c.execute("""INSERT INTO public.canonical_completed_games VALUES
                ('baseball_mlb',%s,'2022-01-01T12:00:00Z','2022-01-02T00:00:00Z',3,'1','2','Home','Away',10,7)""",(str(rid),))
        c.execute("SET TIME ZONE 'UTC'")
        entries=c.execute("""SELECT id,encode(sha256(convert_to(row_to_json(h)::text||chr(10),'UTF8')),'hex') AS sha256
             FROM public.historical_snapshots h WHERE id IN (1,2) ORDER BY id""").fetchall()
        digest="a"*64
        run="11111111-1111-4111-8111-111111111111"
        c.execute("""INSERT INTO sea_archive_internal.reservations
            (run_id,usage_asof,period_end,reserved_egress,reserved_storage)
            VALUES(%s,now(),now()+interval '1 day',1000000,1000000)""",(run,))
        c.execute("""INSERT INTO sea_archive_internal.receipts
          (manifest_sha256,run_id,object_bytes,object_prefix,row_count,restore_verified,source_revalidated)
          VALUES(%s,%s,1000,%s,2,true,true)""",(digest,run,"v1/"+digest+"/"))
        for entry in entries:
            c.execute("INSERT INTO sea_archive_internal.receipt_rows VALUES(%s,%s,%s)",(entry["id"],digest,entry["sha256"]))
        refuse_if_archived_sources_removed(c)
        # A failed ledger insert happens AFTER DELETE, proving atomic rollback.
        try:
            _remove_verified(c,entries,ledger,"",digest,[1,2])
        except CheckViolation:
            pass
        else:
            raise AssertionError("Expected ledger check failure")
        assert c.execute("SELECT count(*) AS n FROM public.historical_snapshots").fetchone()["n"]==4
        assert c.execute("SELECT count(*) AS n FROM sea_archive_internal.removal_log").fetchone()["n"]==0
        # A changed source or active campaign must fail before removal.
        c.execute("UPDATE sea_archive_internal.campaign SET enabled=true")
        try:
            _remove_verified(c,entries,ledger,"local-rehearsal",digest,[1,2])
        except ValueError:
            pass
        else:
            raise AssertionError("Active campaign allowed")
        c.execute("UPDATE sea_archive_internal.campaign SET enabled=false")
        bad=[dict(entries[0],sha256="b"*64),entries[1]]
        try:
            _remove_verified(c,bad,ledger,"local-rehearsal",digest,[1,2])
        except ValueError:
            pass
        else:
            raise AssertionError("Incorrect source hash allowed")
        assert c.execute("SELECT count(*) AS n FROM public.historical_snapshots").fetchone()["n"]==4
        result=_remove_verified(c,entries,ledger,"local-rehearsal",digest,[1,2])
        assert result["removed_rows"]==2
        assert c.execute("SELECT id FROM public.historical_snapshots ORDER BY id").fetchall()==[{"id":3},{"id":4}]
        assert c.execute("SELECT count(*) AS n FROM public.canonical_completed_games").fetchone()["n"]==4
        assert c.execute("SELECT removed_rows FROM sea_archive_internal.removal_log").fetchone()["removed_rows"]==2
        try:
            refuse_if_archived_sources_removed(c)
        except RuntimeError:
            pass
        else:
            raise AssertionError("Incomplete replay allowed")
        try:
            _remove_verified(c,entries,ledger,"local-rehearsal",digest,[1,2])
        except ValueError:
            pass
        else:
            raise AssertionError("Duplicate removal allowed")
        # Another receipt fails after the first committed receipt, then resumes.
        # The already committed receipt and protected unregistered row must survive.
        second="b"*64
        second_run="22222222-2222-4222-8222-222222222222"
        c.execute("""INSERT INTO sea_archive_internal.reservations
            (run_id,usage_asof,period_end,reserved_egress,reserved_storage)
            VALUES(%s,now(),now()+interval '1 day',1000000,1000000)""",(second_run,))
        c.execute("""INSERT INTO sea_archive_internal.receipts
          (manifest_sha256,run_id,object_bytes,object_prefix,row_count,restore_verified,source_revalidated)
          VALUES(%s,%s,1000,%s,1,true,true)""",(second,second_run,"v1/"+second+"/"))
        second_entries=c.execute("""SELECT id,encode(sha256(convert_to(row_to_json(h)::text||chr(10),'UTF8')),'hex') AS sha256
             FROM public.historical_snapshots h WHERE id=4""").fetchall()
        c.execute("INSERT INTO sea_archive_internal.receipt_rows VALUES(%s,%s,%s)",(4,second,second_entries[0]["sha256"]))
        try:
            _remove_verified(c,second_entries,ledger,"",second,[4])
        except CheckViolation:
            pass
        else:
            raise AssertionError("Expected second receipt rollback")
        assert c.execute("SELECT id FROM public.historical_snapshots ORDER BY id").fetchall()==[{"id":3},{"id":4}]
        assert c.execute("SELECT count(*) AS n FROM sea_archive_internal.removal_log").fetchone()["n"]==1
        result=_remove_verified(c,second_entries,ledger,"local-resume",second,[4])
        assert result["removed_rows"]==1
        assert c.execute("SELECT id FROM public.historical_snapshots").fetchall()==[{"id":3}]
        assert c.execute("SELECT count(*) AS n FROM sea_archive_internal.removal_log").fetchone()["n"]==2
        assert c.execute("SELECT count(*) AS n FROM public.canonical_completed_games").fetchone()["n"]==4
    print(json.dumps(dict(multi_receipt_resume_verified=True,atomic_rollback_verified=True,exact_local_removal_verified=True,
        active_campaign_denied=True,hash_mismatch_denied=True,replay_denied=True,
        protected_rows_preserved=True,local_deleted_rows=3,production_deleted_rows=0,
        production_accessed=False),sort_keys=True))
if __name__=="__main__":
    main()
