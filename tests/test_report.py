"""report.py: one HTML file that needs nothing from outside, whatever the data looks like."""

import json
import os
import re
import unittest

import helpers
from helpers import at, comment, day, lines, pull_request, quiet, review, thread, unit

import common  # noqa: E402  (helpers puts tools/ on the path)
import events  # noqa: E402
import pages  # noqa: E402
import report  # noqa: E402
import score  # noqa: E402


INFO = re.compile(r' <button type="button" class="i"[^>]*>i</button>')


def render(test, data, *score_args, **options):
    """Score and write the report. Returns (what report.py printed, the page).

    The page comes back without the (i) buttons, so that a test can match a label and its value
    as the reader sees them; `with_info=True` returns it as written.
    """
    code, _ = quiet(score.main, ["--data", data] + list(score_args))
    test.assertEqual(code, 0)
    out = os.path.join(os.path.dirname(data), "report.html")
    code, printed = quiet(report.main, ["--data", data, "--out", out])
    test.assertEqual(code, 0)
    page = helpers.read(out)
    test.assertEqual(outside_resources(page), [])
    return printed, page if options.get("with_info") else INFO.sub("", page)


def outside_resources(page):
    """Everything in the page that a browser would fetch, or that points outside without being a plain link."""
    found = re.findall(r"<(?:link|img|iframe|object|embed|audio|video|source|base)\b[^>]*>", page, re.IGNORECASE)
    found += re.findall(r"<script\b[^>]*\bsrc\s*=[^>]*>", page, re.IGNORECASE)
    found += re.findall(r"\bsrc(?:set)?\s*=\s*[\"'][^\"']*", page, re.IGNORECASE)
    found += re.findall(r"@import[^;]*;|url\([^)]*\)", page, re.IGNORECASE)
    found += re.findall(r"\b(?:fetch|XMLHttpRequest|importScripts|WebSocket)\b", page)
    # An address may appear only as the target of a link the reader can click.
    for match in re.finditer(r"(?:https?:)?//[\w.-]+\.[a-z]{2,}[^\s\"'<>]*", page, re.IGNORECASE):
        if not page[:match.start()].endswith('<a href="'):
            found.append(match.group(0))
    return found


