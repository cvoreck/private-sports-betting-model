"""Read-only six-sport moneyline research. No database, API, publisher or promotion.

Existing spread/total ledger supplies final scores only; do not interpret its
conditional cover probabilities as moneyline probabilities. Paired moneyline
research accepts only separately authorized frozen pregame ML records.
"""
import argparse
import collections
import copy
import datetime as dt
import hashlib
import hmac
import sqlite3
import json
import math
from pathlib import Path
import phase6c_readonly_audit as audit

SPORTS=('americanfootball_nfl','americanfootball_ncaaf','basketball_nba',
        'basketball_ncaab','baseball_mlb','icehockey_nhl')
SOURCE_COMMIT='2d0db0db2e1e12c87cdf4dfc469b8069b050001a'
SOURCE_BLOB='b8ce501ad1a840b097c10cdf183e7b85b060376e'
MIN_DESCRIPTIVE_TRAIN=30
MIN_DESCRIPTIVE_TEST=20
MIN_ML_TRAIN=80
MIN_ML_TEST=25
WEIGHTS=(0.,.25,.5,.75,1.)
OFFSETS=(-.2,-.1,0.,.1,.2)

def loss(p,y):
    return -math.log(p if y else 1-p)
def logit(p):
    return math.log(p/(1-p))
def probability(p):
    return audit.finite(p) and 0<p<1
def adjust(m,r,w,b):
    z=logit(m)+w*(logit(r)-logit(m))+b
    return 1/(1+math.exp(-z))
def metrics(rows, predict):
    ps=[(predict(x),x['y']) for x in rows]
    return {'logloss':sum(loss(p,y) for p,y in ps)/len(ps),
            'brier':sum((p-y)**2 for p,y in ps)/len(ps)}
def split(rows, *, time_key):
    days=sorted({r[time_key].date() for r in rows})
    if len(days)<2:
        return None,[],[],0
    cut=dt.datetime.combine(days[int(len(days)*.6)],dt.time(),tzinfo=dt.timezone.utc)
    train=[r for r in rows if r[time_key]<cut and r['known']<cut]
    test=[r for r in rows if r[time_key]>=cut]
    return cut,train,test,len(rows)-len(train)-len(test)

def final_score_rows(ledger):
    grouped={}; ties=set()
    updated=audit.timestamp(ledger['updated_at'])
    for item in audit.validate_ledger(ledger):
        if not item['graded']:continue
        rec=item['record']; f=rec['forecast']; g=rec['grade']; sport=f['sport']
        if sport not in SPORTS:raise ValueError('unsupported sport')
        identity=(sport,str(g['final_event_id']))
        start=audit.timestamp(g['canonical_played_at'])
        known=audit.timestamp(g['graded_at'])
        if not identity[1] or not start<known<=updated:raise ValueError('invalid final chronology')
        signature=(start,f['home_team'],f['away_team'],g['home_score'],g['away_score'])
        if identity in grouped:
            if grouped[identity]['signature']!=signature:raise ValueError('conflicting final identity')
            grouped[identity]['known']=min(known,grouped[identity]['known'])
            continue
        if g['home_score']==g['away_score']:ties.add(identity)
        grouped[identity]=dict(sport=sport,start=start,known=known,signature=signature,
              y=int(g['home_score']>g['away_score']))
    return [v for k,v in grouped.items() if k not in ties],ties

def descriptive(ledger):
    rows,ties=final_score_rows(ledger)
    out=[]
    for sport in SPORTS:
        group=[r for r in rows if r['sport']==sport]
        cut,train,test,embargo=split(group,time_key='start')
        result=dict(sport=sport,unique_nontie_games=len(group),ties_excluded=sum(k[0]==sport for k in ties),
             home_wins=sum(r['y'] for r in group),train=len(train),holdout=len(test),embargoed=embargo,
             cutoff_utc=cut.isoformat() if cut else None,status='insufficient_score_sample',
             paired_moneyline_records=0)
        if len(train)>=MIN_DESCRIPTIVE_TRAIN and len(test)>=MIN_DESCRIPTIVE_TEST:
            # Fixed Beta(10,10) home-rate shrinkage, no quote or team model.
            p=(10+sum(r['y'] for r in train))/(20+len(train))
            result.update(status='selected_score_sample_descriptive_only',
                          fitted_home_rate=p,neutral=metrics(test,lambda _: .5),
                          home_rate=metrics(test,lambda _:p))
        out.append(result)
    return out

