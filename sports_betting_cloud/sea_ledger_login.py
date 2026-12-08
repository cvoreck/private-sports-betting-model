"""One-time role activation. No vendor requests or pick access."""
import base64, hashlib, json, os, re, sys
from pathlib import Path
from urllib.request import Request, build_opener, HTTPRedirectHandler
import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict

ROLE='sea_propline_runtime'
PROJECT='gnouhompkhhmyufopoyf'
HOST='aws-1-us-west-2.pooler.supabase.com'
CA=Path('/tmp/sea-propline-ca.crt')
CERT_SHA='700723581420dd1ac98fd7e9ac529f0ef210eadcaf87fc868a3ad7d114c2f3b7'
BEFORE="SELECT 'sea_propline_runtime','sea_propline_runtime',\n      (SELECT NOT rolcanlogin AND rolinherit AND NOT(rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls) AND rolconnlimit=1 FROM pg_roles WHERE rolname='sea_propline_runtime'),\n      (SELECT count(*)=1 AND bool_and(p.rolname='sea_propline_budget_worker') FROM pg_auth_members m JOIN pg_roles p ON p.oid=m.roleid WHERE m.member=(SELECT oid FROM pg_roles WHERE rolname='sea_propline_runtime')),\n      (SELECT NOT(rolcanlogin OR rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls) FROM pg_roles WHERE rolname='sea_propline_budget_worker'),\n      NOT EXISTS (SELECT 1 FROM pg_auth_members m JOIN pg_roles p ON p.oid=m.member WHERE p.rolname='sea_propline_budget_worker'),\n      has_schema_privilege('sea_propline_runtime','sea_propline_internal','USAGE') AND NOT has_schema_privilege('sea_propline_runtime','sea_propline_internal','CREATE'),\n      NOT has_schema_privilege('sea_propline_runtime','public','CREATE'),\n      has_table_privilege('sea_propline_runtime','sea_propline_internal.propline_daily_budget','SELECT') AND has_table_privilege('sea_propline_runtime','sea_propline_internal.propline_daily_budget','INSERT') AND has_table_privilege('sea_propline_runtime','sea_propline_internal.propline_daily_budget','UPDATE') AND NOT has_table_privilege('sea_propline_runtime','sea_propline_internal.propline_daily_budget','DELETE,TRUNCATE,REFERENCES,TRIGGER'),\n      (SELECT relrowsecurity FROM pg_class WHERE oid='sea_propline_internal.propline_daily_budget'::regclass),\n      NOT EXISTS (SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname IN ('public','auth','storage') AND c.relkind IN ('r','p','v','m','f') AND (has_table_privilege('sea_propline_runtime',c.oid,'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER') OR has_any_column_privilege('sea_propline_runtime',c.oid,'SELECT,INSERT,UPDATE,REFERENCES')))"
AFTER="SELECT current_user,session_user,\n      (SELECT rolcanlogin AND rolinherit AND NOT(rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls) AND rolconnlimit=1 FROM pg_roles WHERE rolname=current_user),\n      (SELECT count(*)=1 AND bool_and(p.rolname='sea_propline_budget_worker') FROM pg_auth_members m JOIN pg_roles p ON p.oid=m.roleid WHERE m.member=(SELECT oid FROM pg_roles WHERE rolname=current_user)),\n      (SELECT NOT(rolcanlogin OR rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls) FROM pg_roles WHERE rolname='sea_propline_budget_worker'),\n      NOT EXISTS (SELECT 1 FROM pg_auth_members m JOIN pg_roles p ON p.oid=m.member WHERE p.rolname='sea_propline_budget_worker'),\n      has_schema_privilege(current_user,'sea_propline_internal','USAGE') AND NOT has_schema_privilege(current_user,'sea_propline_internal','CREATE'),\n      NOT has_schema_privilege(current_user,'public','CREATE'),\n      has_table_privilege(current_user,'sea_propline_internal.propline_daily_budget','SELECT') AND has_table_privilege(current_user,'sea_propline_internal.propline_daily_budget','INSERT') AND has_table_privilege(current_user,'sea_propline_internal.propline_daily_budget','UPDATE') AND NOT has_table_privilege(current_user,'sea_propline_internal.propline_daily_budget','DELETE,TRUNCATE,REFERENCES,TRIGGER'),\n      (SELECT relrowsecurity FROM pg_class WHERE oid='sea_propline_internal.propline_daily_budget'::regclass),\n      NOT EXISTS (SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname IN ('public','auth','storage') AND c.relkind IN ('r','p','v','m','f') AND (has_table_privilege(current_user,c.oid,'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER') OR has_any_column_privilege(current_user,c.oid,'SELECT,INSERT,UPDATE,REFERENCES')))"