class Formatting(unittest.TestCase):
    def test_numbers(self):
        self.assertEqual(report.fmt(None), "–")
        self.assertEqual(report.fmt(1234), "1,234")
        self.assertEqual(report.fmt(0.5), "0.5")
        self.assertEqual(report.fmt(2.0), "2")
        self.assertEqual(report.fmt(1.23456), "1.23")
        self.assertEqual(report.fmt(46.0, 0), "46")
        self.assertEqual(report.fmt(12345.0), "12.3K")
        self.assertEqual(report.compact(2500000), "2.5M")
        self.assertEqual(report.compact(999), "999")
        self.assertEqual(report.times(2.0), "×2")
        self.assertEqual(report.times(None), "–")
        self.assertEqual(report.share(0.125), "12.5%")

    def test_a_rate_that_is_not_known_is_never_shown_as_zero(self):
        self.assertEqual(report.pct(None), "not known yet")
        self.assertEqual(report.pct(0.0), "0%")
        self.assertEqual(report.pct(0.25), "25%")

    def test_everything_from_the_repository_is_escaped(self):
        self.assertEqual(report.esc('<a href="x">&</a>'), "&lt;a href=&quot;x&quot;&gt;&amp;&lt;/a&gt;")
        self.assertEqual(report.esc(None), "")
        html = report.table(["Name", "n"], [["<b>x</b>", 1], [report.Raw("<i>kept</i>"), 2]])
        self.assertIn("&lt;b&gt;x&lt;/b&gt;", html)
        self.assertIn("<i>kept</i>", html)

    def test_axis_ticks_cover_the_values(self):
        self.assertEqual(report.nice_ticks(0, 10), [0, 2.5, 5.0, 7.5, 10.0])
        self.assertEqual(report.nice_ticks(0, 0), [0.0, 0.25, 0.5, 0.75, 1.0])
        ticks = report.nice_ticks(-3, 17)
        self.assertLessEqual(ticks[0], -3)
        self.assertGreaterEqual(ticks[-1], 17)

    def chart(self, series, events=(), weeks=6, **options):
        timeline = report.Timeline([{"week": day(7 * i)} for i in range(weeks)])
        return report.chart(timeline, "Title", "subtitle", series, list(events), **options)

    def test_a_week_with_no_known_week_beside_it_is_still_drawn(self):
        drawn = self.chart([("rate", "s1", [1, 2, None, 5, None, None], None)])
        self.assertEqual(len(re.findall(r'<polyline class="line s1"', drawn)), 1)
        self.assertEqual(len(re.findall(r'<circle class="dot s1" [^>]*r="3"/>', drawn)), 1)

    def test_an_event_from_before_the_period_is_not_drawn_beside_the_chart(self):
        drawn = self.chart([("n", "s1", [1] * 6, None)], [{"date": day(-400), "n": 1}, {"date": day(10), "n": 2}])
        self.assertEqual(re.findall(r'<text class="event-label"[^>]*>(\d+)</text>', drawn), ["2"])
        self.assertEqual(len(re.findall(r'<line class="event"', drawn)), 1)

    def test_a_chart_with_nothing_to_draw_says_so_and_has_no_scale(self):
        drawn = self.chart([("rate", "s1", [None] * 6, None)], unit_format=lambda v: "%d%%" % round(v), empty="Not known yet.")
        self.assertIn('>Not known yet.</text>', drawn)
        self.assertNotIn("%</text>", drawn)

    def end_labels(self, drawn):
        return re.findall(r'<text class="end-label"[^>]*>([^<]*)</text>', drawn)

    def test_lines_are_named_at_their_end_only_when_all_reach_it_and_the_names_fit(self):
        full = [3, 4, 5, 6, 7, 8]
        self.assertEqual(self.end_labels(self.chart([("features", "s1", full, None), ("fixes", "s2", full[::-1], None)])),
                         ["8 features", "3 fixes"])
        # A line that stops early ends inside the plot, where a name would cover the other lines.
        self.assertEqual(self.end_labels(self.chart([("a", "s1", full, None), ("b", "s2", [9, 9, 9, None, None, None], None)])),
                         ["9", "8"])
        # A name too long for the margin would run off the page.
        self.assertEqual(self.end_labels(self.chart([("to merge", "s1", full, None),
                                                     ("to the first review by a person", "s2", full[::-1], None)])),
                         ["8", "3"])
        self.assertEqual(self.end_labels(self.chart([("only", "s1", full, None)])), ["8"])


class NoResults(helpers.Case):
    def test_reporting_before_scoring_says_what_to_run(self):
        data = os.path.join(self.tmp, "data")
        os.makedirs(data)
        code, out = quiet(report.main, ["--data", data])
        self.assertEqual((code, out), (1, {"ok": False, "error": "no results.json; run score.py first"}))
        self.assertEqual(os.listdir(data), [])


