"""score.py: the numbers the report rests on, from small histories where the right answer is known."""

import os
import unittest

import helpers
from helpers import at, comment, day, lines, pull_request, quiet, review, rows, thread, unit

import classify  # noqa: E402  (helpers puts tools/ on the path)
import common  # noqa: E402
import events  # noqa: E402
import score  # noqa: E402


def results_of(data, *extra):
    code, printed = quiet(score.main, ["--data", data] + list(extra))
    assert code == 0, printed
    return helpers.load(os.path.join(data, "results.json"))


def model_of(test, data, weights=None):
    db = common.open_db(data)
    test.addCleanup(db.close)
    return score.Model(db, weights or common.load_weights())


class NothingCollected(helpers.Case):
    def test_scoring_before_collecting_says_what_to_run(self):
        code, out = quiet(score.main, ["--data", os.path.join(self.tmp, "data")])
        self.assertEqual((code, out), (1, {"ok": False, "error": "nothing collected yet; run collect_git.py first"}))


class FeaturesThatNeededAFix(helpers.Case):
    """Eight old features, four of them touched by a later fix in four different ways; four new features."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        folder = cls.class_tmp.name
        history = helpers.History(os.path.join(folder, "repo"))
        cls.data = os.path.join(folder, "data")
        kinds = {}

        def add(title, kind, path, content, when, name="Ana"):
            history.commit(title, {path: content}, name=name, date=at(when))
            kinds[title] = kind

        def touched(prefix):
            return lines("repaired", 2) + lines(prefix)[2:]

        for n in range(1, 9):
            add("feature %d" % n, "feature", "f%d.py" % n, lines("f%d" % n), n - 1)
        add("fix 1", "fix", "f1.py", touched("f1"), 19, "Bora")       # 19 days after feature 1
        add("fix 3", "fix", "f3.py", touched("f3"), 24, "Bora")       # passes through feature 3's lines
        add("fix 4", "fix", "f4.py", touched("f4"), 25, "Bora")       # a guess at what it repairs
        add("fix 2", "fix", "f2.py", touched("f2"), 74, "Bora")       # 73 days after feature 2
        for n in range(1, 5):
            add("new feature %d" % n, "feature", "g%d.py" % n, lines("g%d" % n), 151 + n)
        add("fix of new feature 1", "fix", "g1.py", touched("g1"), 157, "Bora")   # 5 days after it
        add("housekeeping", "chore", "notes.py", lines("n"), 171)
        history.build()
        helpers.collect(cls.data, history.path)
        ids = cls.ids = helpers.unit_ids(cls.data)
        helpers.answer(cls.data, folder, [unit(ids[t], k) for t, k in kinds.items()])
        helpers.answer(cls.data, folder, [
            unit(ids["fix 1"], "fix", repairs=[ids["feature 1"]]),
            unit(ids["fix 2"], "fix", repairs=[ids["feature 2"]]),
            unit(ids["fix 3"], "fix", repairs=[]),
            unit(ids["fix 4"], "fix", repairs=[{"id": ids["feature 4"], "confidence": 0.3}]),
            unit(ids["fix of new feature 1"], "fix", repairs=[ids["new feature 1"]]),
        ], depth="diff")
        cls.results = results_of(cls.data)

    def test_the_history_was_read_as_intended(self):
        self.assertEqual((self.results["first"], self.results["last"]), ("2024-01-01", "2024-06-20"))
        totals = self.results["totals"]
        self.assertEqual((totals["units"], totals["features"], totals["fixes"], totals["net"], totals["people"]),
                         (18, 12, 5, 7, 2))
        self.assertEqual(totals["fixes_per_feature"], 0.42)
        self.assertEqual(self.results["by_type"], {"feature": 12, "fix": 5, "chore": 1})
        # Every fix replaced two lines of the feature it touched, named or not.
        self.assertEqual(rows(self.data, "SELECT COUNT(*), SUM(lines) FROM edges"), [(5, 10)])

    def test_share_of_features_that_needed_a_fix_within_each_window(self):
        rates = self.results["totals"]["fix_rate"]
        # Thirty days: only the eight old features have been watched that long, and one of them
        # (feature 1) had a fix traced to it by then. The four new ones are not known yet: counted
        # as clean they would make it 1 of 12, and the one already fixed would make it 2 of 12.
        self.assertEqual(rates["30"], {"rate": 0.125, "features": 8})
        # Ninety days: the fix of feature 2 arrived on day 73.
        self.assertEqual(rates["90"], {"rate": 0.25, "features": 8})
        # The history is 171 days long: nothing has been watched for 180 days, so nothing is known.
        self.assertEqual(rates["180"], {"rate": None, "features": 0})
        self.assertEqual(rates["365"], {"rate": None, "features": 0})

    def test_a_fix_counts_against_a_change_only_when_a_repairs_link_names_it(self):
        model = model_of(self, self.data)
        delays = {title: model.units[self.ids[title]]["fix_delays"] for title in self.ids}
        self.assertEqual(delays["feature 1"], [19])
        self.assertEqual(delays["feature 2"], [73])
        self.assertEqual(delays["feature 3"], [])   # its lines were replaced by a fix that names nobody
        self.assertEqual(delays["feature 4"], [])   # named with too little confidence to count
        self.assertEqual(delays["new feature 1"], [5])
        self.assertEqual(sum(len(d) for d in delays.values()), 3)

    def test_outcome_score_follows_the_same_links(self):
        model = model_of(self, self.data)

        def outcome(title):
            return model.outcome(model.units[self.ids[title]])

        self.assertAlmostEqual(outcome("feature 1"), 1 - 0.4 * 2 / 10)       # a fix of 2 of its 10 lines
        self.assertAlmostEqual(outcome("new feature 1"), 1 - 1.0 * 2 / 10)   # within a week: a hotfix
        self.assertAlmostEqual(outcome("feature 3"), 1.0)
        self.assertAlmostEqual(outcome("feature 4"), 1.0)
        # Whoever repairs earns half of what the repair took off.
        self.assertAlmostEqual(model.units[self.ids["fix 1"]]["repair"], 0.5 * 0.08)
        self.assertAlmostEqual(model.units[self.ids["fix 3"]]["repair"], 0.0)

    def test_too_few_features_give_no_rate_instead_of_a_misleading_one(self):
        model = model_of(self, self.data)
        new = [u for u in model.units.values() if u["title"].startswith("new feature")]
        old = [u for u in model.units.values() if u["title"].startswith("feature")]
        self.assertEqual(model.fix_rate(old[:7], 30), (None, 7))
        self.assertEqual(model.fix_rate(old, 30), (0.125, 8))
        self.assertEqual(model.fix_rate(new, 30), (None, 0))

    def test_fixes_per_thousand_lines_per_month_charges_each_feature_for_the_days_it_was_watched(self):
        # Two fixes within thirty days (features 1 and new 1). Exposure: eight features of 10 lines
        # for a full thirty days, four for the 19, 18, 17 and 16 days they have existed.
        exposure = 8 * 0.010 * 1 + 0.010 * (19 + 18 + 17 + 16) / 30
        self.assertEqual(self.results["totals"]["density"]["30"], {"value": round(2 / exposure, 2), "features": 12})
        self.assertEqual(self.results["totals"]["density"]["30"]["value"], 19.35)

    def test_generations_follow_each_quarters_features_to_today(self):
        first, second = self.results["cohorts"]
        self.assertEqual((first["quarter"], first["features"], first["to_date"]), ("2024 Q1", 8, 0.25))
        self.assertEqual(first["first_fix"], [
            {"until_day": 30, "share": 0.125}, {"until_day": 90, "share": 0.125}, {"until_day": 180, "share": 0.0},
            {"until_day": 365, "share": 0.0}, {"until_day": None, "share": 0.0}])
        # The young quarter shows its one fix to date, but no rate: it has not been watched long enough.
        self.assertEqual((second["quarter"], second["features"], second["to_date"], second["age_days"]),
                         ("2024 Q2", 4, 0.25, 16))
        self.assertEqual(second["fix_rate"]["30"], {"rate": None, "features": 0})

    def test_what_the_fixes_of_each_quarter_repair(self):
        first, second = self.results["fix_targets"]
        self.assertEqual((first["quarter"], first["fixes"], first["with_a_named_target"], first["targets"]),
                         ("2024 Q1", 4, 2, 2))
        self.assertEqual(first["target_median_age_days"], 46.0)   # 19 and 73 days
        self.assertEqual(first["targets_from_the_same_quarter"], 2)
        self.assertEqual((second["quarter"], second["fixes"], second["targets"], second["target_median_age_days"]),
                         ("2024 Q2", 1, 1, 5))

    def test_fixes_that_name_nobody_are_reported_as_such(self):
        self.assertIn("2 of 5 fixes repair code older than the changes they touch, or it could not be told which "
                      "change introduced the fault. They count as fixes merged, and against no earlier change.",
                      self.results["findings"]["missing"])
        self.assertFalse(any("without reading their diff" in line for line in self.results["findings"]["missing"]))
        reliability = self.results["reliability"]
        self.assertEqual((reliability["fixes"], reliability["fixes_with_a_named_target"],
                          reliability["fixes_of_older_or_unknown_code"]), (5, 3, 2))

    def test_weeks_and_months_add_up_to_the_whole(self):
        for key in ("weekly", "monthly"):
            self.assertEqual(sum(row["units"] for row in self.results[key]), 18)
            self.assertEqual(sum(row["features"] for row in self.results[key]), 12)
            self.assertEqual(sum(row["fixes"] for row in self.results[key]), 5)
        self.assertEqual([row["month"] for row in self.results["monthly"]],
                         ["2024-01", "2024-02", "2024-03", "2024-04", "2024-05", "2024-06"])
        self.assertEqual(self.results["weekly"][0]["week"], "2024-01-01")
        # 16 new files of 10 lines, one of 10 lines of notes, and fixes that add what they remove.
        self.assertEqual(self.results["weekly"][-1]["project_lines"], 130)

    def test_a_person_with_enough_changes_is_listed_with_their_own_numbers(self):
        people = {p["person"]: p for p in self.results["people"]}
        self.assertEqual(list(people), ["Ana"])   # Bora has five changes: too few to say anything
        ana = people["Ana"]
        self.assertEqual((ana["units"], ana["features"], ana["fixes"], ana["lines_added"]), (13, 12, 0, 130))
        self.assertEqual(ana["fix_rate"]["30"], {"rate": 0.125, "features": 8})
        self.assertEqual((ana["first"], ana["last"]), ("2024-01-01", "2024-06-20"))


class AFixInsideAFeature(helpers.Case):
    # Doc mismatch: CLASSIFY.md says a change named in `repairs` "is counted as having needed a fix",
    def test_a_feature_with_a_fix_on_the_side_counts_against_the_change_it_names(self):
        history = helpers.History(os.path.join(self.tmp, "repo"))
        data = os.path.join(self.tmp, "data")
        history.commit("add parser", {"a.py": lines("a")}, date=at(0))
        history.commit("add options, and repair the parser", {"a.py": lines("repaired", 2) + lines("a")[2:] + lines("new")},
                       name="Bora", date=at(20))
        history.build()
        helpers.collect(data, history.path)
        ids = helpers.unit_ids(data)
        code, out = helpers.answer(data, self.tmp, [
            unit(ids["add parser"], "feature"),
            unit(ids["add options, and repair the parser"], {"feature": 0.6, "fix": 0.4}, repairs=[ids["add parser"]]),
        ], depth="diff")
        self.assertEqual(out["stored"], {"units": 2, "comments": 0, "repairs": 1})
        model = model_of(self, data)
        # The outcome score does count it ...
        self.assertAlmostEqual(model.outcome(model.units[ids["add parser"]]), 1 - 0.4 * 0.4 * 2 / 10)
        # ... but the headline number does not.
        self.assertEqual(model.units[ids["add parser"]]["fix_delays"], [20])


class BeforeAndAfterAnEvent(helpers.Case):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.repo, cls.data = helpers.comparison_history(cls.class_tmp.name)
        helpers.comparison_events(cls.data)
        cls.results = results_of(cls.data)
        cls.events = {e["title"]: e for e in cls.results["events"]}

    def test_the_two_sides_are_counted_over_ninety_days_each(self):
        comparison = self.events["Agents arrive"]["comparison"]
        self.assertEqual((comparison["before_days"], comparison["after_days"]), (90, 90))
        before, after = comparison["before"], comparison["after"]
        self.assertEqual((before["units"], before["features"], before["fixes"], before["people"]), (30, 12, 3, 2))
        self.assertEqual((after["units"], after["features"], after["fixes"], after["people"]), (32, 24, 8, 2))
        # 12 features by 2 people in 3 months; then 24.
        self.assertEqual((before["features_per_person_month"], after["features_per_person_month"]), (2.0, 4.0))
        self.assertEqual((before["net_per_month"], after["net_per_month"]), (3.0, 5.333))

    def test_throughput_and_quality_are_reported_as_two_numbers(self):
        comparison = self.events["Agents arrive"]["comparison"]
        self.assertEqual(comparison["throughput_x"], 2.0)
        self.assertEqual(comparison["features_x"], 2.0)
        self.assertEqual(comparison["units_x"], 1.07)
        self.assertEqual(comparison["net_x"], 1.78)   # (24 - 8) against (12 - 3)
        # Before: 3 of 12 features needed a fix within thirty days. After: 8 of the 16 that have
        # been watched for thirty days. The 8 newest are not known yet and are left out.
        self.assertEqual(comparison["before"]["fix_rate"]["30"], {"rate": 0.25, "features": 12})
        self.assertEqual(comparison["after"]["fix_rate"]["30"], {"rate": 0.5, "features": 16})
        self.assertEqual(comparison["after"]["fix_rate"]["90"], {"rate": None, "features": 0})
        self.assertEqual(comparison["fix_window"], 30)
        self.assertEqual(comparison["fix_rate_change"], 0.25)
        self.assertEqual(comparison["moved"], ["throughput", "net throughput", "fix rate"])
        self.assertTrue(comparison["visible"])
        self.assertEqual(comparison["sentence"],
                         "After this, features per person per month went from 2.0 to 4.0 (×2.0); the share of "
                         "features that needed a fix within 30 days went from 25% to 50%.")
        self.assertEqual(comparison["notes"], [
            "the features merged after this have not been watched for 365 days yet, so the comparison uses 30 days; "
            "the share that needs a fix will be higher over the longer window"])

    def test_events_within_three_weeks_are_compared_once_as_a_group(self):
        lead, member = self.events["Agents arrive"], self.events["Skill added"]
        self.assertEqual((lead["group"], member["group"]), (1, 1))
        self.assertEqual(lead["members"], [
            {"date": day(90), "title": "Agents arrive", "type": "ai_appeared", "evidence": "the user said so"},
            {"date": day(111), "title": "Skill added", "type": "skill", "evidence": None}])
        self.assertIsNone(member["comparison"])
        self.assertEqual(member["reason"], "compared together with the events around it, from %s" % day(90))
        self.assertNotIn("members", member)

    def test_an_event_more_than_three_weeks_later_starts_its_own_group(self):
        later = self.events["Model changed"]
        self.assertEqual(later["group"], 2)
        self.assertEqual([m["title"] for m in later["members"]], ["Model changed"])
        # Only the eight newest features lie after it: too few to say anything.
        self.assertEqual(later["comparison"]["reason"],
                         "not enough changes to compare (39 before, 8 after; at least 30 needed on each side)")
        self.assertIsNone(later["comparison"]["throughput_x"])
        self.assertFalse(later["comparison"]["visible"])
        self.assertNotIn("recovery", later)
        # The two groups are 43 days apart, within half a window: the report says they overlap.
        self.assertEqual(self.events["Agents arrive"]["overlaps"], ["Model changed"])
        self.assertEqual(later["overlaps"], ["Agents arrive"])

    def test_minor_and_uncertain_events_get_no_comparison(self):
        minor, unsure = self.events["CI added"], self.events["Maybe a new process"]
        self.assertIsNone(minor["comparison"])
        self.assertEqual(minor["reason"], "minor event: shown on the timeline only")
        self.assertIsNone(unsure["comparison"])
        self.assertEqual(unsure["reason"], "uncertain event: shown on the timeline, counted as neutral, not compared")
        self.assertNotIn("group", minor)
        self.assertNotIn("group", unsure)
        self.assertIn("5 events: 3 major, 1 minor, 1 uncertain.", self.results["findings"]["found"])

    def test_the_thirty_day_steps_after_the_event(self):
        lead = self.events["Agents arrive"]
        # Days 0-29: 8 of 16 features needed a fix. Then a month without features, then features too new to know.
        self.assertEqual(lead["fix_rate_steps"], {"window": 30, "points": [0.5, None, None]})
        throughput = lead["recovery"]["throughput"]
        # 8 features per person in the first thirty days against 2 a month before; nobody in the second.
        self.assertEqual(throughput["points"], [4.0, None, 2.0])
        self.assertEqual((throughput["status"], throughput["lowest"]), ("too early to say", 2.0))

    def test_people_with_enough_changes_on_both_sides_are_compared_on_their_own(self):
        people = {p["person"]: p for p in self.events["Agents arrive"]["people"]}
        self.assertEqual(sorted(people), ["Ana", "Bora"])
        self.assertEqual((people["Ana"]["units_before"], people["Ana"]["units_after"]), (15, 16))
        self.assertEqual(people["Ana"]["throughput_x"], 2.0)   # 6 features in three months, then 12

    def test_a_person_event_also_compares_everyone_else(self):
        data = helpers.copy_data(self.data, self.tmp)
        helpers.execute(data, "DELETE FROM events")
        quiet(events.main, ["add", "--data", data, "--date", day(helpers.EVENT_DAY), "--type", "person_left",
                            "--title", "Bora left", "--subject", "Bora"])
        event = results_of(data)["events"][0]
        # Without Bora: Ana alone, half of the changes on each side.
        self.assertEqual(event["others"]["reason"],
                         "not enough changes to compare (15 before, 16 after; at least 30 needed on each side)")
        self.assertEqual((event["others"]["before"]["people"], event["others"]["before"]["features"]), (1, 6))
        self.assertEqual(event["comparison"]["throughput_x"], 2.0)

    def test_an_event_with_too_little_history_before_it_says_so(self):
        data = helpers.copy_data(self.data, self.tmp)
        helpers.execute(data, "DELETE FROM events")
        quiet(events.main, ["add", "--data", data, "--date", day(88), "--type", "tool", "--title", "Two days early"])
        comparison = results_of(data)["events"][0]["comparison"]
        self.assertEqual((comparison["before_days"], comparison["after_days"]), (88, 90))
        self.assertIn("only 88 days of history before the event", comparison["notes"])
        # 12 features, 2 people, 88 days.
        self.assertEqual(comparison["before"]["features_per_person_month"], round(12 / 2 / (88 / 30), 3))


class RepairsAndWhoAnswersForThem(helpers.Case):
    """What a later change costs the change it repairs, and what it earns whoever repaired or warned."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        folder = cls.class_tmp.name
        history = helpers.History(os.path.join(folder, "repo"))
        cls.data = os.path.join(folder, "data")
        parser, report_py = lines("p"), lines("r")
        fixed = lines("fixed", 4) + parser[4:]
        plan = [
            ("Add parser", "ana", 0, {"parser.py": parser}),
            ("Fix parser", "bora", 20, {"parser.py": fixed}),                           # 4 of the parser's 10 lines
            ("Fix the fix", "cira", 40, {"parser.py": lines("again", 2) + fixed[2:]}),  # 2 of the fix's 4 lines
            ("Add cache", "ana", 50, {"cache.py": lines("c")}),
            ("Revert the cache", "bora", 80, {"cache.py": None}),
            ("Add report", "ana", 90, {"report.py": report_py}),
            ("Rewrite the report", "cira", 120, {"report.py": lines("rewritten", 5) + report_py[5:]}),
            ("Prepare the report for themes", "ana", 130,
             {"report.py": lines("rewritten", 5) + report_py[5:8] + lines("themes", 2)}),
        ]
        for number, (title, login, when, files) in enumerate(plan, 1):
            history.commit("%s (#%d)" % (title, number), files, name=login.title(), date=at(when))
        shas = history.build()
        prs = [pull_request(number, shas[number - 1], title, author=login, created=at(when - 2), merged=at(when))
               for number, (title, login, when, files) in enumerate(plan, 1)]
        # Two people approved the parser. A third warned about it on a line; nothing was changed.
        prs[0]["reviews"]["nodes"] = [review("bora", "APPROVED", at(-1, 12)), review("cira", "APPROVED", at(-1, 13)),
                                      review("ana", "COMMENTED", at(-1, 14), "note to self")]
        prs[0]["reviewThreads"]["nodes"] = [thread("parser.py", 2, [comment("dan", at(-1), "this breaks on empty input")])]
        helpers.collect_prs(cls.data, prs)
        helpers.collect(cls.data, history.path)
        ids = cls.ids = helpers.unit_ids(cls.data)
        kinds = {"Add parser": "feature", "Fix parser": "fix", "Fix the fix": "fix", "Add cache": "feature",
                 "Revert the cache": "revert", "Add report": "feature", "Rewrite the report": "corrective_rewrite",
                 "Prepare the report for themes": "evolutive_refactor"}
        repairs = {"Fix parser": "Add parser", "Fix the fix": "Fix parser", "Revert the cache": "Add cache",
                   "Rewrite the report": "Add report"}
        helpers.answer(cls.data, folder, [
            unit(ids[title], kind, repairs=[ids[repairs[title]]] if title in repairs else []) for title, kind in kinds.items()
        ], depth="diff")
        warning = rows(cls.data, "SELECT id FROM comments WHERE author='dan'")[0][0]
        helpers.answer(cls.data, folder, [{"id": warning, "severity": "bug", "confidence": 0.9}])

    def setUp(self):
        super().setUp()
        self.model = model_of(self, self.data)

    def unit(self, title):
        return self.model.units[self.ids[title]]

    def test_a_fix_costs_the_share_it_replaced_times_the_weight_of_a_fix(self):
        parser = self.unit("Add parser")
        self.assertAlmostEqual(self.model.outcome(parser, window=30), 1 - 0.4 * 4 / 10)
        self.assertEqual(parser["fix_delays"], [20])

    def test_a_fix_of_a_fix_costs_more_and_reaches_back_to_what_the_first_fix_repaired(self):
        self.assertAlmostEqual(self.model.outcome(self.unit("Fix parser")), 1 - 0.6 * 2 / 4)
        # Half of the first fix had to be fixed again: half of its penalty, at half rate, goes back to the parser.
        self.assertAlmostEqual(self.model.outcome(self.unit("Add parser")), 1 - 0.16 - 0.5 * 0.5 * 0.16)
        # And the first fix earns only for the half that held.
        self.assertAlmostEqual(self.unit("Fix parser")["repair"], 0.5 * 0.16 * 0.5)
        self.assertAlmostEqual(self.unit("Fix the fix")["repair"], 0.5 * 0.30)

    def test_a_revert_takes_everything_and_a_corrective_rewrite_most(self):
        self.assertAlmostEqual(self.model.outcome(self.unit("Add cache")), 0.0)
        self.assertAlmostEqual(self.unit("Revert the cache")["repair"], 0.5)
        # Rewritten to repair: 5 of 10 lines at 0.7. Restructured for a new need: 2 of 10 at 0.1, named or not.
        self.assertAlmostEqual(self.model.outcome(self.unit("Add report")), 1 - 0.7 * 0.5 - 0.1 * 0.2)
        self.assertEqual(self.unit("Add report")["fix_delays"], [30])

    def test_a_warning_that_was_not_followed_and_proved_right(self):
        # The reviewer earns double for it; the author answers for a quarter more of that repair.
        self.assertAlmostEqual(self.model.review_points["dan"], 0.10 * 2.0)
        self.assertEqual(self.model.review_confirmed["dan"], 1)
        parser = self.unit("Add parser")
        self.assertAlmostEqual(self.model.outcome(parser, window=30, author=True), 1 - 0.16 - 0.25 * 0.16)
        # The chain from the second fix counts against the change, not against its author.
        self.assertAlmostEqual(self.model.outcome(parser, author=True), 1 - 0.16 - 0.25 * 0.16)

    def test_whoever_approved_shares_a_little_of_what_it_cost_the_author(self):
        self.assertEqual(dict(self.model.approvers), {self.ids["Add parser"]: {"bora", "cira"}})   # not the author herself
        self.assertAlmostEqual(self.model.review_missed["bora"], 0.2 * (0.16 + 0.04) / 2)
        self.assertAlmostEqual(self.model.review_missed["cira"], 0.2 * (0.16 + 0.04) / 2)
        self.assertNotIn("ana", self.model.review_missed)

    def test_the_change_that_lost_most_is_listed_only_when_it_is_large_enough_to_check(self):
        self.assertEqual(results_of(self.data)["worst"], [])   # every change here is under 50 lines


