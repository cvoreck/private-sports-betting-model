-- STAGED ONLY. Apply once as a trusted database administrator only after resource,
-- role, migration, and activation review. No production execution by this PR.
-- No login or password created. Grant membership to a dedicated existing login
-- only after verifying its effective privileges; never to anon/authenticated.
BEGIN;
CREATE SCHEMA sea_propline_internal;
REVOKE ALL ON SCHEMA sea_propline_internal FROM PUBLIC;
CREATE ROLE sea_propline_budget_worker NOLOGIN;
CREATE TABLE sea_propline_internal.propline_daily_budget (
 utc_day TEXT PRIMARY KEY CHECK (utc_day ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$'),
 pacific_day TEXT UNIQUE NOT NULL CHECK (pacific_day ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$'),
 run_id TEXT NOT NULL CHECK (length(run_id) BETWEEN 1 AND 128),
 mask INTEGER NOT NULL CHECK (mask BETWEEN 0 AND 7),
 inflight TEXT NOT NULL CHECK (inflight IN ('','nhl_odds','cbb_injuries','cfb_injuries')),
 blocked INTEGER NOT NULL CHECK (blocked IN (0,1)),
 limit_n INTEGER NOT NULL CHECK (limit_n=1000),
 used_n INTEGER NOT NULL CHECK (used_n BETWEEN 0 AND limit_n),
 observed_at TEXT NOT NULL CHECK (length(observed_at) BETWEEN 20 AND 40),
 CHECK (inflight='' OR (inflight='nhl_odds' AND (mask & 1)=1)
        OR (inflight='cbb_injuries' AND (mask & 2)=2)
        OR (inflight='cfb_injuries' AND (mask & 4)=4))
);
REVOKE ALL ON TABLE sea_propline_internal.propline_daily_budget FROM PUBLIC;
GRANT USAGE ON SCHEMA sea_propline_internal TO sea_propline_budget_worker;
GRANT SELECT,INSERT,UPDATE ON TABLE sea_propline_internal.propline_daily_budget TO sea_propline_budget_worker;
ALTER TABLE sea_propline_internal.propline_daily_budget ENABLE ROW LEVEL SECURITY;
CREATE POLICY budget_select ON sea_propline_internal.propline_daily_budget FOR SELECT TO sea_propline_budget_worker USING (true);
CREATE POLICY budget_insert ON sea_propline_internal.propline_daily_budget FOR INSERT TO sea_propline_budget_worker WITH CHECK (true);
CREATE POLICY budget_update ON sea_propline_internal.propline_daily_budget FOR UPDATE TO sea_propline_budget_worker USING (true) WITH CHECK (true);
COMMIT;
