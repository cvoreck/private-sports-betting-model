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
