"""Review-only schedule recovery policy; no I/O or vendor calls."""
from datetime import time
from sea_publisher_recovery import never_executed

PRIMARY_CRON = '7 6 * * *'
RECOVERY_CRON = '37 7 * * *'
SETTLEMENT = 'Settle unresolved picks from previous days (ESPN only)'
COLLECTION = 'Archive historical game, player and market data'
PUBLISH = 'Publish Top 5 once'


def refuse(reason):
    return dict(run=False, collect=False, optional=False, settle=False, reason=reason)


def schedule_kind(env, local):
    cron = env.get('SCHEDULE_CRON')
    if cron == PRIMARY_CRON:
        return 'primary' if local.time() >= time(6, 7) else None
    if cron == RECOVERY_CRON:
        if env.get('SEA_PUBLISHER_RECOVERY_ENABLED') == 'true' and local.time() >= time(7, 37):
            return 'recovery'
    return None


def guarded_schedule(decision, kind, rows, jobs, run_id, day, card_exists, collection_exists):
    """Caller has verified run identity, bounded complete history, and the window.

    Both scheduled invocations share one concurrency group. Uncertain or prior
    vendor work blocks automated replay. A durable claim is still required in
    the collector itself before network I/O. Callbacks must raise on errors.
    """
    if kind not in ('primary', 'recovery') or not decision['run']:
        return refuse('SCHEDULE_REFUSED:' + decision['reason'])
    if not decision['collect']:
        return refuse('PRIOR_COLLECTION_OR_UNCERTAIN')
    settle = True
    for row in rows:
        rid = str(row.get('id', ''))
        if rid == run_id:
            continue
        if row.get('status') in ('queued', 'requested', 'pending', 'waiting'):
            if row.get('run_attempt') == 1 and not row.get('run_started_at'):
                continue
            return refuse('UNCERTAIN_PRIOR_RUN')
        if row.get('status') != 'completed' or not jobs.get(rid):
            return refuse('UNCERTAIN_PRIOR_RUN')
        for job in jobs[rid]:
            if never_executed(job):
                continue
            steps = job.get('steps')
            if not isinstance(steps, list):
                return refuse('UNCERTAIN_PRIOR_STEPS')
            named = {s.get('name'): s for s in steps}
            pub = 'Publish Top 5' if row.get('_workflow') == 'legacy' else PUBLISH
            if len(named) != len(steps) or any(n not in named for n in (COLLECTION, pub, SETTLEMENT)):
                return refuse('UNCERTAIN_PRIOR_STEPS')
            if named[COLLECTION].get('conclusion') != 'skipped' or named[pub].get('conclusion') != 'skipped':
                return refuse('PRIOR_COLLECTION_OR_PUBLICATION_ATTEMPT')
            if named[SETTLEMENT].get('conclusion') != 'skipped':
                settle = False
    if card_exists(day) is not False:
        return refuse('CARD_RECEIPT_EXISTS_OR_UNCERTAIN')
    if collection_exists(day) is not False:
        return refuse('COLLECTION_CLAIM_EXISTS_OR_UNCERTAIN')
    return dict(run=True, collect=True, optional=False, settle=settle,
                reason='GUARDED_' + kind.upper() + ':FIRST_COLLECTION')
