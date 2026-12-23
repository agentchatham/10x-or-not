"""The three numbers at the top of the report: the end of the analyzed period against its start."""

import datetime
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))

import report  # noqa: E402
import score  # noqa: E402

WEIGHTS = {"min_features_for_rate": 2, "fix_windows_days": [30, 90, 180, 365]}


def date(offset):
    return (datetime.date(2025, 1, 1) + datetime.timedelta(days=offset)).isoformat()


class History:
    """Just enough of score.Model for headline(): dated features by author, some of them fixed later."""

    def __init__(self, features, last):
        self.units = [{"date": date(day), "author": author, "feature": True, "fix_delays": list(delays)}
                      for day, author, delays in features]
        self.first, self.last = date(0), date(last)

    def between(self, start, end):
        return [u for u in self.units if start <= u["date"] < end]

    def features(self, units):
        return sum(1 for u in units if u["feature"])

    def people(self, units):
        return {u["author"] for u in units}


def a_year():
    """A year. The first 90 days: 6 features by 2 people. The last 90 days: 24 features by 4 people.
    Of the first six, three needed a fix within 90 days. Of the eight merged in the latest stretch
    that has been watched for 90 days (days 185 to 274), one did, and one only after 120 days."""
    start = [(d, "ana" if d % 2 else "bora", delays) for d, delays in
             ((1, [5]), (10, [40]), (20, [89]), (30, [200]), (40, []), (50, []))]
    middle = [(190 + 10 * i, "ana", [10] if i == 0 else [120] if i == 1 else []) for i in range(8)]
    end = [(276 + 3 * i, ("ana", "bora", "cveta", "dane")[i % 4], []) for i in range(24)]
    return History(start + middle + end, 364)


def a_spike():
    """A year and a half by one person: a feature every 15 days, except days 180 to 269, one every 3 days."""
    steady = [(d, "ana", []) for d in range(0, 540, 15) if not 180 <= d < 270]
    spike = [(d, "ana", []) for d in range(180, 270, 3)]
    return History(steady + spike, 539)


class Peak(unittest.TestCase):
    def test_a_rise_that_did_not_last_is_named(self):
        head = score.headline(a_spike(), WEIGHTS)
        # The end is where the start was: without the peak the box would say nothing happened.
        self.assertEqual(head["throughput"]["x"], 1.0)
        peak = head["throughput"]["peak"]
        # 30 features in the 90 days from day 180, against 6 at the start.
        self.assertEqual((peak["from"], peak["to"], peak["features"], peak["x"]), (date(180), date(269), 30, 5.0))
        self.assertEqual(head["per_person"]["peak"]["x"], 5.0)
        page = report.headline_boxes(head)
        self.assertEqual(page.count('class="tile"'), 3)
        self.assertEqual(page.count('class="sub peak"'), 2)
        self.assertIn("Peak in between: ×5.0, in the 90 days from %s (10 features a month)" % date(180), page)

    def test_when_the_end_is_the_best_for_the_team_there_is_no_team_peak(self):
        head = score.headline(a_year(), WEIGHTS)
        self.assertIsNone(head["throughput"]["peak"])
        self.assertNotIn("features a month)", report.headline_boxes(head))
        # Per person is its own question: in the middle one person alone merged 8 in 90 days (2.67 a
        # month), more than each of the four at the end (2.0).
        self.assertEqual(head["per_person"]["peak"]["x"], 2.67)

    def test_a_small_bump_is_not_a_peak(self):
        # One extra feature in the middle: 7 against 6, less than a quarter more.
        steady = [(d, "ana", []) for d in range(0, 540, 15)] + [(200, "ana", [])]
        head = score.headline(History(steady, 539), WEIGHTS)
        self.assertIsNone(head["throughput"]["peak"])


class Headline(unittest.TestCase):
    def test_the_end_of_the_period_against_its_start(self):
        head = score.headline(a_year(), WEIGHTS)
        self.assertEqual(head["stretch_days"], 90)
        team = head["throughput"]
        self.assertEqual((team["start"]["from"], team["start"]["to"]), (date(0), date(89)))
        self.assertEqual((team["end"]["from"], team["end"]["to"]), (date(275), date(364)))
        # 6 features in three months against 24: four times as many for the team.
        self.assertEqual((team["start"]["features_per_month"], team["end"]["features_per_month"], team["x"]), (2.0, 8.0, 4.0))
        # Per person it is 6 / 2 people against 24 / 4 people: twice as many.
        person = head["per_person"]
        self.assertEqual((person["start"]["people"], person["end"]["people"], person["x"]), (2, 4, 2.0))

    def test_quality_reads_the_latest_features_that_were_watched_for_the_whole_window(self):
        quality = score.headline(a_year(), WEIGHTS)["quality"]
        self.assertEqual(quality["window_days"], 90)
        # A fix after 200 days is outside the window: three of the first six needed one in time.
        self.assertEqual((quality["start"]["features"], quality["start"]["needed_a_fix"], quality["start"]["no_fix_share"]),
                         (6, 3, 0.5))
        # The last 90 days are too new to judge, so the end is the 90 days before them.
        self.assertEqual((quality["end"]["from"], quality["end"]["to"]), (date(185), date(274)))
        self.assertEqual((quality["end"]["features"], quality["end"]["needed_a_fix"], quality["end"]["no_fix_share"]),
                         (8, 1, 0.875))

    def test_a_period_too_short_to_have_a_start_and_an_end_gives_no_numbers(self):
        head = score.headline(History([(d, "ana", []) for d in range(0, 60, 2)], 59), WEIGHTS)
        self.assertEqual((head["throughput"], head["per_person"], head["quality"]), (None, None, None))
        self.assertIn("too short", head["reason"])

    def test_too_few_features_at_the_start_is_said_and_not_divided_by(self):
        history = History([(5, "ana", [])] + [(300 + i, "ana", []) for i in range(20)], 364)
        head = score.headline(history, WEIGHTS)
        self.assertIsNone(head["throughput"])
        self.assertEqual(head["reason"], "only 1 features in the first 90 days, too few to compare with")

    def test_a_shorter_history_falls_back_to_the_30_day_window(self):
        # 150 days: stretches of 50 days. 90 + 2 * 50 does not fit, 30 + 2 * 50 does.
        features = [(d, "ana", [3] if d == 0 else []) for d in range(0, 150, 5)]
        quality = score.headline(History(features, 149), WEIGHTS)["quality"]
        self.assertEqual(quality["window_days"], 30)
        self.assertEqual((quality["end"]["from"], quality["end"]["to"]), (date(70), date(119)))


class Boxes(unittest.TestCase):
    def test_three_boxes_with_the_numbers_and_what_they_compare(self):
        page = report.headline_boxes(score.headline(a_year(), WEIGHTS))
        self.assertEqual(page.count('class="tile"'), 3)
        self.assertIn(">×4.0<", page)
        self.assertIn(">×2.0<", page)
        self.assertIn(">88%<", page)
        self.assertIn("it was 50% at the start", page)
        self.assertIn("8 features a month at the end, 2 at the start", page)

    def test_a_number_that_is_not_known_is_said_so_and_never_shown_as_zero(self):
        head = score.headline(History([(d, "ana", []) for d in range(0, 60, 2)], 59), WEIGHTS)
        page = report.headline_boxes(head)
        self.assertEqual(page.count("not known"), 3)
        self.assertNotIn("×", page)
        self.assertNotIn("0%", page)

    def test_results_from_before_the_boxes_existed_still_render(self):
        self.assertEqual(report.headline_boxes(None), "")


if __name__ == "__main__":
    unittest.main()
