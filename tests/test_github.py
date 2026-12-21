"""collect_github.py without a network: the function that sends the request is replaced by canned pages."""

import os
import unittest

import helpers
from helpers import at, collect_prs, comment, pull_request, review, rows, thread

import collect_github  # noqa: E402  (helpers puts tools/ on the path)

SHA = "a" * 40


class WhoWroteIt(unittest.TestCase):
    def test_a_person(self):
        self.assertEqual(collect_github.who({"author": {"login": "ana", "__typename": "User"}}), ("ana", 0))

    def test_an_app_account_by_its_type_or_by_its_name(self):
        self.assertEqual(collect_github.who({"author": {"login": "devin-ai-integration", "__typename": "Bot"}}),
                         ("devin-ai-integration", 1))
        self.assertEqual(collect_github.who({"author": {"login": "copilot[bot]", "__typename": "User"}}),
                         ("copilot[bot]", 1))
        self.assertEqual(collect_github.who({"author": {"login": "codecov-commenter", "__typename": "User"}}),
                         ("codecov-commenter", 1))

    def test_a_deleted_account_is_ghost_and_not_an_app(self):
        self.assertEqual(collect_github.who({"author": None}), ("ghost", 0))
        self.assertEqual(collect_github.who(None), ("ghost", 0))


