#!/usr/bin/env python3
"""Disposable synthetic PostgreSQL 17 rehearsal, never connects to production."""
import json
import subprocess
import time
import threading
import math
import os

CONTAINER = "sea-rewrite-fixture"
IMAGE = "postgres:17.11"
def cmd(*args, data=None, timeout=180):
    return subprocess.run(args,input=data,text=True,capture_output=True,check=True,timeout=timeout).stdout.strip()
def sql(statement,timeout=180):
    return cmd("docker","exec","-i",CONTAINER,"psql","-X","-v","ON_ERROR_STOP=1","-qAt","-U","postgres","-d","sea_fixture",data=statement,timeout=timeout)
def report():
    return json.loads(sql("""SELECT json_build_object('rows',(SELECT count(*) FROM historical_snapshots),
    'payload_bytes',(SELECT sum(pg_column_size(payload)) FROM historical_snapshots),
    'large_payloads',(SELECT count(*) FROM historical_snapshots WHERE pg_column_size(payload)>2000),
    'max_payload',(SELECT max(pg_column_size(payload)) FROM historical_snapshots),
    'heap',pg_relation_size(c.oid),'indexes',pg_indexes_size(c.oid),
    'toast_heap',pg_relation_size(c.reltoastrelid),'toast_indexes',pg_indexes_size(c.reltoastrelid),
    'toast_total',pg_total_relation_size(c.reltoastrelid),'total',pg_total_relation_size(c.oid),
    'db',pg_database_size(current_database()),'lsn',pg_current_wal_lsn()::text)
    FROM pg_class c WHERE c.oid='historical_snapshots'::regclass;"""))
def checksum():
    return sql("""SELECT count(*)||':'||sum(hashtextextended(id::text||'|'||collected_at::text||'|'||source||'|'||sport||'|'||event_id||'|'||category||'|'||item_key||'|'||payload::text,0)::numeric) FROM historical_snapshots;""")
def fs():
    # Actual allocated blocks, not just apparent file length. No external mounts.
    raw=cmd("docker","exec",CONTAINER,"sh","-c",
        'd="$PGDATA"; du -sk "$d/base" "$d/pg_wal"; find "$d/base" -type f -path "*/pgsql_tmp/*" -printf "%b\\n" | awk \'{s+=$1} END {print s+0}\'; df -Pk "$d" | tail -1',timeout=15)
    lines=raw.splitlines()
    return dict(base=int(lines[0].split()[0])*1024,wal=int(lines[1].split()[0])*1024,
                temp=int(lines[2])*512,disk_used=int(lines[3].split()[2])*1024)

