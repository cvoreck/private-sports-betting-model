"""Read-only six-sport moneyline research. No database, API, publisher or promotion.

Existing spread/total ledger supplies final scores only; do not interpret its
conditional cover probabilities as moneyline probabilities. Paired moneyline
research accepts only separately authorized frozen pregame ML records.
"""
import argparse
import collections
import datetime as dt
import hashlib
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

def main():
    p=argparse.ArgumentParser();p.add_argument('--ledger',required=True);a=p.parse_args()
    raw=Path(a.ledger).read_bytes()
    blob=hashlib.sha1(b'blob '+str(len(raw)).encode()+b'\0'+raw).hexdigest()
    if blob!=SOURCE_BLOB:raise ValueError('wrong source ledger blob')
    print('SEA_MONEYLINE_RESEARCH '+json.dumps(dict(source_commit=SOURCE_COMMIT,
        score_only=descriptive(json.loads(raw)),paired_moneyline=paired_moneyline([]),
        paired_input_status='NO_AUTHORIZED_PAIRED_MONEYLINE_ROWS_IN_THIS_SOURCE',
        limitations=['Spread/total sample is selection-biased and is not a moneyline backtest.',
                     'Final scores provide home-win labels only, not archived moneyline prices or raw ML model probabilities.',
                     'No six-sport canonical history export or new DB read. No profitability/promotion claims.',
                     'Paired evaluator is an offline interface; actual input authentication and coverage remain prerequisites.'],
        production_changes=0,model_promotions=0,database_queries=0,vendor_requests=0),sort_keys=True,allow_nan=False))

if __name__=='__main__':main()