class Collect(helpers.Case):
    def setUp(self):
        super().setUp()
        self.data = os.path.join(self.tmp, "data")

    def test_every_page_is_fetched_and_stored(self):
        first = [pull_request(n, "%040d" % n, "change %d" % n) for n in (1, 2)]
        second = [pull_request(3, "%040d" % 3, "change 3")]
        code, out, github = collect_prs(self.data, first, second)
        self.assertEqual(code, 0)
        self.assertEqual((out["ok"], out["pull_requests"]), (True, 3))
        self.assertEqual(rows(self.data, "SELECT number, kind, title FROM units ORDER BY number"),
                         [(1, "pr", "change 1"), (2, "pr", "change 2"), (3, "pr", "change 3")])
        # The second request continues from where the first page ended.
        self.assertEqual(len(github.calls), 2)
        self.assertNotIn("cursor", github.calls[0][1])
        self.assertNotIn("after:", github.calls[0][0])
        self.assertEqual(github.calls[1][1], {"owner": "o", "name": "r", "cursor": "1"})
        self.assertIn("after:$cursor", github.calls[1][0])
        self.assertIn("direction:ASC", github.calls[0][0])
        self.assertEqual(helpers.meta(self.data, "provider"),
                         {"provider": "github", "owner": "o", "name": "r", "pull_requests": 3, "truncated": {},
                          "since": None})

    def test_a_pull_request_is_stored_with_its_commits_issues_and_labels(self):
        pr = pull_request(7, SHA, "Add login", author="ana", created=at(0, 8), merged=at(2, 10), body=None,
                          commits=[("c1", at(0, 9)), ("c2", at(1, 9))], issues=[41, 42], labels=["bug", "auth"])
        collect_prs(self.data, [pr])
        self.assertEqual(
            rows(self.data, "SELECT kind, number, title, body, url, login, author, author_is_bot, created_at,"
                            " merged_at, base, issues, labels, landed FROM units"),
            [("pr", 7, "Add login", "", "https://github.com/o/r/pull/7", "ana", "ana", 0, at(0, 8), at(2, 10),
              "main", "[41, 42]", '["bug", "auth"]', 0)])
        self.assertEqual(rows(self.data, "SELECT sha, date FROM pr_commits ORDER BY rowid"),
                         [(SHA, "merge"), ("c1", at(0, 9)), ("c2", at(1, 9)), (None, "count:2")])

    def test_reviews_and_comments_by_people_and_by_app_accounts(self):
        pr = pull_request(
            7, SHA, "Add login", author="ana", created=at(0, 8), merged=at(3, 10),
            commits=[("c1", at(0, 9)), ("c2", at(2, 9))],
            reviews=[review("bora", "CHANGES_REQUESTED", at(1, 9), "This needs another look"),
                     review("bora", "APPROVED", at(2, 12), ""),
                     review("copilot-pull-request-reviewer", "COMMENTED", at(1, 10), "Automated summary", bot=True)],
            threads=[thread("app.py", 12, [comment("bora", at(1, 9), "  off by one here  "),
                                           comment("ana", at(2, 10), "done")]),
                     thread("old.py", None, [comment("coderabbitai", at(1, 11), "Consider a guard", bot=True)],
                            original_line=30)],
            comments=[comment("cira", at(0, 12), "What about the mobile app?"),
                      comment("codecov-commenter", at(0, 13), "Coverage went down"),
                      comment(None, at(1, 8), "I had the same problem"),
                      comment("bora", at(2, 13), "   ")])
        code, out, _ = collect_prs(self.data, [pr])
        self.assertEqual((out["reviews"], out["comments"]), (3, 8))
        self.assertEqual(rows(self.data, "SELECT author, is_bot, state, submitted_at FROM reviews ORDER BY submitted_at"),
                         [("bora", 0, "CHANGES_REQUESTED", at(1, 9)),
                          ("copilot-pull-request-reviewer", 1, "COMMENTED", at(1, 10)),
                          ("bora", 0, "APPROVED", at(2, 12))])
        # followed_by_commit: a commit was pushed after the comment and before the merge (c2, on day 2).
        self.assertEqual(
            rows(self.data, "SELECT kind, author, is_bot, created_at, path, line, body, followed_by_commit"
                            " FROM comments ORDER BY kind, created_at, author"),
            [("conversation", "cira", 0, at(0, 12), None, None, "What about the mobile app?", 1),
             ("conversation", "codecov-commenter", 1, at(0, 13), None, None, "Coverage went down", 1),
             ("conversation", "ghost", 0, at(1, 8), None, None, "I had the same problem", 1),
             ("inline", "bora", 0, at(1, 9), "app.py", 12, "off by one here", 1),
             ("inline", "coderabbitai", 1, at(1, 11), "old.py", 30, "Consider a guard", 1),
             ("inline", "ana", 0, at(2, 10), "app.py", 12, "done", 0),
             # A review with text is also a comment; an approval without text is not.
             ("review", "bora", 0, at(1, 9), None, None, "This needs another look", 1),
             ("review", "copilot-pull-request-reviewer", 1, at(1, 10), None, None, "Automated summary", 1)])

    def test_a_commit_pushed_after_the_merge_does_not_make_a_comment_followed(self):
        pr = pull_request(7, SHA, "Add login", created=at(0, 8), merged=at(3, 10),
                          commits=[("c1", at(0, 9)), ("late", at(4, 9))],
                          comments=[comment("bora", at(1, 9), "please rename this")])
        collect_prs(self.data, [pr])
        self.assertEqual(rows(self.data, "SELECT followed_by_commit FROM comments"), [(0,)])

    def test_a_pull_request_opened_by_an_app_account_belongs_to_the_account(self):
        collect_prs(self.data, [
            pull_request(1, SHA, "Fix the parser", author="devin-ai-integration", bot=True),
            pull_request(2, "b" * 40, "Bump lodash", author="dependabot", bot=True),
            pull_request(3, "c" * 40, "By a person", author="ana"),
            pull_request(4, "d" * 40, "By a deleted account", author=None)])
        self.assertEqual(rows(self.data, "SELECT number, login, author, author_is_bot FROM units ORDER BY number"),
                         [(1, "devin-ai-integration", "devin-ai-integration", 1), (2, "dependabot", "dependabot", 1),
                          (3, "ana", "ana", 0), (4, "ghost", "ghost", 0)])

    def test_very_long_pull_requests_are_reported_as_read_in_part(self):
        long_one = pull_request(1, SHA, "Huge", totals={"commits": 101, "reviews": 51, "reviewThreads": 51, "comments": 31})
        at_the_limit = pull_request(2, "b" * 40, "Large", totals={"commits": 100, "reviews": 50, "reviewThreads": 50,
                                                                 "comments": 30})
        many_comments = pull_request(3, "c" * 40, "Chatty", totals={"comments": 200})
        code, out, _ = collect_prs(self.data, [long_one, at_the_limit, many_comments])
        expected = {"commits": 1, "reviews": 1, "reviewThreads": 1, "comments": 2}
        self.assertEqual(out["truncated"], expected)
        self.assertEqual(helpers.meta(self.data, "provider")["truncated"], expected)
        # The real number of commits is kept, so that a rebase merge can be followed back that far.
        self.assertEqual(rows(self.data, "SELECT date FROM pr_commits WHERE date LIKE 'count:%' ORDER BY unit_id"),
                         [("count:101",), ("count:100",), ("count:1",)])

    def test_a_repository_without_merged_pull_requests(self):
        code, out, _ = collect_prs(self.data, [])
        self.assertEqual((code, out["ok"], out["pull_requests"]), (0, True, 0))

    def test_an_api_error_is_reported_and_keeps_what_was_there_before(self):
        collect_prs(self.data, [pull_request(1, SHA, "kept", comments=[comment("bora", at(0, 9), "hm")])])
        helpers.answer(self.data, self.tmp, [helpers.unit(helpers.unit_ids(self.data)["kept"], "feature")])

        code, out, github = collect_prs(self.data, "HTTP 502: Bad Gateway")
        self.assertEqual(code, 1)
        self.assertEqual(out, {"ok": False, "error": "GitHub request failed: HTTP 502: Bad Gateway", "fetched": 0})
        self.assertEqual(len(github.calls), 4)   # tried again before giving up
        self.assertEqual(rows(self.data, "SELECT number, title FROM units"), [(1, "kept")])
        self.assertEqual(rows(self.data, "SELECT COUNT(*) FROM comments"), [(1,)])
        self.assertEqual(rows(self.data, "SELECT COUNT(*) FROM unit_class"), [(1,)])

    def test_an_error_on_a_later_page_stores_nothing_of_the_earlier_ones(self):
        collect_prs(self.data, [pull_request(1, SHA, "old")])
        code, out, _ = collect_prs(self.data, [pull_request(1, SHA, "old"), pull_request(2, "b" * 40, "new")],
                                   "rate limited")
        self.assertEqual((code, out["ok"], out["fetched"]), (1, False, 2))
        self.assertIn("rate limited", out["error"])
        self.assertEqual(rows(self.data, "SELECT number, title FROM units"), [(1, "old")])
        self.assertEqual(helpers.meta(self.data, "provider")["pull_requests"], 1)

    def test_a_repository_that_is_not_visible_is_an_error(self):
        code, out, _ = collect_prs(self.data, None)
        self.assertEqual((code, out), (1, {"ok": False, "error": "GitHub request failed: no data", "fetched": 0}))

    def test_one_failed_request_is_tried_again(self):
        answers = iter(["secondary rate limit", [pull_request(1, SHA, "made it")]])
        code, out, github = collect_prs(self.data, lambda: next(answers))
        self.assertEqual((code, out["pull_requests"]), (0, 1))
        self.assertEqual(len(github.calls), 2)
        self.assertEqual(github.sleeps, 1)

    def test_running_again_replaces_what_was_fetched(self):
        pr = pull_request(1, SHA, "first title", reviews=[review("bora", "APPROVED", at(0, 9), "ok")],
                          comments=[comment("bora", at(0, 9), "hm")])
        collect_prs(self.data, [pr])
        unit = helpers.unit_ids(self.data)["first title"]
        comment_id = rows(self.data, "SELECT id FROM comments WHERE kind='conversation'")[0][0]
        helpers.answer(self.data, self.tmp, [helpers.unit(unit, "feature"),
                                             {"id": comment_id, "severity": "bug", "confidence": 0.9}])

        code, out, _ = collect_prs(self.data, [dict(pr, title="second title"), pull_request(2, "b" * 40, "another")])
        self.assertEqual((code, out["pull_requests"], out["reviews"], out["comments"]), (0, 2, 1, 2))
        self.assertEqual(rows(self.data, "SELECT number, title FROM units ORDER BY number"),
                         [(1, "second title"), (2, "another")])
        # AGENT.md: "Running collect_github.py again discards earlier classifications."
        self.assertEqual(rows(self.data, "SELECT COUNT(*) FROM unit_class"), [(0,)])
        self.assertEqual(rows(self.data, "SELECT COUNT(*) FROM comment_class"), [(0,)])

    def test_units_that_did_not_come_from_github_survive_a_second_run(self):
        history = helpers.History(os.path.join(self.tmp, "repo"))
        history.commit("pushed directly", {"a.py": helpers.lines("a")})
        history.build()
        helpers.collect(self.data, history.path)
        direct = helpers.unit_ids(self.data)["pushed directly"]
        helpers.answer(self.data, self.tmp, [helpers.unit(direct, "feature")])
        collect_prs(self.data, [pull_request(1, SHA, "from github")])
        self.assertEqual(rows(self.data, "SELECT kind, title FROM units ORDER BY id"),
                         [("direct", "pushed directly"), ("pr", "from github")])
        self.assertEqual(rows(self.data, "SELECT unit_id FROM unit_class"), [(direct,)])

    def test_since_keeps_what_merged_in_the_period_and_stops_at_what_is_too_old_to_matter(self):
        newest = [pull_request(9, SHA, "merged in the period", created=at(200, 8), merged=at(210)),
                  pull_request(8, "b" * 40, "opened long before, merged in the period", created=at(100), merged=at(205)),
                  pull_request(7, "c" * 40, "merged the day before", created=at(190), merged=at(199))]
        # Opened more than 180 days before the period: nothing older can have merged in it.
        ancient = [pull_request(2, "d" * 40, "ancient", created=at(10), merged=at(12)),
                   pull_request(1, "e" * 40, "more ancient", created=at(5), merged=at(6))]
        never_asked_for = [pull_request(0, "f" * 40, "must not be fetched")]
        code, out, github = collect_prs(self.data, newest, ancient, never_asked_for, since=helpers.day(200))
        self.assertEqual((code, out["pull_requests"]), (0, 2))
        self.assertEqual(rows(self.data, "SELECT number FROM units ORDER BY number"), [(8,), (9,)])
        self.assertEqual(len(github.calls), 2)
        self.assertIn("direction:DESC", github.calls[0][0])
        self.assertEqual(helpers.meta(self.data, "provider")["since"], helpers.day(200))

    def test_since_includes_the_day_itself(self):
        pr = pull_request(1, SHA, "on the day", created=at(199), merged=helpers.day(200) + "T00:00:00Z")
        code, out, _ = collect_prs(self.data, [pr], since=helpers.day(200))
        self.assertEqual(out["pull_requests"], 1)

    def test_running_again_also_discards_what_each_fix_was_said_to_repair(self):
        collect_prs(self.data, [pull_request(1, SHA, "feature"), pull_request(2, "b" * 40, "fix")])
        ids = helpers.unit_ids(self.data)
        helpers.execute(self.data, "INSERT INTO edges(src, dst, path, lines) VALUES (?,?,?,?)",
                        (ids["fix"], ids["feature"], "a.py", 3))
        code, out = helpers.answer(self.data, self.tmp, [helpers.unit(ids["fix"], "fix", repairs=[ids["feature"]])],
                                   depth="diff")
        self.assertEqual(out["stored"]["repairs"], 1)
        collect_prs(self.data, [pull_request(1, SHA, "feature"), pull_request(2, "b" * 40, "fix")])
        self.assertEqual(rows(self.data, "SELECT COUNT(*) FROM unit_class"), [(0,)])
        self.assertEqual(rows(self.data, "SELECT src, dst FROM repairs"), [])