if __name__=="__main__":
    # Fixed container, no network, host mounts, external credentials or database URLs.
    assert not any(os.environ.get(k) for k in ("DATABASE_URL","SUPABASE_SERVICE_ROLE_KEY","SEA_METRICS_SECRET_KEY","PROPLINE_API_KEY"))
    started=False
    try:
        cmd("docker","run","-d","--name",CONTAINER,"--network","none","--memory","3g",
            "-e","POSTGRES_PASSWORD=fixture_only","-e","POSTGRES_DB=sea_fixture",
            IMAGE,"-c","wal_level=logical","-c","archive_mode=on","-c","archive_command=true",
            "-c","wal_compression=zstd","-c","full_page_writes=on","-c","max_wal_size=1GB",
            "-c","min_wal_size=128MB","-c","maintenance_work_mem=32MB","-c","autovacuum=off",
            "-c","checkpoint_timeout=30min","-c","max_parallel_maintenance_workers=0",
            timeout=90)
        started=True
        for _ in range(40):
            try:
                if sql("SELECT current_database();",timeout=5)=="sea_fixture":break
            except subprocess.SubprocessError:pass
            time.sleep(1)
        else:raise RuntimeError("fixture startup failed")
        settings=json.loads(sql("""SELECT json_object_agg(name,setting||coalesce(' '||unit,'')) FROM pg_settings WHERE name IN ('server_version','block_size','wal_level','archive_mode','wal_compression','full_page_writes','max_wal_size','min_wal_size','maintenance_work_mem','default_toast_compression','temp_file_limit','checkpoint_timeout','max_parallel_maintenance_workers');"""))
        print("SEA_REHEARSAL_SETTINGS",json.dumps(settings,sort_keys=True),flush=True)
        assert settings["server_version"].startswith("17.11")
        # Exact column/index definitions from historical_collector.py, synthetic identifiers only.
        sql("""CREATE TABLE historical_snapshots (
          id BIGSERIAL PRIMARY KEY, collected_at TIMESTAMPTZ NOT NULL,
          source TEXT NOT NULL, sport TEXT NOT NULL, event_id TEXT NOT NULL DEFAULT '',
          category TEXT NOT NULL, item_key TEXT NOT NULL DEFAULT '',
          payload JSONB NOT NULL, UNIQUE(source,sport,event_id,category,item_key,collected_at));
        CREATE INDEX historical_snapshots_lookup ON historical_snapshots(sport,event_id,category,collected_at DESC);""")
        # Interleave retained and discarded synthetic rows to prevent simple tail truncation.
        # Retained distribution: 4,683 small, 25,886 large, one ~80 KiB tail.
        # Pseudorandom MD5 strings keep payloads relatively incompressible.
        sql("""INSERT INTO historical_snapshots(collected_at,source,sport,event_id,category,item_key,payload)
        SELECT '2026-01-01'::timestamptz + g*interval '1 second',
           CASE WHEN g%3=0 THEN 'the-odds-api' ELSE 'espn' END,
           (ARRAY['icehockey_nhl','basketball_nba','baseball_mlb','americanfootball_nfl','americanfootball_ncaaf','basketball_ncaab'])[1+g%6],
           (100000000+g)::text, CASE WHEN g%3=0 THEN 'odds' ELSE 'game' END,
           'synthetic-'||g,
           jsonb_build_object('synthetic',substring((SELECT string_agg(md5(g::text||':'||j),'') FROM generate_series(1,(n+31)/32) j),1,n))
        FROM generate_series(1,61138) g
        CROSS JOIN LATERAL (SELECT CASE WHEN g%2=0 THEN
           CASE WHEN g/2<=4683 THEN 600 WHEN g=61138 THEN 80360 ELSE 10382 END
           ELSE 8800 END AS n) x;""",timeout=240)
        sql("DELETE FROM historical_snapshots WHERE id%2=1;")
        sql("VACUUM (ANALYZE) historical_snapshots; CHECKPOINT;")
        before=report()
        assert before['rows']==30569 and before['large_payloads']==25886
        assert abs(before['payload_bytes']-271876707)/271876707 < .03
        digest=checksum()
        # Checkpoint after checksum and catalog reads. Archive command is an immediate
        # local success stub, NOT a simulation of real Supabase archive throughput.
        sql("CHECKPOINT;")
        time.sleep(1)
        start_lsn=sql("SELECT pg_current_wal_lsn();")
        baseline=fs()
        samples=[baseline]
        errors=[]
        stop=threading.Event()
        def sample():
            while not stop.is_set():
                try:samples.append(fs())
                except Exception as e:errors.append(type(e).__name__);break
                stop.wait(.04)
        th=threading.Thread(target=sample,daemon=True);th.start()
        t=time.monotonic()
        try:
            sql("SET lock_timeout='2s'; SET statement_timeout='120s'; SET temp_file_limit='64MB'; VACUUM (FULL, ANALYZE) historical_snapshots;",timeout=140)
        finally:
            stop.set();th.join(20)
        duration=time.monotonic()-t
        end_lsn=sql("SELECT pg_current_wal_lsn();")
        wal_generated=int(sql(f"SELECT pg_wal_lsn_diff('{end_lsn}','{start_lsn}')::bigint;"))
        samples.append(fs())
        after=report()
        assert digest==checksum() and after['rows']==before['rows'] and after['payload_bytes']==before['payload_bytes']
        assert not errors and len(samples)>=3 and not th.is_alive()
        peak={k:max(x[k] for x in samples) for k in baseline}
        delta={k:max(0,peak[k]-baseline[k]) for k in baseline}
        # Conservative no-recycling screen: charge all generated WAL plus a segment,
        # not merely the sampled physical WAL delta. Add independent rewrite,
        # workspace and reserve planning allowance. No authorization implied.
        capacity=2077073408;occupied=931033088;available80=int(.8*capacity)-occupied
        all_wal=math.ceil(wal_generated/16777216)*16777216+16777216
        screen=max(400000000,math.ceil(after['total']*1.2))+all_wal+64000000+100000000
        result=dict(before=before,after=after,checksum_verified=True,seconds=round(duration,3),
          samples=len(samples),baseline=baseline,peak=peak,peak_additional=delta,
          wal_generated_bytes=wal_generated,no_recycle_wal_allowance_bytes=all_wal,
          production_80pct_allowance_bytes=available80,conservative_screen_bytes=screen,
          screen_pass=screen<=available80,production_maintenance_authorized=False,
          synthetic_only=True,archive_stub=True,temp_file_limit_bytes=64*1024*1024,
          notes="Sampled peaks are lower bounds; container resource and archive behavior differ from managed production.")
        print("SEA_REHEARSAL_RESULT",json.dumps(result,sort_keys=True),flush=True)
    finally:
        if started:subprocess.run(["docker","rm","-f",CONTAINER],capture_output=True,timeout=30)