STAGE='INITIAL'

def stage(name):
    global STAGE
    STAGE=name
    print('SEA_LEDGER_STAGE='+name,flush=True)

def require(ok):
    if not ok: raise RuntimeError('gate refused')

def guards():
    require(os.environ.get('GITHUB_REPOSITORY')=='cvoreck/private-sports-betting-model')
    require(os.environ.get('GITHUB_REF')=='refs/heads/main')
    require(os.environ.get('GITHUB_EVENT_NAME')=='workflow_dispatch')
    require(os.environ.get('GITHUB_RUN_ATTEMPT')=='1')
    require(os.environ.get('GITHUB_ACTOR')=='cvoreck' and os.environ.get('GITHUB_TRIGGERING_ACTOR')=='cvoreck')
    require(os.environ.get('APPROVED_COMMIT')==os.environ.get('GITHUB_SHA'))
    require(os.environ.get('GITHUB_WORKFLOW_SHA')==os.environ.get('GITHUB_SHA'))
    require(os.environ.get('GITHUB_WORKFLOW_REF')=='cvoreck/private-sports-betting-model/.github/workflows/sea-ledger-login.yml@refs/heads/main')
    require(not any(os.environ.get(k) for k in ('PGSERVICE','PGSERVICEFILE','PGOPTIONS','PGHOSTADDR','PGSSLCERT','PGSSLKEY','PGPASSFILE')))

class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs): raise RuntimeError('redirect refused')