class AnEventWithAVisibleChange(helpers.Case):
    """The history of test_scores.BeforeAndAfterAnEvent: no provider, five events, one comparison to show."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.repo, cls.data = helpers.comparison_history(cls.class_tmp.name)
        helpers.comparison_events(cls.data)
        quiet(score.main, ["--data", cls.data])
        cls.out = os.path.join(cls.class_tmp.name, "out.html")
        cls.code, cls.printed = quiet(report.main, ["--data", cls.data, "--out", cls.out])
        cls.written = helpers.read(cls.out)
        cls.page = INFO.sub("", cls.written)
        cls.results = helpers.load(os.path.join(cls.data, "results.json"))

    def test_every_measure_says_how_it_is_calculated(self):
        def explained(label):
            """The text behind the (i) that follows this label."""
            found = re.search(re.escape(label) + r' <button type="button" class="i" aria-label="How this is calculated" '
                                                 r'data-info="([^"]+)">i</button>', self.written)
            self.assertIsNotNone(found, label)
            return report.GLOSSARY[found.group(1)]

        self.assertIn("at least half new behaviour", explained('<span class="label">Features merged'))
        self.assertIn("at least half repair", explained('<span class="label">Fixes merged'))
        self.assertIn("names the one at fault", explained('<span class="label">Features that needed a fix within 30 days'))
        self.assertIn("divided by the same in the days before", explained('<span class="label">Throughput'))
        self.assertIn("Features minus fixes", explained("<b>Net throughput</b>"))
        # In a table the same words carry the same explanation as in the tiles.
        self.assertEqual(explained('<th class="num">Fixes'), explained('<span class="label">Fixes merged'))
        self.assertEqual(explained('<th class="num">Fix within 90 days'),
                         explained('<span class="label">Features that needed a fix within 30 days'))
        self.assertIn('<div class="bubble" role="tooltip"></div>', self.written)
        # The texts are in the page once, however many labels point at them.
        written = re.search(r'<script type="application/json" id="glossary">(.*?)</script>', self.written).group(1)
        self.assertEqual(json.loads(written), report.GLOSSARY)

    def test_hovering_an_event_number_on_a_chart_names_the_event(self):
        names = json.loads(re.search(r'<script type="application/json" id="events">(.*?)</script>', self.written).group(1))
        self.assertEqual(names["1"], "%s  Agents arrive\n%s  Skill added" % (day(90), day(111)))
        # Every number drawn on every chart has a target to hover, and a name behind it.
        drawn = re.findall(r'<text class="event-label"[^>]*>(\d+)</text>', self.written)
        targets = re.findall(r'<rect class="ev"[^>]*data-event="(\d+)"/>', self.written)
        self.assertTrue(drawn)
        self.assertEqual(drawn, targets)
        self.assertEqual(set(targets), set(names))

    def test_the_three_boxes_say_how_they_are_calculated(self):
        boxes = report.headline_boxes(self.results["headline"])
        self.assertEqual(boxes.count('class="i"'), 3)
        self.assertIn("The (i) next to a label says how that number is calculated.", boxes)

    def test_only_measures_with_an_explanation_get_a_button(self):
        for key in report.GLOSSARY:
            self.assertRegex(key, r"^[a-z_]+$")
            self.assertIn('data-info="%s"' % key, report.info(key))
        self.assertEqual(report.info("no such measure"), "")
        self.assertEqual(report.info(None), "")
        # A header nobody explained gets no button, and every header that names one has its text.
        self.assertEqual(report.header_info("Week of"), "")
        self.assertEqual([h for h, key in report.HEADER_INFO.items() if key not in report.GLOSSARY], [])

    def test_the_summary_for_the_chat_carries_the_findings_unshortened(self):
        self.assertEqual((self.code, self.printed["ok"], self.printed["report"]), (0, True, self.out))
        self.assertEqual(self.printed["recognized"], self.results["findings"]["found"])
        self.assertEqual(self.printed["not_recognized_or_missing"], self.results["findings"]["missing"])
        self.assertIn("62 commits on main, from %s to %s." % (day(0), day(179)), self.printed["recognized"])
        self.assertTrue(any(line.startswith("No pull request data.") for line in self.printed["not_recognized_or_missing"]))

    def test_the_summary_gives_the_whole_history_and_each_comparison(self):
        self.assertEqual(self.printed["whole_history"], {
            "features": 36, "fixes": 11,
            "features_that_needed_a_fix_within_days": {
                # 28 features have been watched for thirty days; 3 + 8 of them needed a fix by then.
                "30": {"rate": round(11 / 28, 3), "features": 28},
                "90": {"rate": 0.25, "features": 12},
                "180": {"rate": None, "features": 0},
                "365": {"rate": None, "features": 0}}})
        # One entry for the group of two; the event with too little after it has no numbers.
        self.assertEqual(self.printed["events_with_numbers"], [{
            "from": day(90), "events": ["Agents arrive", "Skill added"], "visible_change": True,
            "in_one_sentence": "After this, features per person per month went from 2.0 to 4.0 (×2.0); the share of "
                               "features that needed a fix within 30 days went from 25% to 50%.",
            "throughput_x": 2.0, "net_of_fixes_x": 1.78,
            "notes": ["the features merged after this have not been watched for 365 days yet, so the comparison uses "
                      "30 days; the share that needs a fix will be higher over the longer window"]}])

    def test_the_page_shows_the_comparison_as_two_numbers(self):
        page = self.page
        self.assertIn("<h1>10x or not: repo</h1>", page)
        self.assertEqual(page.count('<article class="card">'), 1)
        card = page[page.index('<article class="card">'):page.index("</article>")]
        self.assertIn("<h3>2 events close together</h3>", card)
        self.assertIn("<li><b>%s</b> Agents arrive</li><li><b>%s</b> Skill added</li>" % (day(90), day(111)), card)
        self.assertIn('<span class="label">Throughput</span><span class="value">×2</span>', card)
        self.assertIn("features per person per month: 2 → 4", card)
        self.assertIn('<span class="label">Features that needed a fix within 30 days</span>'
                      '<span class="value">25% → 50%</span>', card)
        # The windows nobody has been watched for are said to be unknown, not zero.
        self.assertIn("within 90 days: 25% → not known yet", card)
        self.assertIn("Within half a comparison window of: Model changed. The effects cannot be told apart.", card)
        self.assertIn("Evidence: the user said so", card)

    def test_events_without_a_comparison_are_listed_with_the_reason(self):
        page = self.page
        self.assertIn("not enough changes to compare (39 before, 8 after; at least 30 needed on each side)", page)
        self.assertIn("<summary>2 other events</summary>", page)
        self.assertIn("minor event: shown on the timeline only", page)
        self.assertIn("uncertain event: shown on the timeline, counted as neutral, not compared", page)
        self.assertIn("Some events are marked uncertain.", page)

    def test_the_whole_history_in_short(self):
        page = self.page
        self.assertIn('<span class="label">Features merged</span><span class="value">36</span>'
                      '<span class="sub">62 changes in all</span>', page)
        self.assertIn('<span class="label">Fixes merged</span><span class="value">11</span>', page)
        self.assertIn('<span class="label">Features that needed a fix within 30 days</span><span class="value">39%</span>'
                      '<span class="sub">of 28 features watched that long</span>', page)
        self.assertIn('<span class="label">Features that needed a fix within 365 days</span>'
                      '<span class="value">not known yet</span>', page)
        self.assertIn("<b>reduced</b><span>analysis mode</span>", page)
        self.assertIn("Is the number of people right? 2 people have at least one change.", page)

    def test_without_a_provider_there_is_no_chart_of_time_open(self):
        self.assertNotIn("How long a pull request is open", self.page)
        self.assertNotIn("a pull request was open for", self.page)
        self.assertIsNone(self.results["totals"]["days_open"])

    def test_without_a_provider_there_is_no_first_draft_chart(self):
        self.assertNotIn('aria-label="First-draft quality"', self.page)
        self.assertEqual(self.page.count("data-chart"), 5 + 1)   # five charts, and the script that finds them

    def test_the_page_is_one_file_that_fetches_nothing(self):
        self.assertEqual(outside_resources(self.written), [])
        self.assertTrue(self.page.startswith("<!doctype html>"))
        self.assertEqual(self.page.count("<style>"), 1)
        self.assertEqual(len(re.findall(r"<script\b", self.page)), 4)   # weekly values, explanations, events, the code

    def test_the_default_place_for_the_report_is_beside_the_data(self):
        data = helpers.copy_data(self.data, self.tmp)
        with open(os.path.join(self.data, "results.json"), "rb") as source, \
                open(os.path.join(data, "results.json"), "wb") as copy:
            copy.write(source.read())
        code, printed = quiet(report.main, ["--data", data])
        self.assertEqual((code, printed["report"]), (0, os.path.join(data, "report.html")))
        self.assertEqual(helpers.read(printed["report"]), self.written)


class PullRequestsWithTextThatLooksLikeMarkup(helpers.Case):
    """Titles, names and events are data. Whatever they contain, the page shows it as text."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        folder = cls.folder = cls.class_tmp.name
        history = helpers.History(os.path.join(folder, "repo"))
        cls.template = os.path.join(folder, "data")
        search = lines("s", 60)
        history.commit('Add search (#1)\n\nCo-Authored-By: Claude "Opus" <b>4</b> <noreply@anthropic.com>',
                       {"search.py": search}, date=at(0))
        history.commit("Fix search (#2)", {"search.py": lines("fixed", 30) + search[30:]}, name="Bora", date=at(3))
        history.commit("Add export (#3)", {"export.py": lines("e")}, date=at(40))
        shas = history.build()
        helpers.collect_prs(cls.template, [
            pull_request(1, shas[0], "Add <script>alert(1)</script> & search", author="ana", created=at(-3), merged=at(0),
                         commits=[("c1", at(-3, 9)), ("c2", at(-1, 9))], reviews=[review("bora", "APPROVED", at(-1, 12))],
                         threads=[thread("search.py", 3, [comment("bora", at(-2), "off by one")])]),
            pull_request(2, shas[1], "Fix search", author="bora", created=at(2), merged=at(3)),
            pull_request(3, shas[2], "Add export", author="ana", created=at(39), merged=at(40)),
        ])
        helpers.collect(cls.template, history.path)
        ids = cls.ids = helpers.unit_ids(cls.template)
        cls.feature, cls.fix, cls.export = (ids[t] for t in ("Add <script>alert(1)</script> & search", "Fix search",
                                                             "Add export"))
        helpers.answer(cls.template, folder, [unit(cls.feature, "feature"), unit(cls.fix, "fix", 0.7),
                                              unit(cls.export, "feature")], source="cheap <model>")
        quiet(events.main, ["add", "--data", cls.template, "--date", day(20), "--type", "process",
                            "--title", "<img src=x onerror=alert(2)> review rule"])
        cls.weights = helpers.dump(os.path.join(folder, "weights.json"), dict(
            common.load_weights(), min_units_team=1, min_units_person=1, min_features_for_rate=1))

    def setUp(self):
        super().setUp()
        self.data = helpers.copy_data(self.template, self.tmp)

    def classify_everything(self):
        second = [unit(self.feature, "feature", repairs=[]), unit(self.fix, "fix", repairs=[self.feature]),
                  unit(self.export, "feature", repairs=[])]
        helpers.answer(self.data, self.tmp, second, depth="diff", source="strong model")
        helpers.answer(self.data, self.tmp, second, depth="audit", source="other model")
        helpers.answer(self.data, self.tmp, second[1:2], depth="repeat", source="strong model")
        comment_id = helpers.rows(self.data, "SELECT id FROM comments")[0][0]
        helpers.answer(self.data, self.tmp, [{"id": comment_id, "severity": "bug", "confidence": 0.9}])

    def test_how_long_a_pull_request_was_open(self):
        _, page = render(self, self.data, "--weights", self.weights)
        totals = helpers.load(os.path.join(self.data, "results.json"))["totals"]
        # Open for three days, one day and one day: the median is one day.
        self.assertEqual(totals["days_open"], 1.0)
        # Only the first was reviewed by someone else, two days and two hours after it was opened.
        self.assertEqual(totals["days_to_review"], round(50 / 24.0, 2))
        self.assertEqual(totals["reviewed_share"], round(1 / 3.0, 3))
        self.assertIn("<b>How long a pull request is open</b>", page)
        self.assertIn("to first review", page)
        # Short waits are said in hours, long ones in days.
        self.assertEqual([report.duration(v) for v in (None, 0.09, 1.0, 2.0, 2.89)], ["–", "2.2 h", "24 h", "2 days", "2.9 days"])
        self.assertIn("median hours, pull requests merged", page)

    def test_without_pull_requests_nothing_is_said_about_waiting(self):
        self.assertIsNone(score.hours(None, at(0)))
        self.assertIsNone(score.hours(at(0), None))
        self.assertEqual(score.hours("2024-01-01T10:00:00Z", "2024-01-02T16:00:00+00:00"), 30.0)
        # A clock that ran backwards is not a negative wait.
        self.assertEqual(score.hours(at(1), at(0)), 0.0)

    def test_with_everything_classified(self):
        self.classify_everything()
        printed, page = render(self, self.data, "--weights", self.weights)
        self.assertIn("<h1>10x or not: o/r</h1>", page)
        self.assertIn("<b>full</b><span>analysis mode</span>", page)
        self.assertIn("<b>100%</b><span>of review comments have a severity</span>", page)
        self.assertIn('aria-label="First-draft quality"', page)
        # The fix arrived three days after the feature and replaced half of it.
        self.assertIn('<a href="https://github.com/o/r/pull/1">#1 Add &lt;script&gt;alert(1)&lt;/script&gt; &amp; search</a>', page)
        self.assertIn("<td>ana</td><td>2024-01-01</td><td class=\"num\">60</td><td class=\"num\">50%</td>"
                      "<td class=\"num\">0.5</td>", page)
        self.assertIn("Changes given to a second model with the same diff (other model)", page)
        self.assertIn("Changes given to the same model again, with exactly the same input", page)
        self.assertIn("Fixes both called a fix, and named the same change as what it repairs</td>"
                      "<td class=\"num\">1 of 1 (100%)</td>", page)
        self.assertEqual(page.count('<article class="card">'), 1)
        self.assertEqual(len(printed["events_with_numbers"]), 1)
        self.assertEqual(outside_resources(page), [])

    def test_text_from_the_repository_cannot_become_markup(self):
        self.classify_everything()
        printed, page = render(self, self.data, "--weights", self.weights)
        for raw in ("<script>alert(1)", "<img src=x", "<b>4</b>", "<model>"):
            self.assertNotIn(raw, page)
        self.assertIn("&lt;img src=x onerror=alert(2)&gt; review rule", page)
        self.assertIn("Claude &quot;Opus&quot; &lt;b&gt;4&lt;/b&gt;", page)
        self.assertIn("cheap &lt;model&gt;", page)

    def test_before_the_diff_pass_and_with_no_comment_classified(self):
        printed, page = render(self, self.data, "--weights", self.weights)
        self.assertNotIn('aria-label="First-draft quality"', page)
        self.assertNotIn("How far the classification can be trusted", page)
        self.assertIn("<b>0%</b><span>of review comments have a severity</span>", page)
        self.assertIn("Review comments were not classified, so first-draft quality and review points are not computed.", page)
        self.assertIn("1 of 1 fixes were classified without reading their diff.", page)
        self.assertEqual(outside_resources(page), [])

    def test_with_the_usual_thresholds_a_short_history_has_nothing_to_show_and_says_so(self):
        printed, page = render(self, self.data)
        self.assertEqual(printed["events_with_numbers"], [])
        self.assertIn("No event was followed by a visible change.", page)
        self.assertIn("not enough changes to compare (2 before, 1 after; at least 30 needed on each side)", page)
        self.assertIn("Nobody has enough changes.", page)
        self.assertEqual(printed["whole_history"]["features_that_needed_a_fix_within_days"]["30"],
                         {"rate": None, "features": 1})   # one feature watched that long: too few for a rate
        self.assertIn('<span class="label">Features that needed a fix within 30 days</span>'
                      '<span class="value">not known yet</span><span class="sub">of 1 features watched that long</span>', page)


