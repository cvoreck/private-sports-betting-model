import copy
import datetime as dt
import unittest
import phase7_moneyline_research as m
from test_phase6c_readonly_audit import item,ledger,rehash

def record(sport,i):
    t=dt.datetime(2026,1,1,tzinfo=dt.timezone.utc)+dt.timedelta(days=i)
    f=dict(sport=sport,event_id=str(i),market='h2h',scope='all_eligible_shadow',
           model_version='fixture',home_team='A',away_team='B',bookmaker='fixture',
           event_start=(t+dt.timedelta(hours=2)).isoformat(),quote_at=t.isoformat(),
           frozen_at=t.isoformat(),prediction_at=t.isoformat(),
           training_cutoff=(t-dt.timedelta(days=1)).isoformat(),raw_home_probability=.55,
           home_odds=-110,away_odds=-110)
    g=dict(sport=sport,event_id=str(i),known_at=(t+dt.timedelta(days=2)).isoformat(),
           home_score=2 if i%2 else 1,away_score=1 if i%2 else 2)
    return dict(forecast=f,grade=g,forecast_sha256=m.audit.sha256_json(f),grade_sha256=m.audit.sha256_json(g))

class MoneylineResearch(unittest.TestCase):
    def test_all_sports_fixture_and_fixed_holdout(self):
        rows=[record(s,i) for s in m.SPORTS for i in range(150)]
        result=m.paired_moneyline(rows)
        self.assertEqual(len(result),6)
        self.assertTrue(all(r['status']=='historical_holdout_only' and r['train']==88 and r['holdout']==60 for r in result))
        for r in rows:
            if int(r['forecast']['event_id'])>=90:
                g=r['grade'];g['home_score']=3;g['away_score']=1
                r['grade_sha256']=m.audit.sha256_json(g)
        changed=m.paired_moneyline(rows)
        self.assertEqual([(r['weight'],r['offset']) for r in result],[(r['weight'],r['offset']) for r in changed])
    def test_no_paired_data_no_fit(self):
        self.assertEqual(m.paired_moneyline([]),[])
        self.assertEqual(m.paired_moneyline([record(m.SPORTS[0],1)])[0]['status'],'insufficient_paired_sample')
    def test_bad_input_refused(self):
        r=record(m.SPORTS[0],1)
        with self.assertRaises(ValueError):m.paired_moneyline([r,r])
        for field,value in [('market','spreads'),('scope','published_only'),('raw_home_probability',1.0),
                            ('quote_at','2027-01-01T00:00:00Z'),('home_odds',-50)]:
            bad=copy.deepcopy(r);bad['forecast'][field]=value
            bad['forecast_sha256']=m.audit.sha256_json(bad['forecast'])
            with self.assertRaises(ValueError):m.paired_moneyline([bad])
    def test_unknown_outcome_availability_not_training(self):
        rows=[record(m.SPORTS[0],i) for i in range(150)]
        for r in rows[:20]:
            r['grade']['known_at']='2026-07-01T00:00:00Z'
            r['grade_sha256']=m.audit.sha256_json(r['grade'])
        self.assertEqual(m.paired_moneyline(rows)[0]['status'],'insufficient_paired_sample')
    def test_score_only_never_uses_cover_probability(self):
        r=item()
        l=ledger(r)
        rows=m.descriptive(l)
        self.assertEqual(len(rows),6)
        self.assertEqual(sum(x['unique_nontie_games'] for x in rows),1)
        self.assertTrue(all(x['paired_moneyline_records']==0 for x in rows))

    def test_capture_delta_no_new_and_no_performance(self):
        old=ledger(item())
        new=copy.deepcopy(old)
        report=m.capture_delta(old,new)
        self.assertEqual((report['new_forecasts'],report['new_grades']), (0,0))
        self.assertFalse(report['performance_evaluated'])

    def test_capture_delta_refuses_removed_or_modified_frozen_rows(self):
        old=ledger(item())
        with self.assertRaises(ValueError):m.capture_delta(old,ledger())
        new=copy.deepcopy(old)
        r=new['forecasts'][0]
        r['first_recorded_at']=(m.audit.timestamp(r['first_recorded_at'])+dt.timedelta(minutes=1)).isoformat()
        with self.assertRaises(ValueError):m.capture_delta(old,new)
        new=copy.deepcopy(old)
        r=new['forecasts'][0]
        r['grade']=None;r['grade_sha256']=None
        with self.assertRaises(ValueError):m.capture_delta(old,new)

    def test_capture_delta_new_grade_only(self):
        old=ledger(item(grade_present=False))
        old['updated_at']=(m.audit.timestamp(old['updated_at'])-dt.timedelta(hours=1)).isoformat()
        new=ledger(item())
        report=m.capture_delta(old,new)
        self.assertEqual((report['new_forecasts'],report['new_grades'],report['pending']),(0,1,0))

    def test_capture_delta_rejects_backfilled_capture(self):
        old=ledger(item())
        new=ledger(item(),item(eid='2'))
        with self.assertRaises(ValueError):m.capture_delta(old,new)