def certificate():
    stage('CERTIFICATE_GUARDS')
    guards()
    stage('CERTIFICATE_FETCH')
    token=os.environ['SEA_PRIVATE_SOURCE_TOKEN']
    url='https://api.github.com/repos/cvoreck/sea-pg17-fixture-validation/contents/review/propline-runtime/prod-ca-2021.crt?ref=8bb85ac112be30bd2751b3f559888f124933b925'
    with build_opener(NoRedirect()).open(Request(url,headers={'Authorization':'Bearer '+token,'Accept':'application/vnd.github+json','User-Agent':'sea-ledger-setup'}),timeout=5) as response:
        raw=response.read(16385)
    require(len(raw)<=16384)
    obj=json.loads(raw)
    require(obj['sha']=='3d693669b23c340c57a3457bdc8b6fefe1806cc5' and obj['encoding']=='base64')
    data=base64.b64decode(''.join(obj['content'].split()),validate=True)
    require(hashlib.sha256(data).hexdigest()==CERT_SHA)
    fd=os.open(CA,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
    with os.fdopen(fd,'wb') as f: f.write(data)

def connect(user,password):
    return psycopg.connect(host=HOST,port=5432,dbname='postgres',user=user+'.'+PROJECT,password=password,sslmode='verify-full',sslrootcert=str(CA),connect_timeout=5)

def check(c,q):
    row=c.execute(q).fetchone()
    require(row and tuple(row[:2])==(ROLE,ROLE) and all(v is True for v in row[2:]))

def bounded(c):
    c.execute("SET LOCAL statement_timeout='5s'")
    c.execute("SET LOCAL lock_timeout='500ms'")
    c.execute("SET LOCAL idle_in_transaction_session_timeout='10s'")

def setup():
    stage('ACTIVATION_GUARDS')
    guards()
    stage('DSN_VALIDATION')
    require(hashlib.sha256(CA.read_bytes()).hexdigest()==CERT_SHA)
    cfg=conninfo_to_dict(os.environ['SEA_PROPLINE_LEDGER_DSN'])
    require(set(cfg)=={'host','port','dbname','user','password','sslmode','sslrootcert'})
    require(all(cfg[k]==v for k,v in dict(host=HOST,port='5432',dbname='postgres',user=ROLE+'.'+PROJECT,sslmode='verify-full',sslrootcert=str(CA)).items()))
    password=cfg['password']
    require(re.fullmatch(r'[A-Za-z0-9]{32,128}',password))
    admin=conninfo_to_dict(os.environ['DATABASE_URL'])
    require(admin.get('dbname')=='postgres' and admin.get('password') and ((admin.get('host')==HOST and admin.get('user')=='postgres.'+PROJECT) or (admin.get('host')=='db.'+PROJECT+'.supabase.co' and admin.get('user')=='postgres')))
    require(password!=admin['password'])
    stage('ADMIN_TLS_CONNECT')
    with connect('postgres',admin['password']) as c:
        stage('ROLE_PREFLIGHT')
        bounded(c)
        require(c.execute('SELECT current_user,session_user').fetchone()==('postgres','postgres'))
        check(c,BEFORE)
        # Transaction-local settings only; refuse before issuing password DDL if unavailable.
        stage('TRANSACTION_LOGGING_GUARDS')
        # Supabase supautils permits direct SET LOCAL utility commands, not
        # necessarily set_config(). These exact statements were verified in a
        # read-only transaction against this project, without any credential.
        for k,v,statement in (
            ('log_statement','none',"SET LOCAL log_statement='none'"),
            ('log_min_error_statement','panic',"SET LOCAL log_min_error_statement='panic'"),
            ('log_min_messages','fatal',"SET LOCAL log_min_messages='fatal'"),
            ('pg_stat_statements.track','none',"SET LOCAL pg_stat_statements.track='none'"),
            ('pgaudit.log','none',"SET LOCAL pgaudit.log='none'")):
            present=c.execute('SELECT current_setting(%s,true)',(k,)).fetchone()[0]
            if present is None and k in ('pg_stat_statements.track','pgaudit.log'): continue
            c.execute(statement)
            require(c.execute('SELECT current_setting(%s)',(k,)).fetchone()[0].lower()==v)
        stage('SCRAM_VERIFIER')
        verifier=c.pgconn.encrypt_password(password.encode(),ROLE.encode(),b'scram-sha-256').decode()
        require(verifier.startswith('SCRAM-SHA-256$'))
        stage('RESTRICTED_ROLE_ACTIVATION')
        c.execute(sql.SQL('ALTER ROLE {} LOGIN PASSWORD {}').format(sql.Identifier(ROLE),sql.Literal(verifier)))
        stage('ROLE_COMMIT')
    print('SEA_LEDGER_LOGIN_ENABLED',flush=True)
    # New independent session, not SET ROLE. Read-only verification, no ledger writes.
    stage('RESTRICTED_TLS_CONNECT')
    with connect(ROLE,password) as c:
        stage('RESTRICTED_PRIVILEGE_VERIFICATION')
        c.execute('SET TRANSACTION READ ONLY')
        bounded(c)
        check(c,AFTER)
    print('SEA_RESTRICTED_TLS_LOGIN_VERIFIED',flush=True)

if __name__=='__main__':
    try:
        if sys.argv[1:]==['certificate']: certificate()
        elif sys.argv[1:]==['activate']: setup()
        else: raise RuntimeError('mode refused')
    except Exception:
        # Never print exception messages, SQL, DSN values or credential material.
        raise SystemExit('SEA_LEDGER_SETUP_REFUSED_OR_UNVERIFIED; stage='+STAGE+'; no automatic retry')