class AlmostNothing(helpers.Case):
    def test_one_commit_nothing_classified_no_events_no_provider(self):
        history = helpers.History(os.path.join(self.tmp, "my project"))
        history.commit("start", {"a.py": lines("a")})
        history.build()
        data = os.path.join(self.tmp, "data")
        helpers.collect(data, history.path)
        printed, page = render(self, data)
        self.assertEqual(printed["whole_history"]["features"], 0)
        self.assertEqual(printed["events_with_numbers"], [])
        self.assertIn("<h1>10x or not: my project</h1>", page)
        self.assertIn("0 events: 0 major, 0 minor, 0 uncertain.", page)
        self.assertIn("1 of 1 changes (100%) count as neutral because their type is unclear: 1 were never classified", page)
        self.assertIn("<b>100%</b><span>of changes have no clear type (neutral)</span>", page)
        self.assertIn("<b>–</b><span>of review comments have a severity</span>", page)
        self.assertIn('<span class="label">Fixes merged</span><span class="value">0</span>'
                      '<span class="sub">– for every feature</span>', page)
        self.assertIn("No event was followed by a visible change.", page)
        self.assertIn("Nobody has enough changes.", page)
        self.assertNotIn("Events with no visible change", page)
        self.assertNotIn("Some events are marked uncertain.", page)
        self.assertEqual(outside_resources(page), [])
        self.assertTrue(page.rstrip().endswith("</html>"))

    def test_a_history_limited_to_a_period_says_so(self):
        history = helpers.History(os.path.join(self.tmp, "repo"))
        history.commit("old", {"a.py": lines("a")}, date=at(0))
        history.commit("new", {"b.py": lines("b")}, date=at(100))
        history.build()
        data = os.path.join(self.tmp, "data")
        helpers.collect(data, history.path, "--since", day(50))
        printed, page = render(self, data)
        self.assertIn("The analysis is limited to work merged from %s on." % day(50), " ".join(printed["recognized"]))
        self.assertIn("<b>Growth since %s</b>" % day(50), page)
        self.assertNotIn("<b>Project size</b>", page)
        # The count of commits is of the whole history; the dates are of what was analyzed.
        self.assertEqual(printed["recognized"][0], "2 commits on main in its whole history; the changes analyzed "
                         "were merged from %s to %s." % (day(100), day(100)))


