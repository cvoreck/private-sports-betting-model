-- REVIEW ONLY. Do not execute until fresh egress and read-only access are cleared.
-- One transaction, no persistent writes, no vendor calls. Run once in SQL Editor.
-- Copy the exact handoff_json cell (not a JSON reserialization) and its SHA-256.
-- A NULL handoff is a refusal. Never broaden the date, timeout, or byte limit.
BEGIN READ ONLY;
SET LOCAL statement_timeout = '8s';
SET LOCAL lock_timeout = '1s';
WITH settings AS MATERIALIZED (
    SELECT now() AS at,
           (now() AT TIME ZONE 'America/Los_Angeles')::date AS day,
           now() - interval '6 hours' AS cutoff
), cache AS MATERIALIZED (
    SELECT collected_at, payload
    FROM public.historical_snapshots, settings
    WHERE source='the-odds-api' AND sport='icehockey_nhl'
      AND category='daily_odds_cache' AND item_key=settings.day::text
      AND collected_at BETWEEN settings.at - interval '3 hours' AND settings.at
    ORDER BY collected_at DESC, id DESC LIMIT 1
), primary_rows AS MATERIALIZED (
    SELECT jsonb_build_object(
        'id', e->'id', 'sport_key', e->'sport_key',
        'home_team', e->'home_team', 'away_team', e->'away_team',
        'commence_time', e->'commence_time',
        'live', e->'live', 'completed', e->'completed', 'status', e->'status',
        'bookmakers', COALESCE((
            SELECT jsonb_agg(jsonb_build_object(
                'key', b->'key', 'title', b->'title', 'last_update', b->'last_update',
                'markets', COALESCE((
                    SELECT jsonb_agg(m)
                    FROM jsonb_array_elements(COALESCE(b->'markets','[]'::jsonb)) m
                    WHERE m->>'key'='h2h'
                ),'[]'::jsonb)
            ))
            FROM jsonb_array_elements(COALESCE(e->'bookmakers','[]'::jsonb)) b
            WHERE b->>'key' IN ('draftkings','fanduel')
        ),'[]'::jsonb)
    ) AS value
    FROM cache
    CROSS JOIN LATERAL jsonb_array_elements(
        CASE WHEN jsonb_typeof(payload->'events')='array'
                  AND octet_length(payload::text)<=524288
                  AND jsonb_array_length(payload->'events')<=128
             THEN payload->'events' ELSE '[]'::jsonb END) e
), latest_board AS MATERIALIZED (
    SELECT DISTINCT ON (event_id) event_id, payload, collected_at
    FROM public.historical_snapshots, settings
    WHERE source='espn' AND sport='icehockey_nhl' AND category='game'
      AND item_key IN (to_char(settings.day,'YYYYMMDD'), to_char(settings.day+1,'YYYYMMDD'))
      AND collected_at BETWEEN settings.at-interval '3 hours' AND settings.at
    ORDER BY event_id, collected_at DESC, id DESC
    LIMIT 129
), board AS MATERIALIZED (
    SELECT jsonb_build_object(
      'id',payload->'id','date',payload->'date','season',payload->'season',
      'competitions',jsonb_build_array(jsonb_build_object(
        'status',COALESCE(payload#>'{competitions,0,status}',payload->'status'),
        'competitors',(
          SELECT jsonb_agg(jsonb_build_object('homeAway', t->'homeAway',
             'team',jsonb_build_object('id',t#>'{team,id}','displayName',t#>'{team,displayName}')))
          FROM jsonb_array_elements(payload#>'{competitions,0,competitors}') t
        )
      ))
    ) AS value
    FROM latest_board, settings
    WHERE payload#>>'{season,type}'='2'
      AND jsonb_array_length(payload->'competitions')=1
      AND COALESCE(payload#>>'{competitions,0,status,type,state}',payload#>>'{status,type,state}')='pre'
      AND COALESCE(payload#>>'{competitions,0,status,type,completed}',payload#>>'{status,type,completed}')='false'
      AND (payload->>'date')::timestamptz>settings.at
      AND ((payload->>'date')::timestamptz AT TIME ZONE 'America/Los_Angeles')::date=settings.day
), teams AS MATERIALIZED (
    SELECT DISTINCT t#>>'{team,id}' AS team_id
    FROM board
    CROSS JOIN LATERAL jsonb_array_elements(value#>'{competitions,0,competitors}') t
    WHERE t#>>'{team,id}' IS NOT NULL
    LIMIT 33
), history AS MATERIALIZED (
    SELECT DISTINCT r.event_id, r.played_at, r.home_team_id, r.away_team_id,
           r.home_score, r.away_score
    FROM teams CROSS JOIN settings
    CROSS JOIN LATERAL (
        SELECT event_id, played_at, home_team_id, away_team_id, home_score, away_score
        FROM public.canonical_completed_games
        WHERE sport='icehockey_nhl' AND season_type=2 AND played_at<settings.cutoff
          AND (home_team_id=teams.team_id OR away_team_id=teams.team_id)
        ORDER BY played_at DESC, event_id DESC LIMIT 10
    ) r
), bundle AS (
    SELECT jsonb_build_object(
        'source','sea-readonly-nhl-v1','exported_at',settings.at,
        'pacific_day',settings.day,
        'cache_at',(SELECT collected_at FROM cache),
        'cache_present',COALESCE((SELECT
            CASE WHEN jsonb_typeof(payload->'events')='array'
                 THEN octet_length(payload::text)<=524288 AND jsonb_array_length(payload->'events')<=128
                 ELSE false END FROM cache),false),
        'primary',COALESCE((SELECT jsonb_agg(value) FROM primary_rows),'[]'::jsonb),
        'espn_events',COALESCE((SELECT jsonb_agg(value) FROM board),'[]'::jsonb),
        'model',(SELECT jsonb_build_object('sport',sport,'version',version,
              'trained_at',trained_at,'coefficients',coefficients)
            FROM public.sports_edge_trained_models WHERE sport='icehockey_nhl'),
        'history',COALESCE((SELECT jsonb_agg(to_jsonb(h) ORDER BY h.played_at,h.event_id) FROM history h),'[]'::jsonb)
    )::text AS body,
    ((SELECT count(*) FROM latest_board)<129 AND
     (SELECT count(*) FROM teams)<=32 AND
     (SELECT count(*) FROM history)<=320) AS within_counts
    FROM settings
)
SELECT CASE WHEN within_counts AND octet_length(body)<=40960 THEN body END AS handoff_json,
       CASE WHEN within_counts AND octet_length(body)<=40960 THEN encode(sha256(convert_to(body,'UTF8')),'hex') END AS handoff_sha256,
       octet_length(body) AS bytes
FROM bundle;
COMMIT;