class HowLongAFixTakesToArrive(helpers.Case):
    def test_the_delay_curve_over_features_watched_for_a_year(self):
        history = helpers.History(os.path.join(self.tmp, "repo"))
        data = os.path.join(self.tmp, "data")
        delays = [5] * 5 + [10] * 5 + [25] * 5 + [80] * 5
        for n in range(20):
            history.commit("feature %d" % n, {"f%d.py" % n: lines("f%d" % n)}, date=at(n))
        fixes = sorted((n + delay, n) for n, delay in enumerate(delays))
        for when, n in fixes:
            history.commit("fix %d" % n, {"f%d.py" % n: lines("fixed", 2) + lines("f%d" % n)[2:]}, name="Bora", date=at(when, 12))
        history.commit("a year later", {"z.py": lines("z")}, date=at(400))
        history.build()
        helpers.collect(data, history.path)
        ids = helpers.unit_ids(data)
        helpers.answer(data, self.tmp, [unit(ids["feature %d" % n], "feature") for n in range(20)]
                       + [unit(ids["fix %d" % n], "fix", repairs=[ids["feature %d" % n]]) for n in range(20)], depth="diff")
        results = results_of(data)
        self.assertEqual(results["delay_curve"], {
            "horizon_days": 365, "fixes": 20, "median_days": 25,
            "by_day": [{"days": 7, "share": 0.25}, {"days": 14, "share": 0.5}, {"days": 30, "share": 0.75},
                       {"days": 60, "share": 0.75}, {"days": 90, "share": 1.0}, {"days": 180, "share": 1.0},
                       {"days": 365, "share": 1.0}]})
        # Every feature needed a fix, sooner or later; the windows show how soon.
        self.assertEqual({k: v["rate"] for k, v in results["totals"]["fix_rate"].items()},
                         {"30": 0.75, "90": 1.0, "180": 1.0, "365": 1.0})
        self.assertEqual(results["cohorts"][0]["first_fix"][:2], [{"until_day": 30, "share": 0.75},
                                                                  {"until_day": 90, "share": 0.25}])
        import report
        out = os.path.join(self.tmp, "report.html")
        quiet(report.main, ["--data", data, "--out", out])
        self.assertIn("Half of the fixes arrived within 25 days of the feature they repair. 25% within 7 days; "
                      "50% within 14 days; 75% within 30 days; 75% within 60 days; 100% within 90 days;", helpers.read(out))

    def test_with_too_few_fixes_there_is_no_curve(self):
        repo, data = helpers.comparison_history(self.tmp)
        self.assertIsNone(results_of(data)["delay_curve"])