class WhichCommitsBelongToAPullRequest(helpers.Case):
    """collect_git.py reads what collect_github.py stored: the two together decide the units."""

    def setUp(self):
        super().setUp()
        self.data = os.path.join(self.tmp, "data")
        self.history = helpers.History(os.path.join(self.tmp, "repo"))

    def units(self):
        return rows(self.data, "SELECT kind, number, title, author, landed, added FROM units ORDER BY merged_at, id")

    def test_a_squash_merge_is_one_commit(self):
        h = self.history
        h.commit("Add a (#1)", {"a.py": helpers.lines("a")}, name="Ana Anic", date=at(0))
        h.commit("Fix a (#2)", {"a.py": helpers.lines("fixed", 3) + helpers.lines("a")[3:]}, name="Bora", date=at(5))
        shas = h.build()
        collect_prs(self.data, [pull_request(1, shas[0], "Add a", author="ana", merged=at(0)),
                                pull_request(2, shas[1], "Fix a", author="bora", created=at(4), merged=at(5))])
        code, out = helpers.collect(self.data, h.path)
        self.assertEqual(out["units_landed"], {"pr": 2})
        # The pull request's account is the author, not the name on the commit.
        self.assertEqual(self.units(), [("pr", 1, "Add a", "ana", 1, 10), ("pr", 2, "Fix a", "bora", 1, 3)])
        self.assertEqual(rows(self.data, "SELECT s.number, d.number, e.lines FROM edges e JOIN units s ON s.id=e.src"
                                         " JOIN units d ON d.id=e.dst"), [(2, 1, 3)])

    def test_a_merge_commit_brings_in_the_commits_of_its_branch(self):
        h = self.history
        base = h.commit("start", {"a.py": helpers.lines("a")}, date=at(0))
        one = h.commit("part one", {"b.py": helpers.lines("b")}, name="Bora", date=at(1), parents=[base])
        two = h.commit("part two", {"c.py": helpers.lines("c", 5)}, name="Bora", date=at(2), parents=[one])
        merge = h.commit("Merge pull request #5", {"b.py": helpers.lines("b"), "c.py": helpers.lines("c", 5)},
                         date=at(3), parents=[base, two])
        shas = h.build()
        collect_prs(self.data, [pull_request(5, shas[merge], "Add b and c", author="bora", created=at(1), merged=at(3),
                                             commits=[(shas[one], at(1)), (shas[two], at(2))])])
        code, out = helpers.collect(self.data, h.path)
        self.assertEqual(out["units_landed"], {"direct": 1, "pr": 1})
        self.assertEqual(self.units(), [("direct", None, "start", "Ana", 1, 10), ("pr", 5, "Add b and c", "bora", 1, 15)])

    def test_a_merge_without_a_pull_request_is_a_unit_of_its_own(self):
        h = self.history
        base = h.commit("start", {"a.py": helpers.lines("a")}, date=at(0))
        side = h.commit("side work", {"b.py": helpers.lines("b")}, name="Bora", date=at(1), parents=[base])
        h.commit("Merge branch 'side'", {"b.py": helpers.lines("b")}, date=at(3), parents=[base, side])
        h.build()
        code, out = helpers.collect(self.data, h.path)
        self.assertEqual(out["units_landed"], {"direct": 1, "merge": 1})
        # The work is attributed to whoever wrote the lines, not to whoever pressed merge.
        self.assertEqual(self.units(), [("direct", None, "start", "Ana", 1, 10),
                                        ("merge", None, "Merge branch 'side'", "Bora", 1, 10)])

    def test_a_rebase_merge_is_followed_back_for_as_many_commits_as_the_pull_request_had(self):
        h = self.history
        h.commit("pushed directly", {"a.py": helpers.lines("a")}, date=at(0))
        h.commit("part one", {"b.py": helpers.lines("b")}, name="Bora", date=at(5, 9))
        h.commit("part two", {"c.py": helpers.lines("c", 5)}, name="Bora", date=at(5, 10))
        h.commit("part three", {"d.py": helpers.lines("d", 2)}, name="Bora", date=at(5, 11))
        h.commit("Add e (#10)", {"e.py": helpers.lines("e", 4)}, name="Bora", date=at(6))
        shas = h.build()
        collect_prs(self.data, [
            # The branch's own commits were rewritten on the way in: only their number is known.
            pull_request(9, shas[3], "Add b, c and d", author="bora", created=at(4), merged=at(5, 11),
                         commits=[("x1", at(4, 9)), ("x2", at(4, 10)), ("x3", at(4, 11))]),
            # Squashed: five commits on the branch, one on main, named after the pull request.
            pull_request(10, shas[4], "Add e", author="bora", created=at(5, 12), merged=at(6), totals={"commits": 5})])
        code, out = helpers.collect(self.data, h.path)
        self.assertEqual(self.units(), [("direct", None, "pushed directly", "Ana", 1, 10),
                                        ("pr", 9, "Add b, c and d", "bora", 1, 17), ("pr", 10, "Add e", "bora", 1, 4)])

    def test_reformatting_commits_named_in_the_repository_are_not_blamed(self):
        h = self.history
        original = helpers.lines("a")
        h.commit("add a", {"a.py": original}, date=at(0))
        reformatted = h.commit("reformat", {"a.py": [line.upper() for line in original]}, name="Bora", date=at(5))
        h.build()
        h2 = helpers.History(os.path.join(self.tmp, "repo2"))
        h2.commit("add a", {"a.py": original}, date=at(0))
        h2.commit("reformat", {"a.py": [line.upper() for line in original]}, name="Bora", date=at(5))
        h2.commit("ignore the reformat", {".git-blame-ignore-revs": h.shas[reformatted] + "\n"}, name="Bora", date=at(6))
        h2.commit("fix a", {"a.py": ["FIXED"] + [line.upper() for line in original][1:]}, name="Cira", date=at(10))
        self.assertEqual(h2.build()[1], h.shas[reformatted])   # the same commit in both histories
        helpers.collect(self.data, h2.path)
        # The fixed line is Ana's, not the reformatter's.
        self.assertIn(("Cira", "Ana", 1), rows(self.data, "SELECT s.author, d.author, e.lines FROM edges e"
                                                          " JOIN units s ON s.id=e.src JOIN units d ON d.id=e.dst"))
        self.assertNotIn(("Cira", "Bora", 1), rows(self.data, "SELECT s.author, d.author, e.lines FROM edges e"
                                                              " JOIN units s ON s.id=e.src JOIN units d ON d.id=e.dst"))

    def test_a_pull_request_whose_commits_never_reached_the_branch_is_left_out_and_counted(self):
        h = self.history
        h.commit("Add a (#1)", {"a.py": helpers.lines("a")}, date=at(0))
        shas = h.build()
        collect_prs(self.data, [pull_request(1, shas[0], "Add a"),
                                pull_request(2, "f" * 40, "Merged into a release branch", created=at(1), merged=at(2))])
        code, out = helpers.collect(self.data, h.path)
        self.assertEqual(out["pull_requests_not_landed"], 1)
        self.assertEqual(out["units_landed"], {"pr": 1})
        self.assertEqual(helpers.meta(self.data, "git")["prs_not_landed"], 1)

    def test_one_persons_commits_close_together_are_one_unit_and_a_pause_starts_the_next(self):
        h = self.history
        h.commit("morning", {"a.py": helpers.lines("a")}, date=at(0, 9))
        h.commit("afternoon", {"b.py": helpers.lines("b")}, date=at(0, 16))
        h.commit("someone else", {"c.py": helpers.lines("c")}, name="Bora", date=at(0, 17))
        h.commit("next day", {"d.py": helpers.lines("d")}, date=at(1, 9))
        h.build()
        helpers.collect(self.data, h.path)
        self.assertEqual(self.units(), [("direct", None, "morning (and 1 more commits)", "Ana", 1, 20),
                                        ("direct", None, "someone else", "Bora", 1, 10),
                                        ("direct", None, "next day", "Ana", 1, 10)])

    def test_since_measures_only_the_period_but_still_knows_whose_lines_were_replaced(self):
        h = self.history
        h.commit("old feature", {"a.py": helpers.lines("a")}, date=at(0))
        h.commit("fix in the period", {"a.py": helpers.lines("fixed", 2) + helpers.lines("a")[2:]}, name="Bora", date=at(100))
        h.build()
        code, out = helpers.collect(self.data, h.path, "--since", helpers.day(50))
        self.assertEqual(out["units_landed"], {"direct": 1})
        self.assertEqual(self.units(), [("direct", None, "fix in the period", "Bora", 1, 2)])
        # The old change is not a unit, so there is nothing for the fix to count against.
        self.assertEqual(out["edges"], 0)
        self.assertEqual(rows(self.data, "SELECT lines FROM replaced"), [(2,)])


if __name__ == "__main__":
    unittest.main()