def capture_fixture(sport='icehockey_nhl'):
    row=record(sport,1)
    f=dict(row['forecast'])
    del f['quote_at'];del f['frozen_at']
    f.update(espn_event_id='espn-1',training_receipt_sha256='a'*64,eligibility_receipt_sha256='b'*64)
    stamp=f['prediction_at']
    market=dict(key='h2h',last_update=stamp,outcomes=[dict(name='A',price=-110),dict(name='B',price=-110)])
    events=[dict(id=f['event_id'],home_team='A',away_team='B',commence_time=f['event_start'],
                 bookmakers=[dict(key='fixture',last_update=stamp,markets=[market])])]
    cache=dict(sport=sport,collected_at=stamp,source_receipt_sha256='c'*64,events=events,events_sha256=m.audit.sha256_json(events))
    final=dict(sport=sport,espn_event_id='espn-1',home_team='A',away_team='B',completed=True,season_type=2,
               played_at=f['event_start'],known_at=row['grade']['known_at'],home_score=2,away_score=1,source_receipt_sha256='d'*64)
    return f,cache,stamp,final

class CompactProvenanceTests(unittest.TestCase):
    def capture(self,f,c,t):
        c['events_sha256']=m.audit.sha256_json(c['events'])
        return m.compact_capture(f,c,captured_at=t)

    def test_all_sports_compact_pair_and_gate(self):
        import json
        for sport in m.SPORTS:
            f,c,t,g=capture_fixture(sport)
            cap=self.capture(f,c,t)
            self.assertLessEqual(len(json.dumps(cap,sort_keys=True,separators=(',',':')).encode()),2048)
            self.assertEqual(cap['forecast']['quote_at'],t)
            paired=m.pair_completed(cap,g)
            self.assertEqual(m.paired_moneyline([paired])[0]['status'],'insufficient_paired_sample')

    def test_exact_odds_and_team_orientation(self):
        for field,value in [('home_odds',-115),('home_team','B'),('away_team','C'),('bookmaker','other')]:
            f,c,t,g=capture_fixture()
            f[field]=value
            with self.assertRaises(ValueError):self.capture(f,c,t)

    def test_duplicate_event_book_and_market(self):
        for level in ('events','books','markets'):
            f,c,t,g=capture_fixture()
            seq=c['events'] if level=='events' else c['events'][0]['bookmakers'] if level=='books' else c['events'][0]['bookmakers'][0]['markets']
            seq.append(copy.deepcopy(seq[0]))
            with self.assertRaises(ValueError):self.capture(f,c,t)

    def test_quote_time_precedence_and_freshness(self):
        f,c,t,g=capture_fixture()
        b=c['events'][0]['bookmakers'][0]; market=b['markets'][0]
        del market['last_update']
        self.assertEqual(self.capture(f,c,t)['forecast']['quote_at'],t)
        for quote in ('2025-12-30T00:00:00Z','2026-01-03T00:00:00Z',None):
            market['last_update']=quote
            with self.assertRaises(ValueError):self.capture(f,c,t)

    def test_cache_hash_and_receipts(self):
        f,c,t,g=capture_fixture()
        c['events_sha256']='0'*64
        with self.assertRaises(ValueError):m.compact_capture(f,c,captured_at=t)
        f['training_receipt_sha256']=''
        with self.assertRaises(ValueError):self.capture(f,c,t)

    def test_no_backdating_or_late_capture(self):
        f,c,t,g=capture_fixture()
        for stamp in ('2026-01-01T00:00:00Z',f['event_start']):
            with self.assertRaises(ValueError):self.capture(f,c,stamp)

    def test_final_identity_time_and_ties(self):
        f,c,t,g=capture_fixture();cap=self.capture(f,c,t)
        for field,value in [('espn_event_id','other'),('home_team','B'),('completed',False),('season_type',1),
                            ('known_at',f['event_start']),('home_score',1),('away_score',-1)]:
            bad=dict(g,**{field:value})
            with self.assertRaises(ValueError):m.pair_completed(cap,bad)

    def test_append_only_and_physical_duplicate(self):
        f,c,t,g=capture_fixture();cap=self.capture(f,c,t)
        old={};saved=m.append_capture(old,cap)
        self.assertEqual(old,{})
        self.assertEqual(m.append_capture(saved,cap),saved)
        f['raw_home_probability']=.6
        with self.assertRaises(ValueError):m.append_capture(saved,self.capture(f,c,t))
        f['event_id']='different';c['events'][0]['id']='different'
        with self.assertRaises(ValueError):m.append_capture(saved,self.capture(f,c,t))

    def test_hash_tampering(self):
        f,c,t,g=capture_fixture();cap=self.capture(f,c,t)
        cap['forecast']['raw_home_probability']=.9
        with self.assertRaises(ValueError):m.pair_completed(cap,g)

    def test_caller_mutation_cannot_change_saved_copy(self):
        f,c,t,g=capture_fixture();cap=self.capture(f,c,t)
        saved=m.append_capture({},cap)
        paired=m.pair_completed(cap,g)
        cap['forecast']['raw_home_probability']=.99
        self.assertEqual(next(iter(saved.values()))['forecast']['raw_home_probability'],.55)
        self.assertEqual(paired['forecast']['raw_home_probability'],.55)