class FirstDraftQuality(helpers.Case):
    """Four pull requests with review comments of known severity, one of them opened by an app account."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        folder = cls.folder = cls.class_tmp.name
        history = helpers.History(os.path.join(folder, "repo"))
        cls.data = os.path.join(folder, "data")
        history.commit("Add search (#1)", {"search.py": lines("s")}, name="Ana", date=at(3))
        history.commit("Add export (#2)\n\nCo-Authored-By: Claude Opus 4 <noreply@anthropic.com>",
                       {"export.py": lines("e")}, name="Ana", date=at(13))
        history.commit("Add import (#3)", {"import.py": lines("i")}, name="Bora", date=at(20))
        history.commit("Add retry (#4)", {"retry.py": lines("r")}, name="devin-ai-integration[bot]", date=at(30))
        shas = history.build()
        helpers.collect_prs(cls.data, [
            pull_request(
                1, shas[0], "Add search", author="ana", created=at(0, 8), merged=at(3),
                commits=[("c1", at(0, 9)), ("c2", at(2, 9))],
                reviews=[review("bora", "CHANGES_REQUESTED", at(1, 11), "wrong abstraction"),
                         review("bora", "APPROVED", at(2, 12))],
                threads=[thread("search.py", 3, [comment("bora", at(1, 10), "off by one")]),
                         thread("search.py", 5, [comment("coderabbitai", at(1, 13), "this will crash", bot=True)]),
                         thread("search.py", 7, [comment("cira", at(1, 14), "maybe rename this")])],
                comments=[comment("ana", at(1, 12), "handle the empty case too"),
                          comment("bora", at(2, 12), "typo in the readme")]),
            pull_request(
                2, shas[1], "Add export", author="ana", created=at(10, 8), merged=at(13), issues=[7],
                commits=[("c3", at(10, 9)), ("c4", at(12, 9))],
                threads=[thread("export.py", 1, [comment("bora", at(11, 10), "this belongs in the service layer")])],
                comments=[comment("ana", at(11, 12), "rename the flag")]),
            pull_request(3, shas[2], "Add import", author="bora", created=at(19, 8), merged=at(20), issues=[7]),
            pull_request(
                4, shas[3], "Add retry", author="devin-ai-integration", bot=True, created=at(28, 8), merged=at(30),
                commits=[("c5", at(28, 9)), ("c6", at(29, 12))],
                threads=[thread("retry.py", 2, [comment("ana", at(29, 10), "retries forever")])]),
        ])
        helpers.collect(cls.data, history.path)
        cls.ids = helpers.unit_ids(cls.data)
        helpers.answer(cls.data, folder, [unit(i, "feature") for i in cls.ids.values()])
        cls.comments = {body: i for i, body in rows(cls.data, "SELECT id, body FROM comments")}

    def classify_comments(self):
        severities = {
            "off by one": ("bug", 0.9), "wrong abstraction": ("design", 0.9), "handle the empty case too": ("bug", 0.9),
            "this will crash": ("design", 0.9),         # by an app account: never scored
            "typo in the readme": ("nit", 0.9),         # no change followed it
            "maybe rename this": ("design", 0.3),       # too unsure to count
            "this belongs in the service layer": ("design", 0.9), "rename the flag": ("nit", 0.9),
            "retries forever": ("bug", 0.9),
        }
        data = helpers.copy_data(self.data, self.tmp)
        code, out = helpers.answer(data, self.tmp, [
            {"id": self.comments[body], "severity": severity, "confidence": confidence}
            for body, (severity, confidence) in severities.items()])
        self.assertEqual((code, out["stored"]["comments"]), (0, 9))
        return data

    def test_the_pull_requests_and_their_authors(self):
        results = results_of(self.data)
        self.assertEqual(results["findings"]["mode"], "full")
        self.assertIn("4 merged pull requests from github; 4 of them are in the analyzed history with their own commits.",
                      results["findings"]["found"])
        self.assertIn("2 people with at least one change.", results["findings"]["found"])
        self.assertIn("1 app or agent accounts that open pull requests (devin-ai-integration). They are not counted "
                      "as people.", results["findings"]["found"])
        self.assertTrue(any(line.startswith("1 pull requests were opened by an app account.")
                            for line in results["findings"]["missing"]))
        self.assertEqual(results["totals"]["people"], 2)
        # Two pull requests close the same issue: one feature, not two.
        self.assertEqual((results["totals"]["units"], results["totals"]["features"]), (4, 3))
        self.assertEqual(results["totals"]["agent_share"], 0.5)   # the trailer, and the app account
        self.assertEqual({r["group"]: r["units"] for r in results["by_model"]},
                         {"Claude Opus 4": 1, "Devin": 1})

    def test_without_classified_comments_there_is_no_first_draft_score_rather_than_a_perfect_one(self):
        results = results_of(self.data)
        self.assertIsNone(results["totals"]["draft"])
        self.assertEqual(results["findings"]["comments_classified_share"], 0.0)
        self.assertIn("Review comments were not classified, so first-draft quality and review points are not computed.",
                      results["findings"]["missing"])
        model = model_of(self, self.data)
        self.assertEqual({u["draft"] for u in model.units.values()}, {None})

    def test_first_draft_quality_from_comments_by_severity(self):
        model = model_of(self, self.classify_comments())
        draft = {u["number"]: u["draft"] for u in model.units.values()}
        # #1: a bug (0.10) and a design remark (0.20) from the reviewer, a bug (0.10) the author raised.
        # The app account's remark, the unsure one and the one nothing followed do not count.
        self.assertAlmostEqual(draft[1], 1 - (0.10 + 0.20 + 0.10))
        self.assertAlmostEqual(draft[2], 1 - (0.20 + 0.02))
        self.assertAlmostEqual(draft[3], 1.0)   # merged without a remark
        self.assertAlmostEqual(draft[4], 1 - 0.10)

    def test_comments_by_app_accounts_are_not_scored(self):
        data = self.classify_comments()
        self.assertEqual(rows(data, "SELECT c.is_bot, k.severity FROM comments c JOIN comment_class k"
                                    " ON k.comment_id=c.id WHERE c.body='this will crash'"), [(1, "design")])
        model = model_of(self, data)
        search = model.units[self.ids["Add search"]]
        self.assertEqual(sorted(c["body"] for c in model.comments[search["id"]]),
                         ["handle the empty case too", "maybe rename this", "off by one", "typo in the readme",
                          "wrong abstraction"])
        self.assertNotIn("coderabbitai", model.review_points)
        # With the app account's design remark it would have been 0.4.
        self.assertAlmostEqual(search["draft"], 0.6)

    def test_with_an_agent_trace_the_author_answers_for_what_others_had_to_point_out(self):
        model = model_of(self, self.classify_comments())
        author = {u["number"]: u["draft_author"] for u in model.units.values()}
        self.assertAlmostEqual(author[1], 0.6)                 # no agent: the same as the change's own score
        self.assertAlmostEqual(author[2], 1 - 1.25 * 0.20)     # only the reviewer's remark, weighted up
        self.assertAlmostEqual(author[4], 1 - 1.25 * 0.10)

    def test_reviewers_earn_what_their_comments_led_to(self):
        model = model_of(self, self.classify_comments())
        self.assertAlmostEqual(model.review_points["bora"], 0.30 + 0.20)
        self.assertAlmostEqual(model.review_points["ana"], 0.10)   # on the app account's pull request, not on her own
        self.assertEqual(model.review_points.get("cira", 0), 0)
        self.assertEqual(dict(model.approvers), {self.ids["Add search"]: {"bora"}})

    def test_the_whole_history_and_the_notes_about_what_is_neutral(self):
        results = results_of(self.classify_comments())
        # Four pull requests of the same size: the plain average.
        self.assertEqual(results["totals"]["draft"], round((0.6 + 0.78 + 1.0 + 0.9) / 4, 3))
        # Seven comments by people were followed by a change or sit on a line; one is too unsure.
        self.assertEqual(results["findings"]["comments_classified_share"], round(6 / 7, 3))
        self.assertIn("1 of 7 review comments count as neutral: never classified, or classified with too little "
                      "confidence.", results["findings"]["missing"])

    def test_changing_the_weights_changes_the_scores_and_needs_nothing_else(self):
        data = self.classify_comments()
        weights = common.load_weights()
        weights["comment_severity"]["bug"] = 0.3
        path = helpers.dump(os.path.join(self.tmp, "weights.json"), weights)
        results = results_of(data, "--weights", path)
        self.assertEqual(results["weights"]["comment_severity"]["bug"], 0.3)
        self.assertEqual(results["totals"]["draft"], round((0.2 + 0.78 + 1.0 + 0.7) / 4, 3))


class HowFarThePassesAgree(helpers.Case):
    """Seven changes read from the title, then with the diff, then by a second model, then once more."""

    def setUp(self):
        super().setUp()
        history = helpers.History(os.path.join(self.tmp, "repo"))
        self.repo, self.data = history.path, os.path.join(self.tmp, "data")
        a = lines("a")
        history.commit("add parser", {"a.py": a}, date=at(0))
        history.commit("fix parser crash", {"a.py": lines("repaired", 2) + a[2:]}, name="Bora", date=at(10))
        history.commit("fix: parser options", {"a.py": lines("repaired", 2) + a[2:8] + lines("options", 2)}, date=at(20))
        history.commit("add cache", {"b.py": lines("b")}, name="Bora", date=at(30))
        history.commit("add export", {"c.py": lines("c")}, date=at(40))
        history.commit("tidy", {"d.py": lines("d")}, name="Bora", date=at(50))
        history.commit("fix typo in output", {"e.py": lines("e")}, date=at(60))
        history.build()
        helpers.collect(self.data, self.repo)
        self.ids = ids = helpers.unit_ids(self.data)
        self.first_pass = [
            unit(ids["add parser"], "feature"), unit(ids["fix parser crash"], "fix", 0.9),
            unit(ids["fix: parser options"], "fix", 0.7), unit(ids["add cache"], "feature"),
            unit(ids["add export"], "feature"), unit(ids["tidy"], "chore"), unit(ids["fix typo in output"], "fix", 0.95)]
        helpers.answer(self.data, self.tmp, self.first_pass, source="cheap model")

    def deep(self, folder, *extra):
        code, out = quiet(classify.main, ["deep", "--data", self.data, "--repo", self.repo,
                                          "--out", os.path.join(self.tmp, folder)] + list(extra))
        self.assertEqual(code, 0)
        return out

    def second_pass(self):
        ids = self.ids
        out = self.deep("deep")
        self.assertEqual(out["why"], {"sure fix, shown without its diff": 1, "may be a fix": 1, "sample": 4,
                                      "sure fix with no candidates, settled without a model": 1})
        code, imported = helpers.answer(self.data, self.tmp, [
            unit(ids["add parser"], "feature", repairs=[]),
            unit(ids["fix parser crash"], "fix", repairs=[ids["add parser"]]),
            unit(ids["fix: parser options"], "feature", repairs=[]),      # the title said fix; the diff adds options
            unit(ids["add cache"], "fix", repairs=[]),                    # the title said add; the diff repairs
            unit(ids["add export"], "feature", repairs=[]),
            unit(ids["tidy"], "chore", repairs=[]),
        ], depth="diff", source="strong model")
        self.assertEqual((code, imported["stored"]), (0, {"units": 6, "comments": 0, "repairs": 1}))

    def test_after_the_first_pass_no_fix_counts_against_anything_and_the_report_says_so(self):
        results = results_of(self.data)
        self.assertIn("3 of 3 fixes were classified without reading their diff. What they repair is not determined, "
                      "so they count against no earlier change.", results["findings"]["missing"])
        self.assertEqual(results["reliability"]["fixes_read_with_diff"], 0)
        self.assertNotIn("first_pass_against_diff", results["reliability"])
        self.assertEqual(results["cohorts"][0]["to_date"], 0.0)

    def test_first_pass_against_the_diff(self):
        self.second_pass()
        reliability = results_of(self.data)["reliability"]
        self.assertEqual(reliability["first_pass_against_diff"], {
            "changes": 6,
            "same_type": 0.667,               # four of six kept their type
            "called_fix": 2,
            "still_fix_after_diff": 1,
            "sample_of_sure_non_fixes": 4,
            "of_those_were_fixes": 1,         # "add cache"
        })
        self.assertEqual(reliability["sources"], {"title": "cheap model", "diff": "strong model"})
        self.assertNotIn("second_opinion", reliability)
        self.assertNotIn("same_model_again", reliability)

    def test_fixes_shown_without_their_diff_and_fixes_settled_without_a_model_are_counted_and_noted(self):
        self.second_pass()
        results = results_of(self.data)
        reliability = results["reliability"]
        # The fixes now: "fix parser crash", "add cache", and "fix typo in output" (settled).
        self.assertEqual((reliability["fixes"], reliability["fixes_read_with_diff"]), (3, 1))
        self.assertEqual(reliability["fixes_shown_without_diff"], 1)
        self.assertEqual(reliability["fixes_settled_without_a_model"], 1)
        self.assertEqual(reliability["fixes_with_a_named_target"], 1)
        self.assertEqual(reliability["fixes_of_older_or_unknown_code"], 2)
        missing = results["findings"]["missing"]
        self.assertIn("To save cost, 2 of 3 fixes that the first pass was sure of were not read with their diff: for "
                      "1 the second model decided what they repair from the description and the blame candidates, and "
                      "1 replaced no earlier change's lines, so there was nothing to decide. Their type is the first "
                      "pass's.", missing)
        self.assertIn("2 of 3 fixes repair code older than the changes they touch, or it could not be told which "
                      "change introduced the fault. They count as fixes merged, and against no earlier change.", missing)
        self.assertFalse(any("without reading their diff" in line for line in missing))
        self.assertEqual(results["cohorts"][0]["to_date"], 0.333)   # of three features, "add parser" needed a fix

    def test_a_second_opinion_is_compared_and_replaces_nothing(self):
        ids = self.ids
        self.second_pass()
        before = (rows(self.data, "SELECT unit_id, parts, confidence, source, depth FROM unit_class ORDER BY unit_id"),
                  rows(self.data, "SELECT src, dst, source FROM repairs"))
        out = self.deep("audit", "--audit", "48")
        self.assertEqual((out["changes"], out["why"]), (6, {"audit": 6}))
        code, imported = helpers.answer(self.data, self.tmp, [
            unit(ids["add parser"], "feature", repairs=[]),
            unit(ids["fix parser crash"], "fix", repairs=[]),                         # a fix, of something older
            unit(ids["fix: parser options"], "fix", repairs=[ids["add parser"]]),     # a fix after all
            unit(ids["add cache"], "fix", repairs=[]),
            unit(ids["add export"], "feature", repairs=[]),
            unit(ids["tidy"], "chore", repairs=[]),
        ], depth="audit", source="other model")
        self.assertEqual((code, imported["stored"]), (0, {"units": 6, "comments": 0, "repairs": 0}))
        after = (rows(self.data, "SELECT unit_id, parts, confidence, source, depth FROM unit_class ORDER BY unit_id"),
                 rows(self.data, "SELECT src, dst, source FROM repairs"))
        self.assertEqual(after, before)

        reliability = results_of(self.data)["reliability"]
        self.assertEqual(reliability["second_opinion"], {
            "changes": 6,
            "same_type": 0.833,
            "same_fix_or_not": 0.833,         # they differ on "fix: parser options"
            "fixes_both_agree_on": 2,         # "fix parser crash" and "add cache"
            "of_those_same_target": 1,        # only on "add cache": both name nothing
            "fix_for_one_only": 1,
        })
        self.assertEqual(reliability["sources"]["audit"], "other model")
        self.assertEqual(reliability["fixes"], 3)   # the scores still rest on the pass that read the diff

    def test_the_same_model_again_is_compared_and_replaces_nothing(self):
        ids = self.ids
        self.second_pass()
        before = rows(self.data, "SELECT unit_id, parts, depth FROM unit_class ORDER BY unit_id")
        out = self.deep("repeat", "--repeat", "48")
        self.assertEqual((out["changes"], out["why"]), (6, {"repeat": 6}))
        helpers.answer(self.data, self.tmp, [
            unit(ids["fix parser crash"], "fix", repairs=[ids["add parser"]]),
            unit(ids["add cache"], "feature", repairs=[]),      # the second time it read it as a feature
            unit(ids["add export"], "feature", repairs=[]),
        ], depth="repeat", source="strong model")
        self.assertEqual(rows(self.data, "SELECT unit_id, parts, depth FROM unit_class ORDER BY unit_id"), before)
        reliability = results_of(self.data)["reliability"]
        self.assertEqual(reliability["same_model_again"], {
            "changes": 3, "same_type": 0.667, "same_fix_or_not": 0.667,
            "fixes_both_agree_on": 1, "of_those_same_target": 1, "fix_for_one_only": 1,
        })
        self.assertNotIn("second_opinion", reliability)


if __name__ == "__main__":
    unittest.main()
