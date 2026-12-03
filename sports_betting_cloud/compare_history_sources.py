"""One-time read-only final validation via existing comparison workflow.
Only MLB raw rows are downloaded; all sports' canonical coverage is checked.
No model promotion, API calls, or DB writes.
"""
import json
import logging
import math
import os
from collections import Counter
from datetime import datetime, timezone, date
from pathlib import Path

import psycopg
from psycopg.rows import dict_row
from weekly_trainer import SPORTS, load_training_rows, dataset, fit, evaluate, predict
from five_season_research import season_year

MLB = 'baseball_mlb'

def equivalent(a, b):
    return (a[0] == b[0] and a[1] == b[1] and a[3] == b[3]
            and len(a[2]) == len(b[2])
            and all(math.isclose(x,y,rel_tol=1e-10,abs_tol=1e-10)
                    for x,y in zip(a[2], b[2])))

def mlb_check(raw, compact):
    rm, cm = {r[1]: r for r in raw}, {r[1]: r for r in compact}
    shared = rm.keys() & cm.keys()
    extra = [cm[e] for e in cm.keys() - rm.keys()]
    missing = len(rm.keys() - cm.keys())
    mismatches = sum(not equivalent(rm[e], cm[e]) for e in shared)
    cutoff = raw[int(len(raw)*.8)][0]
    rt = [r for r in raw if r[0] < cutoff]
    ct = [r for r in compact if r[0] < cutoff]
    test_raw = [r for r in raw if r[0] >= cutoff and r[1] in shared]
    test_compact = [cm[r[1]] for r in test_raw]
    if min(len(rt),len(ct)) < 80 or len(test_raw)<25:
        raise RuntimeError('Insufficient common chronological holdout')
    rw, cw = fit(rt), fit(ct)
    rp, cp = predict(rw,test_raw), predict(cw,test_compact)
    dates = sorted(r[0].date().isoformat() for r in extra)
    # Both models use their own source's pre-cutoff training set, and
    # evaluate only identical event IDs and outcomes after that cutoff.
    return dict(raw_examples=len(raw),compact_examples=len(compact),
        raw_only_examples=missing,compact_only_examples=len(extra),
        shared_examples=len(shared),shared_feature_date_or_outcome_mismatches=mismatches,
        extra_first_date=dates[0] if dates else None,
        extra_last_date=dates[-1] if dates else None,
        extras_outside_2026_recovery_window=sum(not(date(2026,3,1)<=r[0].date()<=date(2026,11,16)) for r in extra),
        cutoff=cutoff.isoformat(),raw_train=len(rt),compact_train=len(ct),
        common_test=len(test_raw),raw_logloss=evaluate(rw,test_raw),
        compact_logloss=evaluate(cw,test_compact),
        max_prediction_delta=max(abs(a-b) for a,b in zip(rp,cp)),
        training_examples_equivalent=(len(rt)==len(ct) and all(equivalent(a,b) for a,b in zip(rt,ct))))

def main():
    logging.basicConfig(level=logging.INFO,format='%(levelname)s %(message)s')
    report=dict(created_at=datetime.now(timezone.utc).isoformat(),read_only=True,
                database_writes=0,external_api_calls=0,model_promotions=0,
                sports={},scope='MLB common holdout and all canonical season coverage')
    with psycopg.connect(os.environ['DATABASE_URL'],row_factory=dict_row,connect_timeout=20) as conn:
        conn.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
        os.environ['CANONICAL_HISTORY']='1'
        for sport in SPORTS:
            rows=load_training_rows(conn,sport)
            examples,n=dataset(rows,sport)
            counts=Counter(season_year(sport,r[0]) for r in examples)
            report['sports'][sport]=dict(unique_regular_finals=n,eligible_examples=len(examples),
                by_season={str(y):counts[y] for y in range(2022,2027)},
                first_example=examples[0][0].isoformat(),last_example=examples[-1][0].isoformat())
            logging.info('COVERAGE %s %s',sport,json.dumps(report['sports'][sport]))
            if sport==MLB:
                os.environ['CANONICAL_HISTORY']='0'
                raw,_=dataset(load_training_rows(conn,sport),sport)
                os.environ['CANONICAL_HISTORY']='1'
                report['mlb_common_holdout']=mlb_check(raw,examples)
                logging.info('MLB_COMMON_HOLDOUT %s',json.dumps(report['mlb_common_holdout']))
        progress=conn.execute("""SELECT count(*) AS days, min(day) AS first_day,
            max(day) AS last_day, sum(regular_finals) AS regular_finals,
            sum(games_inserted) AS games_inserted
            FROM mlb_2026_canonical_import_progress""").fetchone()
        report['mlb_import_progress']=dict(progress)
        logging.info('MLB_IMPORT_PROGRESS %s',json.dumps(dict(progress),default=str))
        conn.rollback()
    report['decision']='REVIEW_BEFORE_MIGRATION_AND_DELETION'
    Path('history_source_comparison_report.json').write_text(json.dumps(report,indent=2,default=str)+'\n')
    logging.info('Final validation complete; database unchanged')

if __name__=='__main__':
    main()