def implied(price):
    if type(price) is not int or not 100<=abs(price)<=1000:raise ValueError('invalid price')
    return 100/(price+100) if price>0 else -price/(100-price)

def paired_moneyline(rows):
    """Pure future evaluation seam. Inputs must be trusted, complete pregame
    snapshots with immutable provenance. A hash alone is not source authentication.
    No input acquisition/export is performed here. Never use selected published bets.
    """
    groups=collections.defaultdict(list);seen=set()
    for record in rows:
        f=record['forecast'];g=record['grade']
        if audit.sha256_json(f)!=record['forecast_sha256'] or audit.sha256_json(g)!=record['grade_sha256']:
            raise ValueError('immutable hash mismatch')
        sport=f['sport'];version=f['model_version'];eid=f['event_id']
        if sport not in SPORTS or f['market']!='h2h' or f['scope']!='all_eligible_shadow' or not version or not eid:
            raise ValueError('invalid scope')
        if f['home_team']==f['away_team'] or not f['home_team'] or not f['away_team'] or not f['bookmaker']:
            raise ValueError('invalid identity')
        ident=(sport,eid,version)
        if ident in seen:raise ValueError('duplicate event/model')
        seen.add(ident)
        start=audit.timestamp(f['event_start']); quote=audit.timestamp(f['quote_at'])
        freeze=audit.timestamp(f['frozen_at']); pred=audit.timestamp(f['prediction_at'])
        trained=audit.timestamp(f['training_cutoff']);known=audit.timestamp(g['known_at'])
        if not (trained<=pred<=freeze and quote<=freeze<start and
                start-freeze>=dt.timedelta(minutes=30) and
                freeze-quote<=dt.timedelta(hours=24) and
                known>=start+dt.timedelta(hours=24)):
            raise ValueError('unsafe chronology')
        if (g['sport'],g['event_id'])!=(sport,eid):raise ValueError('final mismatch')
        h,a=g['home_score'],g['away_score']
        if any(type(x) is not int or x<0 for x in (h,a)):raise ValueError('invalid score')
        raw=f['raw_home_probability']
        if not probability(raw):raise ValueError('invalid model probability')
        x,z=implied(f['home_odds']),implied(f['away_odds'])
        if not 1<=x+z<=1.25:raise ValueError('invalid two-sided market')
        if h==a:continue
        groups[(sport,version)].append(dict(freeze=freeze,known=known,y=int(h>a),raw=raw,market=x/(x+z)))
    out=[]
    for (sport,version),group in sorted(groups.items()):
        cut,train,test,embargo=split(group,time_key='freeze')
        r=dict(sport=sport,version=version,train=len(train),holdout=len(test),embargoed=embargo,
               status='insufficient_paired_sample')
        if len(train)>=MIN_ML_TRAIN and len(test)>=MIN_ML_TEST:
            def objective(pair):
                w,b=pair
                return sum(loss(adjust(x['market'],x['raw'],w,b),x['y']) for x in train)/len(train)+.002*w*w+.01*b*b
            w,b=min(((w,b) for w in WEIGHTS for b in OFFSETS),key=lambda p:(objective(p),p[0],abs(p[1]),p[1]))
            r.update(status='historical_holdout_only',cutoff_utc=cut.isoformat(),weight=w,offset=b,
                market=metrics(test,lambda x:x['market']),raw=metrics(test,lambda x:x['raw']),
                adjusted=metrics(test,lambda x:adjust(x['market'],x['raw'],w,b)))
        out.append(r)
    return out


# Offline interface: caller must authenticate the exact source cache, model and
# final receipts independently. These local hashes cannot authenticate sources.
def receipt_digest(value):
    return isinstance(value,str) and len(value)==64 and all(c in '0123456789abcdef' for c in value)

