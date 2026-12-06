"""Offline cutover regression tests: no production imports, credentials or IO."""
import ast
import copy
import datetime as dt
import unittest
from pathlib import Path
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import propline_cutover as c
import propline_odds as odds
import propline_shadow as shadow
from test_propline_production import inputs, NOW, context

SOURCE=Path(__file__).with_name('daily_top5.py').read_text()
tree=ast.parse(SOURCE)
ns=dict(datetime=dt.datetime,timedelta=dt.timedelta,PT=ZoneInfo('America/Los_Angeles'))
exec(compile(ast.Module(body=[n for n in tree.body if isinstance(n,ast.FunctionDef)
    and n.name in ('optional_quote_current','upcoming_at_publication')],type_ignores=[]),'publisher','exec'),ns)


class TestAtomicCutover(unittest.TestCase):
    def make(self):
        primary,board,version,_=inputs()
        env,_=context()
        handoff=c.build_handoff([(primary[0],board[0],version,.6,NOW)],env,NOW)
        self.assertIsNotNone(handoff)
        self.assertEqual(len(handoff.predictions),2)
        self.assertEqual(len(handoff.board),1)
        fallback=Mock();fallback.run=shadow.Run('scheduled:123',approved=True,first_scheduled=True)
        return primary,version,handoff,fallback

    def test_delta_preserves_primary_and_tracks_exact_slot(self):
        primary,version,handoff,fallback=self.make()
        original=copy.deepcopy(primary)
        e=primary[0]
        delta=[dict(id=e['id'],new_event=False,home_team=e['home_team'],away_team=e['away_team'],
            commence_time=e['commence_time'],bookmakers=[dict(key='draftkings',markets=[
                dict(key='h2h',source='propline',outcomes=[])])])]
        fallback.nhl_delta.return_value=delta
        merged,slots=c.merge_nhl(primary,version,handoff,fallback,NOW)
        self.assertEqual(slots,{(e['id'],'draftkings','h2h')})
        self.assertEqual(primary,original)
        self.assertEqual(merged[0]['bookmakers'][0]['markets'][0]['source'],'propline')
        self.assertEqual(c.merge_nhl(primary,version,handoff,fallback,NOW+dt.timedelta(hours=2)),(primary,set()))
        fallback.nhl_delta.assert_called_once()

    def test_duplicate_handoff_and_wrong_run_refuse(self):
        primary,version,handoff,fallback=self.make()
        env,_=context()
        rows=[(primary[0],handoff.board[0],version,.6,NOW)]*2
        self.assertIsNone(c.build_handoff(rows,env,NOW))
        fallback.run=shadow.Run('scheduled:other')
        self.assertEqual(c.merge_nhl(primary,version,handoff,fallback,NOW),(primary,set()))
        fallback.nhl_delta.assert_not_called()

    def test_college_primary_wins(self):
        f=Mock()
        f.college_reports.return_value={'Home':[{'player':'A','status':'Out'},{'player':'B','status':'Out'}]}
        result=c.merge_college(f,'College Football',{}, {'Home':[{'player':'A','status':'Questionable'}]},'Home','Away',NOW)
        self.assertEqual(result['Home'],[{'player':'A','status':'Questionable'},{'player':'B','status':'Out'}])
        f.college_reports.assert_called_once()

    def test_missing_or_failed_evidence_primary_only(self):
        env,_=context()
        for start in (Mock(return_value=None),Mock(side_effect=RuntimeError('fixture'))):
            generate=Mock();publish=Mock()
            c.staged_run(generate=generate,publish=publish,start_optional=start,env=env)
            generate.assert_called_once()
            publish.assert_called_once_with(fallback=None,nhl_handoff=None)

    def test_quote_expires_before_final_insert(self):
        day=NOW.astimezone(odds.PT).date()
        base=dict(start=NOW+dt.timedelta(hours=1),odds_source='The Odds API')
        fresh=dict(base,odds_source='PropLine',quote_at=(NOW-dt.timedelta(minutes=12)).isoformat())
        stale=dict(base,odds_source='PropLine',quote_at=(NOW-dt.timedelta(minutes=14)).isoformat())
        self.assertEqual(ns['upcoming_at_publication']([base,fresh,stale],day,NOW),[base,fresh])

    def test_no_legacy_fetch_and_actual_source_attribution(self):
        self.assertNotIn('injury_extra.supplement_college',SOURCE)
        self.assertIn("Auto: {'PropLine' if c.get('odds_source') == 'PropLine' else 'The Odds API'}",SOURCE)
        self.assertIn("optional = (event_id, bookmaker.get('key'), mkey) in optional_slots",SOURCE)
