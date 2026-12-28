"""Pre-registered, research-only NHL spread prospective evaluation."""
import argparse
import hashlib
import json
import math
from pathlib import Path
import phase6c_readonly_audit as audit
from phase7_calibration_research import predict,loss

MANIFEST={"candidate_id":"nhl-spread-market-offset-v1-research","sport":"icehockey_nhl","market":"spreads","source_model":"phase6a-market-anchor-v1-SHADOW-NOT-CALIBRATED","source_ledger_commit":"2d0db0db2e1e12c87cdf4dfc469b8069b050001a","source_ledger_blob":"b8ce501ad1a840b097c10cdf183e7b85b060376e","source_audit_run":47729702175,"source_train_n":49,"source_holdout_n":26,"weight":0,"offset":-0.2,"eligible_from_utc":"2026-12-08T00:00:00Z","minimum_new_nonpush_games":100,"review_once_at_n":100,"minimum_logloss_gain":0.005,"bootstrap_seed":20261208,"bootstrap_repetitions":3000,"research_only":True,"auto_promote":False}
def evaluate(baseline,current):
    baseline_rows=audit.validate_ledger(baseline)
    rows=audit.validate_ledger(current)
    cutoff=audit.timestamp(MANIFEST['eligible_from_utc'])
    if audit.timestamp(baseline['updated_at'])>=cutoff:
        raise ValueError('baseline not frozen before trial')
    if audit.timestamp(current['updated_at'])<audit.timestamp(baseline['updated_at']):
        raise ValueError('ledger regressed')
    old={r['record']['key']:r['record'] for r in baseline_rows}
    current_map={r['record']['key']:r['record'] for r in rows}
    old_games={r['game'] for r in baseline_rows}
    old_finals={(r['game'][0],r['record']['grade']['final_event_id']) for r in baseline_rows if r['graded']}
    for k,v in old.items():
        cur=current_map.get(k)
        if (not cur or cur['forecast_sha256']!=v['forecast_sha256'] or cur['first_recorded_at']!=v['first_recorded_at']
            or (v.get('grade_sha256') is not None and cur['grade_sha256']!=v['grade_sha256'])):
            raise ValueError('baseline history changed')
    eligible=[];seen_games=set()
    for r in rows:
        rec=r['record'];f=rec['forecast']
        if (r['game'] in old_games or f['sport']!=MANIFEST['sport'] or f['market']!=MANIFEST['market']
            or f['model_version']!=MANIFEST['source_model'] or f['status']!='SHADOW_ONLY'):
            continue
        freeze=audit.timestamp(rec['first_recorded_at'])
        quote=audit.timestamp(f['source_quote_captured_at'])
        start=audit.timestamp(f['event_start'])
        if not cutoff<=quote<=freeze<start:continue
        if freeze>audit.timestamp(current['updated_at']):raise ValueError('future capture')
        if r['game'] in seen_games:raise ValueError('duplicate eligible game')
        seen_games.add(r['game'])
        eligible.append((freeze,rec['key'],r))
    # Fixed capture-order cohort. Pending entries cannot be skipped to select favorable outcomes.
    eligible.sort(key=lambda x:(x[0],x[1]))
    cohort=[];pending=0;pushes=0;seen_finals=set()
    for _,_,r in eligible:
        rec=r['record'];f=rec['forecast']
        if not r['graded']:
            pending+=1
            break
        g=rec['grade'];identity=(f['sport'],g['final_event_id'])
        if identity in old_finals or identity in seen_finals:raise ValueError('duplicate final identity')
        seen_finals.add(identity)
        if audit.timestamp(g['graded_at'])>audit.timestamp(current['updated_at']):raise ValueError('future grade')
        outcome=g['side_results']['home']
        if outcome=='P':
            pushes+=1;continue
        if outcome not in ('W','L'):raise ValueError('bad outcome')
        p=f['selections']['home']['market_no_vig_conditional'];s=f['selections']['home']['shadow_conditional_nonpush']
        q=predict(p,s,MANIFEST['weight'],MANIFEST['offset'])
        cohort.append((p,q,int(outcome=='W')))
        if len(cohort)==MANIFEST['review_once_at_n']:break
    out=dict(candidate_id=MANIFEST['candidate_id'],eligible_captures=len(eligible),ordered_graded_nonpush=len(cohort),
             pushes=pushes,blocked_by_pending=bool(pending),target_n=MANIFEST['review_once_at_n'],
             status='collecting',model_promoted=False,production_changes=0,database_queries=0,vendor_requests=0)
    # No interim outcome-based metrics: fixed first 100 nonpush games only.
    if len(cohort)==MANIFEST['review_once_at_n']:
        n=len(cohort)
        differences=[loss(p,y)-loss(q,y) for p,q,y in cohort]
        gain=sum(differences)/n
        ci=audit.paired_bootstrap(differences,MANIFEST['bootstrap_seed'],MANIFEST['bootstrap_repetitions'])
        base_brier=sum((p-y)**2 for p,q,y in cohort)/n
        candidate_brier=sum((q-y)**2 for p,q,y in cohort)/n
        out.update(status='fixed_cohort_complete',logloss_gain=gain,paired_ci=ci,
                   baseline_brier=base_brier,candidate_brier=candidate_brier,
                   research_review_pass=bool(gain>=MANIFEST['minimum_logloss_gain'] and ci and ci[0]>0 and candidate_brier<base_brier))
    return out

if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('--baseline',required=True);p.add_argument('--current',required=True)
    a=p.parse_args()
    raw=Path(a.baseline).read_bytes()
    blob=hashlib.sha1(b'blob '+str(len(raw)).encode()+b'\0'+raw).hexdigest()
    if blob!=MANIFEST['source_ledger_blob']:raise ValueError('wrong baseline blob')
    print('SEA_FROZEN_NHL_REPORT '+json.dumps(evaluate(json.loads(raw),json.loads(Path(a.current).read_bytes())),sort_keys=True,allow_nan=False))
