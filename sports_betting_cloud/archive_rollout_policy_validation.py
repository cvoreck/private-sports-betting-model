"""Disposable PostgreSQL policy rehearsal with simulated Auth identity; no remote access."""
import json
from pathlib import Path
from archive_rollout_limits import APPROVED

def main():
    import psycopg
    from psycopg.errors import InsufficientPrivilege
    root=Path(__file__).parent
    with psycopg.connect(host="127.0.0.1",port=55432,dbname="archive_rehearsal",
                         user="archive_rehearsal",password="local-pilot-only",
                         autocommit=True,connect_timeout=10) as c:
        c.execute("CREATE ROLE anon NOLOGIN; CREATE ROLE authenticated NOLOGIN")
        c.execute("CREATE SCHEMA auth; CREATE SCHEMA storage")
        c.execute("""CREATE FUNCTION auth.uid() RETURNS uuid LANGUAGE sql STABLE AS $$
            SELECT nullif(current_setting('request.jwt.claim.sub',true),'')::uuid $$;
            CREATE TABLE storage.objects(bucket_id text NOT NULL,name text NOT NULL,PRIMARY KEY(bucket_id,name));
            ALTER TABLE storage.objects ENABLE ROW LEVEL SECURITY;
            GRANT USAGE ON SCHEMA storage TO authenticated,anon;
            GRANT SELECT,INSERT ON storage.objects TO authenticated,anon;""")
        c.execute((root/"archive_registry.sql").read_text())
        c.execute((root/"archive_scale_registry.sql").read_text())
        c.execute((root/"archive_rollout_policy.sql").read_text())
        ids,size=APPROVED[0]
        run="11111111-1111-4111-8111-111111111111"
        digest="a"*64
        c.execute("""INSERT INTO sea_archive_internal.reservations
          (run_id,usage_asof,period_end,reserved_egress,reserved_storage)
          VALUES (%s,now(),now()+interval '1 day',%s,%s)""",(run,3*size+500000,size+100000))
        c.execute("""INSERT INTO sea_archive_internal.batch_journal
          (run_id,approved_ids,raw_bytes,manifest_sha256,object_bytes,manifest_bytes,gzip_bytes,state)
          VALUES (%s,%s,%s,%s,2000,500,1500,'prepared')""",(run,list(ids),size,digest))
        name="v1/"+digest+"/manifest.json"
        c.execute("SET ROLE authenticated")
        c.execute("SELECT set_config('request.jwt.claim.sub','98a5eebe-fcc6-4df2-84ed-368d983c377d',false)")
        c.execute("INSERT INTO storage.objects VALUES ('sea-history-archive',%s)",(name,))
        assert c.execute("SELECT count(*) FROM storage.objects").fetchone()[0]==1
        try:
            c.execute("INSERT INTO storage.objects VALUES ('sea-history-archive',%s)",("v1/"+"b"*64+"/manifest.json",))
        except InsufficientPrivilege:
            pass
        else:
            raise AssertionError("Arbitrary path allowed")
        c.execute("SELECT set_config('request.jwt.claim.sub','00000000-0000-4000-8000-000000000001',false)")
        assert c.execute("SELECT count(*) FROM storage.objects").fetchone()[0]==0
        c.execute("RESET ROLE")
        c.execute("SET ROLE anon")
        assert c.execute("SELECT count(*) FROM storage.objects").fetchone()[0]==0
        c.execute("RESET ROLE")
        c.execute("UPDATE sea_archive_internal.batch_journal SET state='verified' WHERE run_id=%s",(run,))
        c.execute("SET ROLE authenticated")
        c.execute("SELECT set_config('request.jwt.claim.sub','98a5eebe-fcc6-4df2-84ed-368d983c377d',false)")
        assert c.execute("SELECT count(*) FROM storage.objects").fetchone()[0]==1
        try:
            c.execute("INSERT INTO storage.objects VALUES ('sea-history-archive',%s)",("v1/"+digest+"/rows.jsonl.gz",))
        except InsufficientPrivilege:
            pass
        else:
            raise AssertionError("Verified checkpoint accepted further writes")
    print(json.dumps({"isolated_policy_rehearsal":True,"arbitrary_path_denied":True,
                      "other_identity_denied":True,"anonymous_denied":True,
                      "verified_upload_denied":True,"production_accessed":False}))

if __name__=="__main__":
    main()
