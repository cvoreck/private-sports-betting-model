"""Chronological research-only probability calibration on immutable Phase 6B records."""
import argparse
import collections
import datetime as dt
import json
import math
from pathlib import Path
import phase6c_readonly_audit as audit

MIN_TRAIN=30
MIN_HOLDOUT=20
WEIGHTS=(0.,.25,.5,.75,1.)
OFFSETS=(-.2,-.1,0.,.1,.2)

def logit(p):
    return math.log(p/(1-p))

def predict(m,s,w,b):
    # Bound inputs using validation; market baseline is w=0,b=0.
    x=logit(m)+w*(logit(s)-logit(m))+b
    return 1/(1+math.exp(-x))

def loss(p,y):
    return -math.log(p if y else 1-p)

def fit(rows):
    if len(rows)<MIN_TRAIN:
        return None
    def objective(pair):
        w,b=pair
        return (sum(loss(predict(r['market'],r['shadow'],w,b),r['y']) for r in rows)/len(rows)
                + .002*w*w + .01*b*b, w, abs(b), b)
    return min(((w,b) for w in WEIGHTS for b in OFFSETS),key=objective)

def evaluate(ledger,commit):
    checked=audit.validate_ledger(ledger)
    groups=collections.defaultdict(list)
    for r in checked:
        rec=r['record'];fc=rec['forecast']
        groups[(fc['sport'],fc['market'],fc['model_version'])].append(r)
    result=[]
    for (sport,market,version),rows in sorted(groups.items()):
        dates=sorted({audit.timestamp(r['record']['first_recorded_at']).date() for r in rows})
        if len(dates)<2:
            continue
        cutoff=dt.datetime.combine(dates[int(len(dates)*.6)],dt.time(),tzinfo=dt.timezone.utc)
        train=[];test=[]; embargo=0
        seen=set()
        for r in rows:
            if not r['evaluated']:continue
            rec=r['record'];fc=rec['forecast'];g=rec['grade']
            side='home' if market=='spreads' else 'over'
            outcome=g['side_results'][side]
            if outcome=='P':continue
            # No duplicate physical final identity in one sport/market/version.
            identity=g['final_event_id']
            if not identity or identity in seen:
                raise ValueError('duplicate graded final identity')
            seen.add(identity)
            freeze=audit.timestamp(rec['first_recorded_at'])
            known=audit.timestamp(g['graded_at'])
            v=fc['selections'][side]
            row=dict(market=v['market_no_vig_conditional'],shadow=v['shadow_conditional_nonpush'],y=int(outcome=='W'))
            if freeze<cutoff:
                if known<cutoff:train.append(row)
                else:embargo+=1
            else:test.append(row)
        report=dict(sport=sport,market=market,version=version,cutoff_utc=cutoff.isoformat(),
                    train=len(train),holdout=len(test),embargoed=embargo,status='insufficient_sample')
        pair=fit(train)
        if pair is not None and len(test)>=MIN_HOLDOUT:
            w,b=pair
            vals=[(r['market'],r['shadow'],predict(r['market'],r['shadow'],w,b),r['y']) for r in test]
            report.update(status='historical_holdout_only',weight=w,offset=b)
            for i,name in enumerate(('market','shadow','calibrated')):
                report[name+'_logloss']=round(sum(loss(v[i],v[3]) for v in vals)/len(vals),7)
                report[name+'_brier']=round(sum((v[i]-v[3])**2 for v in vals)/len(vals),7)
            differences=[loss(v[0],v[3])-loss(v[2],v[3]) for v in vals]
            report['logloss_gain_ci']=audit.paired_bootstrap(differences,20261206)
        result.append(report)
    return dict(source_commit=commit,source_updated_at=ledger['updated_at'],groups=result,
        model_promoted=False,production_changes=0,database_queries=0,vendor_requests=0,
        limitations=['Retrospective chronological split of frozen forecasts, not a new prospective trial.',
                     'Training grades must have been available strictly before the cutoff.',
                     'Cutoff chosen from all capture dates, not performance. Conditional on nonpush.',
                     'Small samples and multiple comparisons; no profitability or promotion claims.',
                     'Future evaluation must freeze parameters and use genuinely new observations.'])

if __name__=='__main__':
    p=argparse.ArgumentParser()
    p.add_argument('--ledger',required=True);p.add_argument('--ledger-commit',required=True)
    a=p.parse_args()
    print('SEA_CALIBRATION_REPORT '+json.dumps(evaluate(json.loads(Path(a.ledger).read_text()),a.ledger_commit),sort_keys=True,allow_nan=False))