def compact_capture(forecast, cache, *, captured_at):
    """Pure fixture seam; cache is an independently authenticated source input."""
    f=dict(forecast)
    if set(f)!={'sport','event_id','espn_event_id','market','scope','model_version',
                'home_team','away_team','bookmaker','event_start','prediction_at',
                'training_cutoff','raw_home_probability','home_odds','away_odds',
                'training_receipt_sha256','eligibility_receipt_sha256'}:
        raise ValueError('unexpected capture fields')
    if f['sport'] not in SPORTS or f['market']!='h2h' or f['scope']!='all_eligible_shadow':
        raise ValueError('invalid scope')
    for field in ('event_id','espn_event_id','model_version','home_team','away_team','bookmaker'):
        if not isinstance(f[field],str) or not f[field].strip() or len(f[field])>160:
            raise ValueError('invalid identity')
    if f['home_team']==f['away_team'] or not probability(f['raw_home_probability']):
        raise ValueError('invalid identity or probability')
    if not all(receipt_digest(f[k]) for k in ('training_receipt_sha256','eligibility_receipt_sha256')):
        raise ValueError('missing training or eligibility receipt')
    if cache['sport']!=f['sport'] or not receipt_digest(cache['source_receipt_sha256']):
        raise ValueError('cache source mismatch')
    if audit.sha256_json(cache['events'])!=cache['events_sha256']:
        raise ValueError('cache hash mismatch')
    start=audit.timestamp(f['event_start'])
    freeze=audit.timestamp(captured_at)
    pred=audit.timestamp(f['prediction_at'])
    trained=audit.timestamp(f['training_cutoff'])
    cached=audit.timestamp(cache['collected_at'])
    if not (trained<=pred<=freeze and cached<=pred and start-freeze>=dt.timedelta(minutes=30)):
        raise ValueError('invalid capture chronology')
    events=[e for e in cache['events'] if e.get('id')==f['event_id']]
    if len(events)!=1:
        raise ValueError('missing or ambiguous event')
    e=events[0]
    if (e['home_team'],e['away_team'],audit.timestamp(e['commence_time']))!=(f['home_team'],f['away_team'],start):
        raise ValueError('event identity mismatch')
    books=[b for b in e['bookmakers'] if b.get('key')==f['bookmaker']]
    if len(books)!=1:
        raise ValueError('missing or ambiguous bookmaker')
    b=books[0]
    markets=[m for m in b['markets'] if m.get('key')=='h2h']
    if len(markets)!=1:
        raise ValueError('missing or ambiguous moneyline market')
    market=markets[0]
    outcomes=market['outcomes']
    if len(outcomes)!=2 or {o['name'] for o in outcomes}!={f['home_team'],f['away_team']}:
        raise ValueError('moneyline sides mismatch')
    prices={o['name']:o['price'] for o in outcomes}
    if any(type(v) is not int for v in prices.values()) or prices!={f['home_team']:f['home_odds'],f['away_team']:f['away_odds']}:
        raise ValueError('price mismatch')
    overround=implied(f['home_odds'])+implied(f['away_odds'])
    if not 1<=overround<=1.25:
        raise ValueError('invalid two-sided market')
    quote=audit.timestamp(market['last_update'] if 'last_update' in market else b['last_update'])
    if not (quote<=cached<=pred and freeze-quote<=dt.timedelta(hours=24)):
        raise ValueError('stale or future quote')
    f.update(frozen_at=freeze.isoformat(),quote_at=quote.isoformat(),cache_at=cached.isoformat(),
             cache_events_sha256=cache['events_sha256'],source_receipt_sha256=cache['source_receipt_sha256'])
    out=dict(forecast=f,forecast_sha256=audit.sha256_json(f))
    if len(json.dumps(out,sort_keys=True,separators=(',',':'),allow_nan=False).encode())>2048:
        raise ValueError('capture byte cap')
    return out

