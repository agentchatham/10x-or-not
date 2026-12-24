"""identities.py: saying that several accounts are one person, and what that does to the count of people."""

import os
import subprocess
import sys
import unittest

import helpers
from helpers import at, lines, quiet

import identities  # noqa: E402  (helpers puts tools/ on the path)
import score  # noqa: E402


class Identities(helpers.Case):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        folder = cls.class_tmp.name
        history = helpers.History(os.path.join(folder, "repo"))
        cls.template = os.path.join(folder, "data")
        work = ["Ana", "Ana", "Ana", "Ana Work", "Ana Work", "Bora", "ana-laptop"]
        for index, name in enumerate(work):
            history.commit("change %d" % index, {"f%d.py" % index: lines("x", 3)}, name=name, date=at(index))
        history.build()
        helpers.collect(cls.template, history.path)

    def setUp(self):
        super().setUp()
        self.data = helpers.copy_data(self.template, self.tmp)

    def run_tool(self, *args):
        return quiet(identities.main, [args[0], "--data", self.data] + list(args[1:]))

    def people(self):
        code, out = quiet(score.main, ["--data", self.data])
        self.assertEqual(code, 0)
        return out["totals"]["people"]

    def test_list_shows_every_identity_most_active_first(self):
        code, out = self.run_tool("list")
        self.assertEqual((code, out["ok"], out["merged"]), (0, True, {}))
        self.assertEqual(out["identities"][:2], ["Ana", "Ana Work"])
        self.assertEqual(sorted(out["identities"]), ["Ana", "Ana Work", "Bora", "ana-laptop"])

    def test_merged_accounts_count_as_one_person_once_scores_are_computed_again(self):
        self.assertEqual(self.people(), 4)
        code, out = self.run_tool("merge", "Ana", "Ana Work", "ana-laptop")
        self.assertEqual((code, out["ok"]), (0, True))
        self.assertEqual(out["merged"], {"Ana Work": "Ana", "ana-laptop": "Ana"})
        self.assertEqual(self.people(), 2)
        # Nothing is rewritten in what was collected.
        self.assertEqual(sorted(out["identities"]), ["Ana", "Ana Work", "Bora", "ana-laptop"])
        self.assertEqual(helpers.rows(self.data, "SELECT COUNT(DISTINCT author) FROM units"), [(4,)])

    def test_the_merged_person_has_the_changes_of_all_their_accounts(self):
        self.run_tool("merge", "Ana", "Ana Work", "ana-laptop")
        weights = dict(helpers.common.load_weights(), min_units_person=6)
        path = helpers.dump(os.path.join(self.tmp, "weights.json"), weights)
        quiet(score.main, ["--data", self.data, "--weights", path])
        people = helpers.load(os.path.join(self.data, "results.json"))["people"]
        self.assertEqual([(p["person"], p["units"]) for p in people], [("Ana", 6)])

    def test_an_unknown_name_is_refused_and_changes_nothing(self):
        code, out = self.run_tool("merge", "Ana", "Anna", "Bora")
        self.assertEqual((code, out), (1, {"ok": False, "error": "no such identity: Anna"}))
        self.assertEqual(self.run_tool("list")[1]["merged"], {})
        self.assertEqual(self.people(), 4)

    def test_merging_in_steps_lands_everyone_on_the_last_name_kept(self):
        self.run_tool("merge", "Ana Work", "ana-laptop")       # laptop -> Ana Work
        code, out = self.run_tool("merge", "Ana", "Ana Work")  # Ana Work -> Ana, and the laptop with it
        self.assertEqual(out["merged"], {"ana-laptop": "Ana", "Ana Work": "Ana"})
        self.assertEqual(self.people(), 2)

    def test_merging_into_an_account_that_was_itself_merged_follows_it(self):
        self.run_tool("merge", "Ana", "Ana Work")                     # Ana Work -> Ana
        code, out = self.run_tool("merge", "Ana Work", "ana-laptop")  # laptop -> Ana Work, which is Ana
        self.assertEqual(out["merged"], {"Ana Work": "Ana", "ana-laptop": "Ana"})
        self.assertEqual(self.people(), 2)

    def test_clear_makes_everyone_separate_again(self):
        self.run_tool("merge", "Ana", "Ana Work")
        self.assertEqual(self.people(), 3)
        code, out = self.run_tool("clear")
        self.assertEqual((code, out["merged"]), (0, {}))
        self.assertEqual(self.people(), 4)

    def test_changing_which_name_is_kept_does_not_hang(self):
        self.run_tool("merge", "Ana", "Bora")
        tool = os.path.join(helpers.TOOLS, "identities.py")
        done = subprocess.run([sys.executable, tool, "merge", "--data", self.data, "Bora", "Ana"],
                              capture_output=True, timeout=3)
        self.assertEqual(done.returncode, 0)
        self.assertEqual(self.run_tool("list")[1]["merged"], {"Ana": "Bora"})


class AnAccountThatIsAnAgent(helpers.Case):
    """A team runs its coding agent under an ordinary account. Told so, the tool treats it as an app account."""

    def setUp(self):
        super().setUp()
        history = helpers.History(os.path.join(self.tmp, "repo"))
        who = ["Ana", "robo", "robo", "Ana"]
        for index, name in enumerate(who):
            history.commit("change %d" % index, {"f%d.py" % index: lines("x", 3)}, name=name, date=at(index))
        shas = history.build()
        self.repo, self.data = history.path, os.path.join(self.tmp, "data")
        prs = [helpers.pull_request(index + 1, sha, "change %d" % index, author=who[index].lower(),
                                    created=at(index, 8), merged=at(index, 10))
               for index, sha in enumerate(shas)]
        self.assertEqual(helpers.collect_prs(self.data, prs)[0], 0)
        self.assertEqual(helpers.collect(self.data, self.repo)[0], 0)

    def scored(self):
        code, out = quiet(score.main, ["--data", self.data])
        self.assertEqual(code, 0)
        return helpers.load(os.path.join(self.data, "results.json"))

    def test_its_pull_requests_carry_a_trace_and_it_is_not_a_person(self):
        before = self.scored()
        self.assertEqual(before["totals"]["people"], 2)
        self.assertEqual(before["totals"]["agent_share"], 0.0)
        code, out = quiet(identities.main, ["agent", "--data", self.data, "robo"])
        self.assertEqual((code, out["agent_accounts"], out["pull_requests_marked"]), (0, ["robo"], 2))
        after = self.scored()
        self.assertEqual(after["totals"]["people"], 1)
        self.assertEqual(after["totals"]["agent_share"], 0.5)
        self.assertEqual(after["totals"]["units"], before["totals"]["units"])
        # Collecting the history again keeps what the user said.
        self.assertEqual(helpers.collect(self.data, self.repo)[0], 0)
        self.assertEqual(self.scored()["totals"]["agent_share"], 0.5)

    def test_an_account_that_opened_nothing_is_refused(self):
        code, out = quiet(identities.main, ["agent", "--data", self.data, "nobody"])
        self.assertEqual((code, out["ok"]), (1, False))


if __name__ == "__main__":
    unittest.main()