class Anonymized(helpers.Case):
    """The comparison history written for others to see: Ana and Bora must not appear in any form."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.repo, cls.data = helpers.comparison_history(cls.class_tmp.name)
        helpers.comparison_events(cls.data)
        for when, title, extra in ((30, "Bora joined", ["--type", "person_joined", "--subject", "Bora"]),
                                   (40, "ana@example.com takes over reviews from Bora", ["--type", "process"])):
            quiet(events.main, ["add", "--data", cls.data, "--date", day(when), "--title", title] + extra)
        quiet(score.main, ["--data", cls.data])
        cls.plain_out = os.path.join(cls.class_tmp.name, "plain.html")
        _, cls.plain_printed = quiet(report.main, ["--data", cls.data, "--out", cls.plain_out])
        cls.plain = helpers.read(cls.plain_out)
        cls.pages = os.path.join(cls.class_tmp.name, "pages")
        os.makedirs(cls.pages)
        cls.out = os.path.join(cls.pages, "example.html")
        cls.code, cls.printed = quiet(report.main, ["--data", cls.data, "--out", cls.out, "--anonymize"])
        cls.page = helpers.read(cls.out)

    def identities(self):
        found = set()
        for sql in ("SELECT author FROM units", "SELECT login FROM units", "SELECT author_name FROM commits",
                    "SELECT author_email FROM commits"):
            found.update(row[0] for row in helpers.rows(self.data, sql) if row[0])
        return found

    def test_no_name_login_or_email_from_the_data_is_in_the_page(self):
        identities = self.identities()
        self.assertLessEqual({"Ana", "Bora", "ana@example.com", "bora@example.com"}, identities)
        for identity in identities:
            pattern = re.compile(r"(?<![\w-])%s(?![\w-])" % re.escape(identity), re.IGNORECASE)
            # The plain report does name them, so the search below can find a name when there is one.
            if "@" not in identity:
                self.assertRegex(self.plain, pattern)
            self.assertNotRegex(self.page, pattern)
        self.assertNotIn("example.com", self.page)

    def test_people_are_labelled_by_volume_and_the_same_everywhere(self):
        self.assertEqual(self.code, 0)
        self.assertTrue(self.printed["anonymized"])
        self.assertIn("<td>Contributor A</td>", self.page)
        self.assertIn("<td>Contributor B</td>", self.page)
        self.assertNotIn("Contributor C", self.page)
        # Bora, by name in the title and as the subject of the event, and Ana by her address in free text.
        who = re.search(r"(Contributor [AB]) joined", self.page).group(1)
        other = "Contributor B" if who == "Contributor A" else "Contributor A"
        self.assertIn("%s takes over reviews from %s" % (other, who), self.page)
        self.assertIn("People are not named in this report", self.page)
        self.assertNotIn("People are not named in this report", self.plain)

    def test_numbers_for_the_team_do_not_change(self):
        for key in ("headline", "whole_history", "recognized", "not_recognized_or_missing"):
            self.assertEqual(self.printed[key], self.plain_printed[key])
        boxes = re.compile(r'<div class="tiles three">.*?</div><p class="meta">', re.DOTALL)
        self.assertEqual(boxes.search(self.page).group(0), boxes.search(self.plain).group(0))
        self.assertEqual(re.findall(r"<polyline[^>]*>", self.page), re.findall(r"<polyline[^>]*>", self.plain))

    def test_single_changes_are_not_listed(self):
        self.assertIn("Changes that lost the most lines to repairs", self.plain)
        self.assertNotIn("Changes that lost the most lines to repairs", self.page)

    def test_the_folder_the_repository_was_in_is_not_given_away(self):
        self.assertNotIn(os.path.dirname(self.repo), self.page)
        self.assertEqual(outside_resources(self.page), [])

    def test_labels_run_past_the_alphabet(self):
        self.assertEqual([report.label(i) for i in (0, 25, 26, 27, 701, 702)],
                         ["Contributor " + x for x in ("A", "Z", "AA", "AB", "ZZ", "AAA")])

    def test_a_name_that_is_also_a_word_of_the_report_does_not_garble_it(self):
        results = helpers.load(os.path.join(self.data, "results.json"))
        results["people"].append(dict(results["people"][0], person="commit", units=1))
        out = report.anonymize(results)
        self.assertEqual(out["findings"], results["findings"])
        self.assertNotIn("commit", [p["person"] for p in out["people"]])

    def test_the_index_lists_anonymized_reports_and_refuses_the_others(self):
        code, printed = quiet(pages.main, ["--pages", self.pages])
        self.assertEqual((code, printed["reports"]), (0, ["example.html"]))
        index = helpers.read(os.path.join(self.pages, "index.html"))
        results = helpers.load(os.path.join(self.data, "results.json"))
        self.assertIn('<a href="example.html">repo</a></td><td>%s to %s</td><td>%s</td>' % (
            results["first"], results["last"], results["generated"]), index)
        # Running it again does not list the index itself.
        self.assertEqual(quiet(pages.main, ["--pages", self.pages])[1]["reports"], ["example.html"])
        folder = os.path.join(self.tmp, "pages")
        os.makedirs(folder)
        with open(self.plain_out, encoding="utf-8") as source, open(os.path.join(folder, "named.html"), "w", encoding="utf-8") as copy:
            copy.write(source.read())
        code, printed = quiet(pages.main, ["--pages", folder])
        self.assertEqual((code, printed["names_people"]), (1, ["named.html"]))
        self.assertFalse(os.path.exists(os.path.join(folder, "index.html")))


if __name__ == "__main__":
    unittest.main()