def pair_completed(capture, final):
    """Pure exact-ID final pairing. No inference of unknown first-known time."""
    f=capture['forecast']
    if audit.sha256_json(f)!=capture['forecast_sha256']:
        raise ValueError('frozen capture hash mismatch')
    if (final['sport'],final['espn_event_id'],final['home_team'],final['away_team'])!=(f['sport'],f['espn_event_id'],f['home_team'],f['away_team']):
        raise ValueError('final identity mismatch')
    start=audit.timestamp(f['event_start'])
    played=audit.timestamp(final['played_at'])
    known=audit.timestamp(final['known_at'])
    if (final['completed'] is not True or final['season_type']!=2 or
            abs(played-start)>dt.timedelta(hours=18) or known<max(start+dt.timedelta(hours=24),played) or
            not receipt_digest(final['source_receipt_sha256'])):
        raise ValueError('final provenance mismatch')
    h,a=final['home_score'],final['away_score']
    if any(type(x) is not int or x<0 for x in (h,a)) or h==a:
        raise ValueError('invalid or tied final score')
    g=dict(sport=f['sport'],event_id=f['event_id'],final_event_id=f['espn_event_id'],
           known_at=known.isoformat(),home_score=h,away_score=a,
           final_receipt_sha256=final['source_receipt_sha256'])
    return dict(copy.deepcopy(capture),grade=g,grade_sha256=audit.sha256_json(g))

def append_capture(existing, capture):
    """Return a new in-memory mapping; never mutate or overwrite a frozen row."""
    f=capture['forecast']
    if audit.sha256_json(f)!=capture['forecast_sha256']:
        raise ValueError('capture hash mismatch')
    key=(f['sport'],f['event_id'],f['model_version'])
    if key in existing:
        if existing[key]!=capture:
            raise ValueError('attempted frozen overwrite')
        return copy.deepcopy(existing)
    if any((v['forecast']['sport'],v['forecast']['espn_event_id'],v['forecast']['model_version'])==
           (f['sport'],f['espn_event_id'],f['model_version']) for v in existing.values()):
        raise ValueError('duplicate physical event')
    return copy.deepcopy(dict(existing) | {key:capture})



# Disposable synthetic persistence assessment. No production credentials,
# network, external clock or production storage adapter is supplied.
def canonical_bytes(value):
    return json.dumps(value,sort_keys=True,separators=(',',':'),allow_nan=False).encode()

def fixture_receipt(kind, payload, key):
    """Test signer only; production trust/key custody is not established."""
    body=dict(kind=kind,payload=payload)
    return dict(body,signature=hmac.new(key,canonical_bytes(body),hashlib.sha256).hexdigest())

def verify_fixture_receipt(receipt, kind, payload, key):
    if set(receipt)!={'kind','payload','signature'} or receipt['kind']!=kind or receipt['payload']!=payload:
        raise ValueError('receipt identity mismatch')
    expected=fixture_receipt(kind,payload,key)['signature']
    if not isinstance(receipt['signature'],str) or not hmac.compare_digest(receipt['signature'],expected):
        raise ValueError('receipt signature mismatch')
    return audit.sha256_json(receipt)

def fixture_capture(f, cache, captured_at, receipts, keys):
    """Require role-specific authenticated evidence before the pure capture seam."""
    if set(receipts)!={'training','eligibility','odds','prediction'} or set(keys)!=set(receipts):
        raise ValueError('missing receipt role')
    if len(set(keys.values()))!=4:
        raise ValueError('receipt roles must be isolated')
    training={k:f[k] for k in ('sport','model_version','training_cutoff')}
    eligibility={k:f[k] for k in ('sport','event_id','espn_event_id','home_team','away_team','event_start')}
    eligibility.update(regular_season=True,ap_top25_required=f['sport'] in ('americanfootball_ncaaf','basketball_ncaab'))
    odds={k:cache[k] for k in ('sport','collected_at','events_sha256')}
    for role,payload,ref in [('training',training,f['training_receipt_sha256']),
                             ('eligibility',eligibility,f['eligibility_receipt_sha256']),
                             ('odds',odds,cache['source_receipt_sha256'])]:
        if verify_fixture_receipt(receipts[role],role,payload,keys[role])!=ref:
            raise ValueError('receipt reference mismatch')
    # Bind exact model output and actual capture time, not only model metadata.
    verify_fixture_receipt(receipts['prediction'],'prediction',
                           dict(forecast=f,captured_at=captured_at,cache_receipt=cache['source_receipt_sha256']),keys['prediction'])
    result=compact_capture(f,cache,captured_at=captured_at)
    result['prediction_receipt_sha256']=audit.sha256_json(receipts['prediction'])
    if len(canonical_bytes(result))>2048:
        raise ValueError('authenticated capture byte cap')
    return result

