"""Review-only narrow publisher policy. No network/database access on import."""
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

PT = ZoneInfo('America/Los_Angeles')
MAX_QUOTE_AGE = timedelta(minutes=15)
MAX_PREDICTION_AGE = timedelta(hours=3)
REQUIRED_STEPS = ('Archive historical game, player and market data', 'Generate predictions', 'Publish Top 5 once')


def timestamp(value):
    try:
        t = value if isinstance(value, datetime) else datetime.fromisoformat(value.replace('Z', '+00:00'))
        if t.tzinfo is None or t.utcoffset() is None:
            return None
        return t.astimezone(timezone.utc)
    except (TypeError, ValueError, AttributeError, OverflowError):
        return None


def current(value, at, limit):
    t, a = timestamp(value), timestamp(at)
    return t is not None and a is not None and timedelta(0) <= a-t <= limit


def quote_current(candidate, now, *, buffer=timedelta(0)):
    """Both source and snapshot must be fresh; no future timestamp accepted."""
    a = timestamp(now)
    if a is None or buffer < timedelta(0):
        return False
    fields = [('quote_at', MAX_QUOTE_AGE), ('prediction_at', MAX_PREDICTION_AGE)]
    if candidate.get('odds_source') == 'The Odds API':
        fields.append(('snapshot_at', MAX_QUOTE_AGE))
    elif candidate.get('odds_source') != 'PropLine':
        return False
    return all(current(candidate.get(field), a, age) and current(candidate.get(field), a+buffer, age)
               for field, age in fields)


def market_stamp(market, bookmaker):
    # A present-but-invalid market timestamp is NOT replaced by a valid book timestamp.
    return market['last_update'] if 'last_update' in market else bookmaker.get('last_update')


def eligible_schedule(now, created_at, attempt):
    a, c = timestamp(now), timestamp(created_at)
    if a is None or c is None or c > a or type(attempt) is not int or attempt != 1:
        return 'REFUSED_METADATA'
    local, created = a.astimezone(PT), c.astimezone(PT)
    if local.date() != created.date():
        return 'REFUSED_CROSS_DAY'
    if local.hour < 6:
        return 'EARLY_SKIP'
    if local.hour >= 18:
        return 'MISSED_WINDOW'
    return 'MORNING' if local.hour < 8 else 'LATE_RECOVERY'


def never_executed(job):
    """Complete GitHub job-attempt record proves a skipped job had no active step."""
    steps = job.get('steps')
    return (job.get('name') == 'publish' and job.get('status') == 'completed'
            and job.get('conclusion') == 'skipped' and isinstance(steps, list)
            and all(isinstance(s, dict) and s.get('conclusion') == 'skipped' for s in steps))


def prior_attempts(runs, jobs_by_id, run_id, now):
    """Caller supplies complete same-day history, all job attempts, trusted metadata.
    Missing/uncertain step receipts block automatic full collection. Queued runs have not executed.
    """
    a = timestamp(now)
    if a is None or not isinstance(runs,list) or len(runs)>100:
        return 'REFUSED_METADATA'
    prior_collection = False
    seen = set()
    for run in runs:
        rid = str(run.get('id',''))
        created = timestamp(run.get('created_at'))
        if not rid.isdigit() or rid in seen or created is None or created > a:
            return 'REFUSED_METADATA'
        seen.add(rid)
        if rid == str(run_id) or created.astimezone(PT).date()!=a.astimezone(PT).date():
            continue
        if run.get('status') in ('queued','requested','pending','waiting'):
            # A never-started first attempt can be ignored only with no execution receipt.
            if run.get('run_attempt') == 1 and not run.get('run_started_at'):
                continue
            return 'REFUSED_METADATA'
        if run.get('status')!='completed':
            return 'REFUSED_METADATA'
        jobs=jobs_by_id.get(rid)
        if not isinstance(jobs,list) or not jobs or len(jobs)>100:
            return 'REFUSED_METADATA'
        for job in jobs:
            if job.get('name')!='publish' or job.get('status')!='completed':
                return 'REFUSED_METADATA'
            if never_executed(job):
                continue
            steps=job.get('steps')
            if not isinstance(steps,list):
                return 'REFUSED_METADATA'
            named={s.get('name'):s for s in steps}
            required = REQUIRED_STEPS if run.get('_workflow') != 'legacy' else REQUIRED_STEPS[:2] + ('Publish Top 5',)
            if len(named)!=len(steps) or any(n not in named for n in required):
                return 'REFUSED_METADATA'
            if named[required[2]].get('conclusion')=='success':
                return 'DUPLICATE_PUBLISH_ATTEMPT'
            # Any non-skipped collector attempt can have spent credits before persisting.
            if named[required[0]].get('conclusion')!='skipped':
                prior_collection=True
    if str(run_id) not in seen:
        return 'REFUSED_METADATA'
    return 'CACHED_ONLY' if prior_collection else 'FULL_ALLOWED'


def decision(now, created_at, attempt, runs, jobs, run_id):
    window=eligible_schedule(now,created_at,attempt)
    if window not in ('MORNING','LATE_RECOVERY'):
        return {'run':False,'collect':False,'optional':False,'reason':window}
    past=prior_attempts(runs,jobs,run_id,now)
    run=past in ('FULL_ALLOWED','CACHED_ONLY')
    return {'run':run,'collect':past=='FULL_ALLOWED','optional':window=='MORNING' and past=='FULL_ALLOWED',
            'reason':f'{window}:{past}'}