class DurableFixtureTests(unittest.TestCase):
    def signed(self,sport='icehockey_nhl'):
        f,c,t,g=capture_fixture(sport)
        keys={k:('synthetic-fixture-'+k).encode() for k in ('training','eligibility','odds','prediction')}
        training={k:f[k] for k in ('sport','model_version','training_cutoff')}
        eligibility={k:f[k] for k in ('sport','event_id','espn_event_id','home_team','away_team','event_start')}
        eligibility.update(regular_season=True,ap_top25_required=sport in ('americanfootball_ncaaf','basketball_ncaab'))
        odds={k:c[k] for k in ('sport','collected_at','events_sha256')}
        receipts={role:m.fixture_receipt(role,payload,keys[role]) for role,payload in [('training',training),('eligibility',eligibility),('odds',odds)]}
        f['training_receipt_sha256']=m.audit.sha256_json(receipts['training'])
        f['eligibility_receipt_sha256']=m.audit.sha256_json(receipts['eligibility'])
        c['source_receipt_sha256']=m.audit.sha256_json(receipts['odds'])
        receipts['prediction']=m.fixture_receipt('prediction',dict(forecast=f,captured_at=t,cache_receipt=c['source_receipt_sha256']),keys['prediction'])
        final_key=b'synthetic-final-only'
        final_receipt=m.fixture_receipt('final',{k:v for k,v in g.items() if k!='source_receipt_sha256'},final_key)
        g['source_receipt_sha256']=m.audit.sha256_json(final_receipt)
        return f,c,t,g,receipts,keys,final_receipt,final_key

    def paired(self,sport='icehockey_nhl'):
        f,c,t,g,r,k,fr,fk=self.signed(sport)
        cap=m.fixture_capture(f,c,t,r,k)
        return cap,m.fixture_grade(cap,g,fr,fk)

    def test_authenticated_receipts_fail_closed(self):
        for role in ('training','eligibility','odds','prediction'):
            f,c,t,g,r,k,fr,fk=self.signed()
            r[role]['signature']='0'*64
            with self.assertRaises(ValueError):m.fixture_capture(f,c,t,r,k)
        f,c,t,g,r,k,fr,fk=self.signed()
        f['raw_home_probability']=.75
        with self.assertRaises(ValueError):m.fixture_capture(f,c,t,r,k)

    def test_final_receipt_authentication(self):
        f,c,t,g,r,k,fr,fk=self.signed()
        cap=m.fixture_capture(f,c,t,r,k)
        g['home_score']=5
        with self.assertRaises(ValueError):m.fixture_grade(cap,g,fr,fk)

    def test_persistence_restart_replay_and_grade_lock(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'fixture.sqlite'
            cap,paired=self.paired()
            db=m.FixtureStore(p)
            self.assertTrue(db.save(cap))
            self.assertTrue(db.grade(paired))
            db.close()
            db=m.FixtureStore(p)
            self.assertFalse(db.save(cap))
            self.assertFalse(db.grade(paired))
            conflict=copy.deepcopy(paired)
            conflict['grade']['home_score']=5
            conflict['grade_sha256']=m.audit.sha256_json(conflict['grade'])
            with self.assertRaises(ValueError):db.grade(conflict)
            self.assertEqual(db.conn.execute('SELECT count(*) FROM grades').fetchone()[0],1)
            db.close()

    def test_sql_mutation_and_replace_refused(self):
        import sqlite3
        db=m.FixtureStore(':memory:')
        cap,paired=self.paired()
        db.save(cap);db.grade(paired)
        for sql in ('UPDATE forecasts SET body=body','DELETE FROM forecasts','UPDATE grades SET body=body','DELETE FROM grades',
                    'INSERT OR REPLACE INTO forecasts SELECT * FROM forecasts'):
            with self.assertRaises(sqlite3.IntegrityError):
                with db.conn:db.conn.execute(sql)
        db.close()

    def test_forecast_conflict_and_orphan_grade(self):
        db=m.FixtureStore(':memory:')
        cap,paired=self.paired()
        with self.assertRaises(ValueError):db.grade(paired)
        db.save(cap)
        conflict=copy.deepcopy(cap)
        conflict['forecast']['raw_home_probability']=.7
        conflict['forecast_sha256']=m.audit.sha256_json(conflict['forecast'])
        with self.assertRaises(ValueError):db.save(conflict)
        db.close()

    def test_measure_serialization_and_storage(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'fixture.sqlite'
            db=m.FixtureStore(p)
            sizes=[]
            for sport in m.SPORTS:
                cap,paired=self.paired(sport)
                self.assertTrue(db.save(cap));self.assertTrue(db.grade(paired))
                forecast=len(m.canonical_bytes(cap))
                grade=len(m.canonical_bytes(dict(grade=paired['grade'],grade_sha256=paired['grade_sha256'])))
                self.assertLessEqual(forecast,2048);self.assertLessEqual(grade,1024)
                sizes.append(dict(sport=sport,forecast_bytes=forecast,grade_bytes=grade))
            db.close()
            import json
            print('SEA_FIXTURE_SIZE '+json.dumps(dict(records=sizes,sqlite_bytes=p.stat().st_size,
                  forecast_count=6,grade_count=6),sort_keys=True))
