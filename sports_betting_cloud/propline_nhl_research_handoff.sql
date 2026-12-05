-- REVIEW ONLY; explicit resource clearance and approval required before execution.
-- Choose today's or tomorrow's Pacific slate by changing the one offset (0 or 1).
-- Exact handoff_json cell goes into protected environment secret, not chat/logs.
BEGIN READ ONLY;
SET LOCAL statement_timeout = '8s';
SET LOCAL lock_timeout = '1s';
WITH settings AS MATERIALIZED (
 SELECT now() AS at, (now() AT TIME ZONE 'America/Los_Angeles')::date + 1 AS target
), cache AS MATERIALIZED (
 SELECT collected_at,payload FROM public.historical_snapshots,settings
 WHERE source='the-odds-api' AND sport='icehockey_nhl'
 AND category='daily_odds_cache' AND item_key=settings.target::text
 AND collected_at BETWEEN settings.at-interval '3 hours' AND settings.at
 ORDER BY collected_at DESC,id DESC LIMIT 1
), safe_cache AS MATERIALIZED (
 SELECT collected_at,payload FROM cache
 WHERE CASE WHEN jsonb_typeof(payload->'events')='array'
 THEN octet_length(payload::text)<=524288 AND jsonb_array_length(payload->'events')<=128
 ELSE false END
), primary_rows AS MATERIALIZED (
 SELECT jsonb_build_object('id',e->'id','sport_key',e->'sport_key',
 'home_team',e->'home_team','away_team',e->'away_team','commence_time',e->'commence_time',
 'live',e->'live','completed',e->'completed','status',e->'status',
 'bookmakers',COALESCE((SELECT jsonb_agg(jsonb_build_object('key',b->'key','title',b->'title',
 'last_update',b->'last_update','markets',COALESCE((SELECT jsonb_agg(m)
 FROM jsonb_array_elements(COALESCE(b->'markets','[]'::jsonb)) m WHERE m->>'key'='h2h'),'[]'::jsonb)))
 FROM jsonb_array_elements(COALESCE(e->'bookmakers','[]'::jsonb)) b
 WHERE b->>'key' IN ('draftkings','fanduel')),'[]'::jsonb)) AS value
 FROM safe_cache CROSS JOIN LATERAL jsonb_array_elements(payload->'events') e
), recent AS MATERIALIZED (
 SELECT event_id,played_at,home_team_id,away_team_id,home_score,away_score
 FROM public.canonical_completed_games,settings
 WHERE sport='icehockey_nhl' AND season_type=2 AND played_at<settings.at-interval '6 hours'
 AND played_at>=settings.at-interval '45 days'
 ORDER BY played_at DESC,event_id DESC LIMIT 512
), teams AS MATERIALIZED (
 SELECT home_team_id AS team_id FROM recent
 UNION SELECT away_team_id AS team_id FROM recent
), history AS MATERIALIZED (
 SELECT DISTINCT r.event_id,r.played_at,r.home_team_id,r.away_team_id,r.home_score,r.away_score
 FROM teams CROSS JOIN LATERAL (
 SELECT * FROM recent WHERE home_team_id=teams.team_id OR away_team_id=teams.team_id
 ORDER BY played_at DESC,event_id DESC LIMIT 10) r
), candidate AS MATERIALIZED (
 SELECT jsonb_build_object('sport',sport,'version','nhl-research-candidate-20261130',
 'trained_at',trained_at,'status',status,'train_games',train_games,'test_games',test_games,
 'candidate_logloss',candidate_logloss,'baseline_logloss',baseline_logloss,
 'coefficients',jsonb_build_object('weights',details->'candidate_weights',
 'features',jsonb_build_array('intercept','win_rate_diff_last10','margin_diff_last10_scaled',
 'home_away_win_rate_diff_last10','goals_for_diff_last10_scaled','goals_against_diff_last10_scaled',
 'rest_days_diff_scaled'),'margin_scale',2.5)) AS value
 FROM public.sports_edge_training_runs WHERE sport='icehockey_nhl'
 AND trained_at='2026-11-30T12:54:34.333979+00:00'::timestamptz
 AND status='rejected_below_baseline_threshold' AND train_games=5396 AND test_games=1349
 AND jsonb_typeof(details->'candidate_weights')='array'
), bundle AS (
 SELECT jsonb_build_object('source','sea-readonly-nhl-research-v2','target_day',settings.target,
 'exported_at',settings.at,'cache_present',EXISTS(SELECT 1 FROM safe_cache),
 'cache_at',(SELECT collected_at FROM safe_cache),
 'primary',COALESCE((SELECT jsonb_agg(value) FROM primary_rows),'[]'::jsonb),
 'history',COALESCE((SELECT jsonb_agg(to_jsonb(h) ORDER BY played_at,event_id) FROM history h),'[]'::jsonb),
 'model',(SELECT value FROM candidate LIMIT 1))::text AS body,
 ((SELECT count(*) FROM candidate)=1 AND (SELECT count(*) FROM teams)<=32
 AND (SELECT count(*) FROM history) BETWEEN 1 AND 320
 AND (SELECT count(*) FROM recent)<512
 AND ((SELECT count(*) FROM cache)=0 OR (SELECT count(*) FROM safe_cache)=1)) AS valid
 FROM settings
)
SELECT CASE WHEN valid AND octet_length(body)<=40960 THEN body END AS handoff_json,
 CASE WHEN valid AND octet_length(body)<=40960 THEN encode(sha256(convert_to(body,'UTF8')),'hex') END AS handoff_sha256,
 octet_length(body) AS bytes FROM bundle;
COMMIT;
