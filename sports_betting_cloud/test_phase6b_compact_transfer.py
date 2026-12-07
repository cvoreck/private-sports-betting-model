"""Disposable PostgreSQL equivalence test of actual grading query, no live credentials."""
import copy
import json
import os
import unittest
from datetime import timedelta
from test_phase6b_espn_final_fallback import espn_snapshot,due_ledger,FakeConnection
from test_phase6b_shadow_tracker import NOW
from phase6b_shadow_tracker import fetch_relevant_finals
from compact_history import parse_final

@unittest.skipUnless(os.environ.get('SEA_DISPOSABLE_PG')=='1','disposable CI only')
class CompactFinalTransfer(unittest.TestCase):
    def test_actual_sql_projection_equivalence_and_size(self):
        import psycopg
        from psycopg.rows import dict_row
        now=NOW+timedelta(days=3)
        mock=FakeConnection(snapshots=[espn_snapshot()])
        fetch_relevant_finals(mock,due_ledger(),now)
        query,args=mock.queries[1]
        with psycopg.connect('host=127.0.0.1 port=5432 dbname=sea_fixture user=postgres password=fixture_only connect_timeout=5',row_factory=dict_row) as db:
            db.execute('CREATE TEMP TABLE historical_snapshots (id bigint, event_id text, payload jsonb, collected_at timestamptz, source text, category text, sport text, item_key text)')
            cases=[]
            raw=espn_snapshot()['payload']
            raw['unrelated']= 'z'*30000
            raw['competitions'][0]['unrelated']= 'a'*30000
            raw['competitions'][0]['competitors'][0]['unrelated']= 'b'*30000
            cases.append(raw)
            for change in ('missing_score','missing_team_id','null_id','empty_competitors','reverse','malformed_score','preseason'):
                p=copy.deepcopy(raw);c=p['competitions'][0]['competitors']
                if change=='missing_score':c[0].pop('score')
                elif change=='missing_team_id':c[0]['team'].pop('id')
                elif change=='null_id':c[0]['team']['id']=None
                elif change=='empty_competitors':p['competitions'][0]['competitors']=[]
                elif change=='reverse':c.reverse()
                elif change=='malformed_score':c[0]['score']='unknown'
                else:p['season']['type']=1
                cases.append(p)
            for i,p in enumerate(cases):
                db.execute("INSERT INTO historical_snapshots VALUES(%s,%s,%s::jsonb,%s,'espn','game',%s,%s)",
                    (i,str(i),json.dumps(p),NOW+timedelta(days=1),args[0],args[1][0]))
            rows=db.execute(query,args).fetchall()
            self.assertEqual(len(rows),len(cases))
            for row in rows:
                original=cases[int(row['event_id'])]
                self.assertEqual(parse_final(original,args[0],row['event_id'],row['collected_at']),
                                 parse_final(row['payload'],args[0],row['event_id'],row['collected_at']))
                self.assertLess(len(json.dumps(row['payload'])),len(json.dumps(original))/10)
            print('SEA_FINAL_TRANSFER_FIXTURE '+json.dumps({'cases':len(cases),'original_json_bytes':sum(len(json.dumps(x)) for x in cases),'projected_json_bytes':sum(len(json.dumps(x['payload'])) for x in rows)}))

    def test_duplicate_snapshot_projection_and_plan(self):
        import hashlib
        import time
        import psycopg
        from psycopg.rows import dict_row
        now=NOW+timedelta(days=3)
        mock=FakeConnection(snapshots=[espn_snapshot()])
        fetch_relevant_finals(mock,due_ledger(),now)
        query,args=mock.queries[1]
        original="""SELECT DISTINCT ON (event_id) event_id,payload,collected_at
            FROM historical_snapshots WHERE source='espn' AND category='game' AND sport=%s
              AND item_key=ANY(%s) AND payload #>> '{status,type,completed}'='true'
              AND collected_at<=%s ORDER BY event_id,collected_at DESC,id DESC"""
        with psycopg.connect('host=127.0.0.1 port=5432 dbname=sea_fixture user=postgres password=fixture_only connect_timeout=5',row_factory=dict_row) as db:
            db.execute('CREATE TEMP TABLE historical_snapshots (id bigint PRIMARY KEY,event_id text,payload jsonb,collected_at timestamptz,source text,category text,sport text,item_key text)')
            db.execute('CREATE INDEX fixture_lookup ON historical_snapshots(sport,event_id,category,collected_at DESC)')
            db.execute('CREATE UNIQUE INDEX fixture_source ON historical_snapshots(source,sport,event_id,category,item_key,collected_at)')
            # 329 events with four distinct observation versions; deterministic
            # pseudorandom payloads to exercise actual TOAST instead of repetition.
            records=[]
            for i in range(329):
                p=espn_snapshot()['payload']
                p['unrelated']=''.join(hashlib.sha256(f'{i}:{j}'.encode()).hexdigest() for j in range(256))
                for version in range(4):
                    q=copy.deepcopy(p)
                    q['competitions'][0]['competitors'][0]['score']=str(100+version)
                    # Latest observation is nonfinal; latest FINAL is version 2.
                    q['status']['type']['completed']=version!=3
                    records.append((i*4+version,str(i),json.dumps(q),NOW+timedelta(days=1,minutes=version),'espn','game',args[0],args[1][0]))
            with db.cursor() as cur:
                cur.executemany('INSERT INTO historical_snapshots VALUES(%s,%s,%s::jsonb,%s,%s,%s,%s,%s)',records)
            db.execute('ANALYZE historical_snapshots')
            expected=db.execute(original,args).fetchall()
            projected=db.execute(query,args).fetchall()
            self.assertEqual(len(expected),329)
            self.assertEqual(len(projected),329)
            for a,b in zip(expected,projected):
                self.assertEqual(a['event_id'],b['event_id'])
                self.assertEqual(a['collected_at'],b['collected_at'])
                self.assertEqual(parse_final(a['payload'],args[0],a['event_id'],a['collected_at']),
                                 parse_final(b['payload'],args[0],b['event_id'],b['collected_at']))
                self.assertEqual(b['payload']['competitions'][0]['competitors'][0]['score'],'102')
            old_bytes=sum(len(json.dumps(r['payload'])) for r in expected)
            new_bytes=sum(len(json.dumps(r['payload'])) for r in projected)
            self.assertLess(new_bytes,old_bytes/10)
            plans=[]
            for sql in (original,query):
                samples=[]
                for _ in range(3):
                    plan=db.execute('EXPLAIN (ANALYZE,BUFFERS,FORMAT JSON) '+sql,args).fetchone()['QUERY PLAN'][0]
                    samples.append(plan['Execution Time'])
                plans.append(dict(ms=sorted(samples)[1],plan=plan['Plan']))
            def nodes(p):
                yield p
                for x in p.get('Plans',[]):yield from nodes(x)
            projected_nodes=list(nodes(plans[1]['plan']))
            unique=[n for n in projected_nodes if n['Node Type']=='Unique']
            self.assertEqual(len(unique),1)
            self.assertEqual(unique[0]['Actual Rows'],329)
            print('SEA_COMPACT_PLAN '+json.dumps(dict(events=329,observations=1316,
                original_json_bytes=old_bytes,projected_json_bytes=new_bytes,
                original_median_ms=plans[0]['ms'],projected_median_ms=plans[1]['ms'],
                original_temp_blocks=plans[0]['plan'].get('Temp Written Blocks',0),
                projected_temp_blocks=plans[1]['plan'].get('Temp Written Blocks',0),
                projected_root=plans[1]['plan']['Node Type'],
                projected_unique_rows=unique[0]['Actual Rows']),sort_keys=True))
