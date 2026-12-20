"""Offline regressions for dashboard team logos, with no app/DB startup."""
import ast
import re
import unittest
from pathlib import Path
from unittest.mock import Mock

source = Path(__file__).with_name("app.py").read_text()
tree = ast.parse(source)
names = {"team_logo", "_team_key"}
nodes = [
    node for node in tree.body
    if (isinstance(node, ast.FunctionDef) and node.name in names)
    or (isinstance(node, ast.Assign) and any(
        isinstance(target, ast.Name) and target.id == "TEAM_LOGOS"
        for target in node.targets
    ))
]
assert len(nodes) == 3
ns = {"re": re}
exec(compile(ast.Module(body=nodes, type_ignores=[]), "app.py", "exec"), ns)

MSU = "https://a.espncdn.com/i/teamlogos/ncaa/500/127.png"


class TestDashboardTeamLogos(unittest.TestCase):
    def setUp(self):
        self.directory = Mock(return_value={})
        ns["espn_team_logos"] = self.directory
        self.logo = ns["team_logo"]

    def test_actual_publisher_name_and_known_aliases(self):
        for sport in ("College Basketball", "College Football"):
            for team in ("Michigan St Spartans", "Michigan State Spartans",
                         "Michigan State", "Michigan St.", "MICHIGAN ST. SPARTANS"):
                with self.subTest(sport=sport, team=team):
                    self.assertEqual(self.logo(sport, team), MSU)
        self.directory.assert_not_called()

    def test_unavailable_directory_does_not_affect_msu(self):
        self.directory.side_effect = AssertionError("directory must not be called")
        self.assertEqual(self.logo("College Basketball", "Michigan St Spartans"), MSU)

    def test_no_michigan_or_other_state_collision(self):
        self.assertEqual(self.logo("College Basketball", "Michigan Wolverines"), "")
        self.assertEqual(self.logo("College Basketball", "Mississippi State Bulldogs"), "")
        self.assertEqual(self.logo("College Basketball", "Michigan State Unknown"), "")

    def test_existing_college_directory_lookup(self):
        url = "https://a.espncdn.com/i/teamlogos/ncaa/500/130.png"
        self.directory.return_value = {"michiganwolverines": url}
        self.assertEqual(self.logo("College Basketball", "Michigan Wolverines"), url)

    def test_existing_virginia_fallback(self):
        self.assertEqual(self.logo("College Basketball", "Virginia Cavaliers"),
                         "https://a.espncdn.com/i/teamlogos/ncaa/500/258.png")

    def test_professional_logo_unchanged(self):
        self.assertEqual(self.logo("NBA", "Chicago Bulls"),
                         "https://a.espncdn.com/i/teamlogos/nba/500/chi.png")
        self.assertEqual(self.logo("NBA", "Michigan St Spartans"), "")
        self.directory.assert_not_called()


if __name__ == "__main__":
    unittest.main()