def fixture_grade(capture, final, receipt, key):
    payload={k:v for k,v in final.items() if k!='source_receipt_sha256'}
    if verify_fixture_receipt(receipt,'final',payload,key)!=final['source_receipt_sha256']:
        raise ValueError('final receipt reference mismatch')
    return pair_completed(capture,final)

class FixtureStore:
    """Disposable SQLite assessment only. SQL triggers do not protect from owner DDL."""
    def __init__(self,path):
        self.conn=sqlite3.connect(path,timeout=1)
        self.conn.execute('PRAGMA foreign_keys=ON')
        self.conn.executescript("""
        CREATE TABLE IF NOT EXISTS forecasts(
          sport TEXT NOT NULL,event_id TEXT NOT NULL,version TEXT NOT NULL,
          physical_id TEXT NOT NULL,body BLOB NOT NULL CHECK(length(body)<=2048),
          PRIMARY KEY(sport,event_id,version),UNIQUE(sport,physical_id,version));
        CREATE TABLE IF NOT EXISTS grades(
          sport TEXT NOT NULL,event_id TEXT NOT NULL,version TEXT NOT NULL,
          body BLOB NOT NULL CHECK(length(body)<=1024),
          PRIMARY KEY(sport,event_id,version),
          FOREIGN KEY(sport,event_id,version) REFERENCES forecasts(sport,event_id,version));
        CREATE TRIGGER IF NOT EXISTS forecast_no_update BEFORE UPDATE ON forecasts BEGIN SELECT RAISE(ABORT,'append only'); END;
        CREATE TRIGGER IF NOT EXISTS forecast_no_delete BEFORE DELETE ON forecasts BEGIN SELECT RAISE(ABORT,'append only'); END;
        CREATE TRIGGER IF NOT EXISTS grade_no_update BEFORE UPDATE ON grades BEGIN SELECT RAISE(ABORT,'append only'); END;
        CREATE TRIGGER IF NOT EXISTS grade_no_delete BEFORE DELETE ON grades BEGIN SELECT RAISE(ABORT,'append only'); END;
        """)
        self.conn.execute('PRAGMA recursive_triggers=ON')
    def close(self):
        self.conn.close()
    def save(self,capture):
        f=capture['forecast']
        if audit.sha256_json(f)!=capture['forecast_sha256'] or not receipt_digest(capture.get('prediction_receipt_sha256')):
            raise ValueError('capture integrity or receipt missing')
        body=canonical_bytes(capture)
        key=(f['sport'],f['event_id'],f['model_version'])
        with self.conn:
            self.conn.execute('BEGIN IMMEDIATE')
            existing=self.conn.execute('SELECT body FROM forecasts WHERE sport=? AND event_id=? AND version=?',key).fetchone()
            if existing:
                if existing[0]!=body:raise ValueError('conflicting frozen forecast')
                return False
            self.conn.execute('INSERT INTO forecasts VALUES(?,?,?,?,?)',(*key,f['espn_event_id'],body))
        return True
    def grade(self,paired):
        f=paired['forecast'];g=paired['grade']
        if audit.sha256_json(g)!=paired['grade_sha256']:
            raise ValueError('grade integrity mismatch')
        cap={k:v for k,v in paired.items() if k not in ('grade','grade_sha256')}
        key=(f['sport'],f['event_id'],f['model_version'])
        body=canonical_bytes(dict(grade=g,grade_sha256=paired['grade_sha256']))
        with self.conn:
            self.conn.execute('BEGIN IMMEDIATE')
            stored=self.conn.execute('SELECT body FROM forecasts WHERE sport=? AND event_id=? AND version=?',key).fetchone()
            if not stored or stored[0]!=canonical_bytes(cap):raise ValueError('no exact frozen forecast')
            existing=self.conn.execute('SELECT body FROM grades WHERE sport=? AND event_id=? AND version=?',key).fetchone()
            if existing:
                if existing[0]!=body:raise ValueError('conflicting locked grade')
                return False
            self.conn.execute('INSERT INTO grades VALUES(?,?,?,?)',(*key,body))
        return True


def capture_delta(baseline, latest):
    """Progress-only comparison, never score or tune the frozen candidate."""
    old={r['record']['key']:r['record'] for r in audit.validate_ledger(baseline)}
    new={r['record']['key']:r['record'] for r in audit.validate_ledger(latest)}
    before=audit.timestamp(baseline['updated_at'])
    after=audit.timestamp(latest['updated_at'])
    if after<before or baseline['created_at']!=latest['created_at']:
        raise ValueError('ledger chronology or origin mismatch')
    if not old.keys()<=new.keys():
        raise ValueError('baseline forecast missing')
    added=collections.Counter()
    newly_graded=collections.Counter()
    for key,r in new.items():
        sport=r['forecast']['sport']
        market=r['forecast']['market']
        capture=audit.timestamp(r['first_recorded_at'])
        if capture>after or (r.get('grade') and audit.timestamp(r['grade']['graded_at'])>after):
            raise ValueError('record beyond ledger observation')
        if key not in old:
            if capture<=before:
                raise ValueError('new record predates baseline')
            added[(sport,market)]+=1
            continue
        previous=old[key]
        if (r['forecast_sha256']!=previous['forecast_sha256'] or
                capture!=audit.timestamp(previous['first_recorded_at'])):
            raise ValueError('frozen forecast changed')
        if previous.get('grade') is not None:
            if r.get('grade_sha256')!=previous.get('grade_sha256'):
                raise ValueError('locked grade changed')
        elif r.get('grade') is not None:
            if audit.timestamp(r['grade']['graded_at'])<=before:
                raise ValueError('new grade predates baseline')
            newly_graded[(sport,market)]+=1
    keys=sorted({(r['forecast']['sport'],r['forecast']['market']) for r in new.values()})
    return dict(baseline_updated_at=baseline['updated_at'],latest_updated_at=latest['updated_at'],
                baseline_count=len(old),latest_count=len(new),new_forecasts=sum(added.values()),
                new_grades=sum(newly_graded.values()),pending=sum(r.get('grade') is None for r in new.values()),
                coverage=[dict(sport=s,market=m,new_forecasts=added[s,m],new_grades=newly_graded[s,m])
                          for s,m in keys],performance_evaluated=False)


def pinned_ledger(path, expected):
    raw=Path(path).read_bytes()
    blob=hashlib.sha1(b'blob '+str(len(raw)).encode()+bytes([0])+raw).hexdigest()
    if blob!=expected:raise ValueError('wrong source ledger blob')
    return json.loads(raw)


def main():
    p=argparse.ArgumentParser();p.add_argument('--ledger',required=True);p.add_argument('--latest-ledger');a=p.parse_args()
    baseline=pinned_ledger(a.ledger,SOURCE_BLOB)
    progress=None
    if a.latest_ledger:
        latest=pinned_ledger(a.latest_ledger,'5aa580f4c2e0e7c9a9c51843221a89515e2e8fc7')
        progress=capture_delta(baseline,latest)
        print('SEA_CAPTURE_PROGRESS '+json.dumps(dict(latest_commit='02d8999e844b2e08c5bfe8e7dfb9ad6aabfba28a',**progress),sort_keys=True))
    print('SEA_MONEYLINE_RESEARCH '+json.dumps(dict(source_commit=SOURCE_COMMIT,
        score_only=descriptive(baseline),paired_moneyline=paired_moneyline([]),
        paired_input_status='NO_AUTHORIZED_PAIRED_MONEYLINE_ROWS_IN_THIS_SOURCE',
        limitations=['Spread/total sample is selection-biased and is not a moneyline backtest.',
                     'Final scores provide home-win labels only, not archived moneyline prices or raw ML model probabilities.',
                     'No six-sport canonical history export or new DB read. No profitability/promotion claims.',
                     'Paired evaluator is an offline interface; actual input authentication and coverage remain prerequisites.'],
        production_changes=0,model_promotions=0,database_queries=0,vendor_requests=0),sort_keys=True,allow_nan=False))

if __name__=='__main__':main()
