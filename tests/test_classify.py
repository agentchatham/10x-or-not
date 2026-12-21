"""classify.py: what is handed to a model, what is settled without one, and what is taken back."""

import contextlib
import io
import os
import unittest

import helpers
from helpers import at, comment, lines, pull_request, quiet, rows, thread, unit

import classify  # noqa: E402  (helpers puts tools/ on the path)


def items_of(paths):
    return {item["id"]: item for path in paths for item in helpers.load(path)["items"]}


class WhatTheTitleAndTheFilesSay(unittest.TestCase):
    def prior(self, title, paths=("app.py",), author="Ana", added=10, deleted=0):
        return classify.prior({"title": title, "author": author, "added": added, "deleted": deleted}, list(paths))

    def test_sure_enough_to_need_no_model(self):
        self.assertEqual(self.prior('Revert "Add login"'), ("revert", 0.95, "title says revert"))
        self.assertEqual(self.prior("Bump lodash from 4.17.20 to 4.17.21"), ("chore", 0.95, "dependency update"))
        self.assertEqual(self.prior("Anything at all", author="renovate[bot]"), ("chore", 0.95, "dependency update"))
        self.assertEqual(self.prior("Release 2.0"), ("chore", 0.9, "release bookkeeping"))
        self.assertEqual(self.prior("Explain the setup", paths=("README.md", "docs/setup.png")),
                         ("chore", 0.9, "documentation only"))
        self.assertEqual(self.prior("Whatever", added=0), ("chore", 1.0, "no countable lines"))
        for prefix in ("chore", "docs", "ci", "build", "style", "test"):
            self.assertGreaterEqual(self.prior(prefix + ": something")[1], classify.SURE, prefix)

    def test_a_title_prefix_for_a_feature_or_a_fix_is_only_a_hint(self):
        self.assertEqual(self.prior("feat(search): add filters"), ("feature", 0.7, "title prefix 'feat'"))
        self.assertEqual(self.prior("fix!: crash on empty input"), ("fix", 0.7, "title prefix 'fix'"))
        self.assertLess(self.prior("refactor: split the parser")[1], classify.SURE)

    def test_no_guess_when_nothing_says_anything(self):
        self.assertIsNone(self.prior("Make it faster"))
        self.assertIsNone(self.prior("Reverting is hard: a story"))
        # One code file among the documentation is enough to need a look.
        self.assertIsNone(self.prior("Explain the setup", paths=("README.md", "setup.py")))


class Export(helpers.Case):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        folder = cls.class_tmp.name
        history = helpers.History(os.path.join(folder, "repo"))
        cls.template = os.path.join(folder, "data")
        search = lines("s")
        history.commit("feat: add search (#1)", {"search.py": search}, date=at(0))
        history.commit('Revert "Add banner" (#2)', {"banner.py": lines("b")}, date=at(1))
        history.commit("Update lodash to v2 (#3)", {"requirements.in": lines("dep", 3)}, name="dependabot[bot]", date=at(2))
        history.commit("Explain the setup (#4)", {"docs/setup.md": lines("d"), "README.md": lines("r")}, date=at(3))
        history.commit("Update the lockfile", {"package-lock.json": lines("lock")}, date=at(4))
        history.commit("chore: tidy imports", {"tidy.py": lines("t")}, date=at(5))
        history.commit("fix: search crashes on empty input (#7)", {"search.py": lines("fixed", 3) + search[3:]},
                       name="Bora", date=at(6))
        history.commit("Make it faster (#8)", {"fast.py": lines("f")}, date=at(7))
        shas = history.build()
        helpers.collect_prs(cls.template, [
            pull_request(1, shas[0], "feat: add search", merged=at(0), body="Adds search."),
            pull_request(2, shas[1], 'Revert "Add banner"', created=at(1, 8), merged=at(1)),
            pull_request(3, shas[2], "Update lodash to v2", author="dependabot", bot=True, created=at(2, 8), merged=at(2)),
            pull_request(4, shas[3], "Explain the setup", created=at(3, 8), merged=at(3)),
            pull_request(
                7, shas[6], "fix: search crashes on empty input", author="bora", created=at(5, 8), merged=at(6),
                body="B" * 2000, commits=[("c1", at(5, 9)), ("c2", at(5, 20))],
                threads=[thread("search.py", 2, [comment("ana", at(5, 10), "This misses the None case")]),
                         thread("search.py", 4, [comment("coderabbitai", at(5, 14), "Potential issue: unchecked index", bot=True)]),
                         thread("search.py", 6, [comment("bora", at(5, 22), "left a TODO here")])],
                comments=[comment("bora", at(5, 11), "/review"),
                          comment("ana", at(5, 12), "recheck"),
                          comment("cira", at(5, 13), "I have read the CLA Document and I hereby sign the CLA"),
                          comment("ana", at(5, 15), "x" * 600),
                          comment("ana", at(5, 21), "Looks good now")]),
            pull_request(8, shas[7], "Make it faster", created=at(7, 8), merged=at(7)),
        ])
        helpers.collect(cls.template, history.path)

    def setUp(self):
        super().setUp()
        self.data = helpers.copy_data(self.template, self.tmp)
        self.out = os.path.join(self.tmp, "batches")
        self.ids = helpers.unit_ids(self.data)

    def export(self, *extra):
        code, out = quiet(classify.main, ["export", "--data", self.data, "--out", self.out] + list(extra))
        self.assertEqual(code, 0)
        return out

    def test_what_needs_no_model_is_settled_and_the_rest_is_written(self):
        out = self.export()
        self.assertEqual((out["units_total"], out["units_settled_without_a_model"], out["units_to_classify"]), (8, 5, 3))
        settled = {title: (parts, confidence, summary) for title, parts, confidence, summary in rows(
            self.data, "SELECT u.title, c.parts, c.confidence, c.summary FROM unit_class c JOIN units u ON u.id=c.unit_id"
                       " WHERE c.source='prior' AND c.confidence >= 0.8")}
        self.assertEqual(settled, {
            'Revert "Add banner"': ('{"revert": 1.0}', 0.95, "title says revert"),
            "Update lodash to v2": ('{"chore": 1.0}', 0.95, "dependency update"),
            "Explain the setup": ('{"chore": 1.0}', 0.9, "documentation only"),
            "Update the lockfile": ('{"chore": 1.0}', 1.0, "no countable lines"),
            "chore: tidy imports": ('{"chore": 1.0}', 0.85, "title prefix 'chore'"),
        })
        items = items_of(out["unit_files"])
        self.assertEqual(sorted(items), sorted(self.ids[t] for t in (
            "feat: add search", "fix: search crashes on empty input", "Make it faster")))
        self.assertEqual(out["cost"]["files"], 2)
        self.assertEqual(out["answer_format"]["unit_types"], ["feature", "fix", "corrective_rewrite", "evolutive_refactor",
                                                              "revert", "chore", "unclear"])

    def test_a_unit_is_shown_with_what_a_reader_needs_to_judge_it(self):
        items = items_of(self.export()["unit_files"])
        self.assertEqual(items[self.ids["fix: search crashes on empty input"]], {
            "id": self.ids["fix: search crashes on empty input"],
            "what": "#7",
            "title": "fix: search crashes on empty input",
            "description": "B" * 1500,
            "commit_subjects": ["fix: search crashes on empty input (#7)"],
            "files": ["search.py (6)"],
            "files_total": 1,
            "lines_added": 3,
            "lines_removed": 3,
            "replaces_lines_of": [{"what": "#1 feat: add search", "lines_replaced": 3, "share_of_it": 0.3,
                                   "days_after_it_merged": 6.0, "same_author": False}],
            "hint": "fix (title prefix 'fix')",
        })
        self.assertEqual(items[self.ids["feat: add search"]]["hint"], "feature (title prefix 'feat')")
        self.assertNotIn("hint", items[self.ids["Make it faster"]])
        self.assertEqual(items[self.ids["Make it faster"]]["replaces_lines_of"], [])

    def test_only_comments_by_people_that_say_something_about_the_change_are_written(self):
        out = self.export()
        self.assertEqual((out["comments_to_classify"], out["comments_settled_without_a_model"]), (3, 3))
        items = list(items_of(out["comment_files"]).values())
        self.assertEqual([(i["text"][:30], i["by_author_of_the_change"], i["file"], i["on"]) for i in items], [
            ("This misses the None case", False, "search.py", "fix: search crashes on empty input"),
            ("x" * 30, False, None, "fix: search crashes on empty input"),
            ("left a TODO here", True, "search.py", "fix: search crashes on empty input"),
        ])
        self.assertEqual(len(items[1]["text"]), 500)
        written = helpers.read(out["comment_files"][0])
        self.assertNotIn("Potential issue", written)    # an app account's comment
        self.assertNotIn("Looks good now", written)     # nothing followed it, and it is on no line
        self.assertNotIn("/review", written)

    def test_commands_and_signatures_are_settled_as_asking_for_nothing(self):
        self.export()
        self.assertEqual(
            rows(self.data, "SELECT c.body, k.severity, k.confidence, k.source FROM comment_class k"
                            " JOIN comments c ON c.id=k.comment_id ORDER BY c.created_at"),
            [("/review", "question", 1.0, "rule"), ("recheck", "question", 1.0, "rule"),
             ("I have read the CLA Document and I hereby sign the CLA", "question", 1.0, "rule")])

    def test_an_app_accounts_comment_is_neither_written_nor_settled(self):
        self.export()
        self.assertEqual(rows(self.data, "SELECT COUNT(*) FROM comment_class k JOIN comments c ON c.id=k.comment_id"
                                         " WHERE c.is_bot=1"), [(0,)])

    def test_what_counts_as_a_command(self):
        for text in ("/review", "  /retest please", "/ok-to-test", "recheck", "Recheck  ",
                     "I have read the CLA Document and I hereby sign the CLA"):
            self.assertTrue(classify.COMMAND_RE.match(text), text)
        for text in ("recheck the edge case with an empty list", "Please run /review on this",
                     "This is wrong", "I have read the code and it is wrong"):
            self.assertFalse(classify.COMMAND_RE.match(text), text)

    def test_a_remark_that_starts_with_a_path_is_not_a_command(self):
        for text in ("/api/search still returns 500 for an empty query", "/etc/hosts is not there on Windows"):
            self.assertFalse(classify.COMMAND_RE.match(text), text)

    def test_exporting_again_writes_only_what_is_still_unclassified(self):
        first = self.export("--units-per-file", "1")
        self.assertEqual(len(first["unit_files"]), 3)
        comment_ids = sorted(items_of(first["comment_files"]))
        code, imported = helpers.answer(self.data, self.tmp, [
            unit(self.ids["feat: add search"], "feature"), unit(self.ids["Make it faster"], "evolutive_refactor"),
            {"id": comment_ids[0], "severity": "bug", "confidence": 0.8}])
        self.assertEqual((code, imported["stored"]), (0, {"units": 2, "comments": 1, "repairs": 0}))

        second = self.export("--units-per-file", "1")
        self.assertEqual((second["units_to_classify"], second["units_settled_without_a_model"]), (1, 7))
        self.assertEqual(list(items_of(second["unit_files"])), [self.ids["fix: search crashes on empty input"]])
        self.assertEqual(sorted(items_of(second["comment_files"])), comment_ids[1:])
        self.assertEqual(second["comments_settled_without_a_model"], 0)   # the commands were settled the first time
        # The files of the first run are gone: nothing stale is left to be classified twice.
        self.assertEqual(sorted(name for name in os.listdir(self.out) if name.startswith("units-")), ["units-001.json"])

    def test_a_models_answer_is_not_overwritten_by_the_guess_from_the_title(self):
        self.export()
        helpers.answer(self.data, self.tmp, [unit(self.ids["chore: tidy imports"], "feature", 0.9)], source="a model")
        self.export()
        self.assertEqual(rows(self.data, "SELECT parts, source FROM unit_class WHERE unit_id=?",
                              (self.ids["chore: tidy imports"],)), [('{"feature": 1.0}', "a model")])

    def test_status_counts_what_is_done(self):
        self.export()
        helpers.answer(self.data, self.tmp, [unit(self.ids["feat: add search"], "feature"),
                                             unit(self.ids["Make it faster"], "unclear", 0.4, summary="No description.")])
        code, status = quiet(classify.main, ["status", "--data", self.data])
        self.assertEqual(code, 0)
        self.assertEqual((status["units"], status["classified_by_model"], status["settled_by_title_or_files"]), (8, 2, 6))
        self.assertEqual(status["comments_classified"], 3)
        self.assertEqual(status["reviewed_with_the_diff"], 0)
        self.assertEqual(status["fixes_not_yet_reviewed_with_the_diff"], 2)   # the revert and the fix
        self.assertEqual(status["low_confidence_total"], 1)
        unsure = status["low_confidence_most_significant_first"][0]
        self.assertEqual((unsure["pull_request"], unsure["title"], unsure["summary"], unsure["lines_added"]),
                         (8, "Make it faster", "No description.", 10))


class Deep(helpers.Case):
    """Ten changes after a first pass: every reason a change can have for being read with its diff."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        folder = cls.class_tmp.name
        history = helpers.History(os.path.join(folder, "repo"))
        cls.repo, cls.template = history.path, os.path.join(folder, "data")
        a = lines("a")
        history.commit("add parser", {"a.py": a}, date=at(0))
        history.commit("fix parser maybe", {"a.py": lines("repaired", 2) + a[2:]}, name="Bora", date=at(5))
        history.commit("rework config", {"c.py": lines("c")}, date=at(10))
        history.commit("fix parser crash", {"a.py": lines("repaired", 2) + lines("again", 2) + a[4:]}, name="Bora", date=at(15))
        history.commit("fix typo", {"e.py": lines("e")}, date=at(20))
        for index, name in enumerate("fgh"):
            history.commit("add %s" % name, {"%s.py" % name: lines(name)}, date=at(25 + 5 * index))
        history.commit("mystery", {"i.py": lines("i")}, date=at(40))
        history.commit("Update the lockfile", {"package-lock.json": lines("lock")}, date=at(45))
        history.build()
        helpers.collect(cls.template, cls.repo)
        ids = cls.ids = helpers.unit_ids(cls.template)
        helpers.answer(cls.template, folder, [
            unit(ids["add parser"], "feature"),
            unit(ids["fix parser maybe"], {"fix": 0.6, "feature": 0.4}, 0.8),
            unit(ids["rework config"], "feature", 0.55),
            unit(ids["fix parser crash"], "fix", 0.9),
            unit(ids["fix typo"], "fix", 0.95),
        ] + [unit(ids["add %s" % name], "feature") for name in "fgh"], source="cheap model")
        cls.rest = {ids[t] for t in ("add parser", "add f", "add g", "add h")}

    def setUp(self):
        super().setUp()
        self.data = helpers.copy_data(self.template, self.tmp)

    def deep(self, *extra, folder="deep"):
        code, out = quiet(classify.main, ["deep", "--data", self.data, "--repo", self.repo,
                                          "--out", os.path.join(self.tmp, folder)] + list(extra))
        self.assertEqual(code, 0)
        return out, items_of(out["files"])

    def answer_all(self, items, depth="diff"):
        fixes = {self.ids["fix parser maybe"], self.ids["fix parser crash"], self.ids["fix typo"]}
        code, out = helpers.answer(self.data, self.tmp, [
            unit(i, "fix" if i in fixes else "feature", repairs=[c["id"] for c in item["candidates"]] if i in fixes else [])
            for i, item in items.items()], depth=depth, source="strong model")
        self.assertEqual(code, 0, out)

    def test_which_changes_are_read_with_their_diff_and_why(self):
        out, items = self.deep("--sample", "2")
        self.assertEqual(out["why"], {
            "may be a fix": 1,                                           # "fix parser maybe"
            "low confidence": 1,                                         # "rework config"
            "sure fix, shown without its diff": 1,                       # "fix parser crash"
            "sure fix with no candidates, settled without a model": 1,   # "fix typo"
            "never classified": 1,                                       # "mystery"
            "sample": 2,                                                 # two of the four sure non-fixes
        })
        self.assertEqual((out["changes"], out["settled_without_a_model"]), (6, 1))
        ids = self.ids
        sampled = set(items) & self.rest
        self.assertEqual(len(sampled), 2)
        self.assertEqual(set(items) - sampled, {ids["fix parser maybe"], ids["rework config"], ids["fix parser crash"],
                                                ids["mystery"]})
        self.assertEqual(sorted(helpers.meta(self.data, "missed_fix_sample")), sorted(sampled))
        # A change with no countable lines is never read.
        self.assertNotIn(ids["Update the lockfile"], items)

    def test_a_change_that_may_be_a_fix_carries_its_diff_and_the_changes_whose_lines_it_replaced(self):
        out, items = self.deep()
        item = items[self.ids["fix parser maybe"]]
        self.assertEqual(sorted(item), ["candidates", "commit_subjects", "description", "diff", "id", "lines_added",
                                        "lines_removed", "title", "what"])   # and nothing of the earlier answer
        self.assertEqual(item["diff"].split("\n")[0], "=== a.py")
        self.assertIn("-a 0\n-a 1\n+repaired 0\n+repaired 1", item["diff"])
        self.assertEqual(item["candidates"], [{
            "id": self.ids["add parser"], "what": "unit %d add parser" % self.ids["add parser"],
            "lines_of_it_replaced_here": 2, "share_of_it": 0.2, "in_files": ["a.py (2)"],
            "merged_days_before": 5.0, "same_author": False}])
        self.assertEqual((item["lines_added"], item["lines_removed"], item["commit_subjects"]),
                         (2, 2, ["fix parser maybe"]))

    def test_a_sure_fix_with_candidates_is_shown_without_its_diff(self):
        out, items = self.deep()
        item = items[self.ids["fix parser crash"]]
        self.assertEqual(item["diff"], classify.NO_DIFF)
        # What it may repair is still offered: the change whose lines it replaced.
        self.assertEqual([(c["id"], c["lines_of_it_replaced_here"]) for c in item["candidates"]],
                         [(self.ids["add parser"], 2)])
        self.assertEqual(helpers.meta(self.data, "cause_decided_without_diff"), [self.ids["fix parser crash"]])

    def test_a_sure_fix_with_no_candidates_is_settled_without_a_model(self):
        out, items = self.deep()
        self.assertNotIn(self.ids["fix typo"], items)
        self.assertEqual(out["settled_without_a_model"], 1)
        self.assertEqual(rows(self.data, "SELECT parts, depth, source FROM unit_class WHERE unit_id=?",
                              (self.ids["fix typo"],)), [('{"fix": 1.0}', "settled", "cheap model")])

    def test_a_settled_fix_stays_settled_on_the_next_run(self):
        self.deep()
        out, items = self.deep()
        self.assertNotIn(self.ids["fix typo"], items)

    def test_full_shows_the_diff_of_every_fix(self):
        out, items = self.deep("--full", "--sample", "2")
        self.assertEqual(out["why"], {"may be a fix": 3, "low confidence": 1, "never classified": 1, "sample": 2})
        self.assertEqual(out["settled_without_a_model"], 0)
        self.assertIn("+again 0", items[self.ids["fix parser crash"]]["diff"])
        self.assertIn("+e 0", items[self.ids["fix typo"]]["diff"])
        self.assertEqual(items[self.ids["fix typo"]]["candidates"], [])
        self.assertEqual(helpers.meta(self.data, "cause_decided_without_diff"), [])
        self.assertFalse(any(item["diff"] == classify.NO_DIFF for item in items.values()))

    def test_the_sample_is_not_drawn_again_on_a_second_run(self):
        out, items = self.deep("--sample", "2")
        sampled = set(items) & self.rest
        self.answer_all(items)
        again, second = self.deep("--sample", "2")
        self.assertNotIn("sample", again["why"])
        self.assertEqual(set(second) & self.rest, set())
        self.assertEqual(set(helpers.meta(self.data, "missed_fix_sample")), sampled)
        # Asking for a larger sample adds only what is missing from it.
        more, third = self.deep("--sample", "3")
        self.assertEqual(more["why"].get("sample"), 1)
        self.assertEqual(len(set(third) & (self.rest - sampled)), 1)
        self.assertEqual(len(helpers.meta(self.data, "missed_fix_sample")), 3)

    # Suspected bug: a second run before the answers are imported deletes the files of the first and
    def test_a_second_run_before_any_answers_still_writes_the_sampled_changes(self):
        out, items = self.deep("--sample", "2")
        sampled = set(items) & self.rest
        again, second = self.deep("--sample", "2")
        self.assertEqual(set(second) & self.rest, sampled)

    def test_what_was_read_with_its_diff_is_not_written_again_unless_asked(self):
        out, items = self.deep("--sample", "2")
        self.answer_all(items)
        again, second = self.deep("--sample", "2")
        self.assertEqual(set(second) & set(items), set())
        # Asked to, it writes them again where the same rules still select them: the two fixes.
        redo, third = self.deep("--sample", "2", "--redo")
        self.assertEqual(set(third) & set(items), {self.ids["fix parser maybe"], self.ids["fix parser crash"]})

    def test_all_reads_every_change(self):
        out, items = self.deep("--all")
        self.assertEqual(out["why"]["all"], 4)
        self.assertNotIn("sample", out["why"])
        self.assertTrue(self.rest <= set(items))
        self.assertEqual(helpers.meta(self.data, "missed_fix_sample"), [])

    def test_the_confidence_below_which_a_change_is_read_can_be_set(self):
        out, items = self.deep("--below", "0.5", "--sample", "0")
        self.assertNotIn("low confidence", out["why"])
        self.assertNotIn(self.ids["rework config"], items)

    def test_a_second_opinion_always_gets_the_diff(self):
        out, items = self.deep("--sample", "2")
        self.answer_all(items)
        audit, second = self.deep("--audit", "48", folder="audit")
        self.assertEqual(audit["why"], {"audit": 6})
        self.assertEqual(set(second), set(items))
        self.assertTrue(all(os.path.basename(path).startswith("audit-") for path in audit["files"]))
        self.assertIn("+again 0", second[self.ids["fix parser crash"]]["diff"])
        self.assertFalse(any(item["diff"] == classify.NO_DIFF for item in second.values()))
        # It changes nothing about what the first reading was shown.
        self.assertEqual(helpers.meta(self.data, "cause_decided_without_diff"), [self.ids["fix parser crash"]])
        self.assertEqual(rows(self.data, "SELECT COUNT(*) FROM unit_class WHERE depth='diff'"), [(6,)])

    def test_a_second_opinion_is_a_sample_of_the_asked_size_and_the_same_one_each_time(self):
        out, items = self.deep("--sample", "2")
        self.answer_all(items)
        first, picked = self.deep("--audit", "3", folder="audit")
        second, picked_again = self.deep("--audit", "3", folder="audit")
        self.assertEqual((first["changes"], len(picked)), (3, 3))
        self.assertEqual(sorted(picked), sorted(picked_again))
        self.assertTrue(set(picked) <= set(items))

    def test_a_repeat_shows_exactly_what_was_shown_the_first_time(self):
        out, items = self.deep("--sample", "2")
        self.answer_all(items)
        repeat, second = self.deep("--repeat", "48", folder="repeat")
        self.assertEqual(repeat["why"], {"repeat": 6})
        self.assertTrue(all(os.path.basename(path).startswith("repeat-") for path in repeat["files"]))
        self.assertEqual(second, items)

    def test_only_changes_already_read_with_the_diff_get_a_second_opinion(self):
        audit, items = self.deep("--audit", "48", folder="audit")
        self.assertEqual((audit["changes"], items), (0, {}))

    def test_other_kinds_of_file_in_the_same_directory_are_left_alone(self):
        out, items = self.deep("--sample", "2")
        self.answer_all(items)
        self.deep("--audit", "48")
        self.deep("--repeat", "48")
        names = sorted(name for name in os.listdir(os.path.join(self.tmp, "deep")))
        self.assertEqual([n for n in names if n.startswith(("audit-", "deep-", "repeat-"))],
                         ["audit-001.json", "deep-001.json", "repeat-001.json"])

    def test_without_the_repository_it_stops_instead_of_writing_empty_diffs(self):
        missing = os.path.join(self.tmp, "no-such-clone")
        code, out = quiet(classify.main, ["deep", "--data", self.data, "--repo", missing, "--out", os.path.join(self.tmp, "deep")])
        self.assertEqual(code, 1)
        self.assertFalse(out["ok"])
        self.assertIn("is not a git repository", out["problem"])
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "deep")))


class DiffExcerpt(helpers.Case):
    def build(self, files):
        history = helpers.History(os.path.join(self.tmp, "repo"))
        history.commit("start", {"keep.py": lines("k")})
        history.commit("change", files, date=at(1))
        return history.path, history.build()[-1]

    def test_code_comes_first_then_tests_then_documentation(self):
        repo, sha = self.build({"README.md": lines("doc", 30), "tests/test_app.py": lines("test", 20),
                                "src/app.py": lines("code", 5), "package-lock.json": lines("lock", 50)})
        text = classify.diff_excerpt(repo, [sha])
        self.assertEqual([line[4:] for line in text.split("\n") if line.startswith("=== ")],
                         ["src/app.py", "tests/test_app.py", "README.md"])
        self.assertIn("+code 0", text)
        self.assertNotIn("lock", text)        # generated files say nothing
        self.assertNotIn("index ", text)
        self.assertNotIn("new file", text)

    def test_a_long_file_is_cut_and_says_so(self):
        repo, sha = self.build({"app.py": ["x" * 99] * 30})   # 30 lines of "+" and 99 characters
        text = classify.diff_excerpt(repo, [sha])
        self.assertIn("[... %d more characters of this file not shown]" % (len("@@ -0,0 +1,30 @@") + 30 * 101 - 1500), text)
        self.assertLess(len(text), 1700)

    def test_files_beyond_the_budget_are_counted_not_shown(self):
        repo, sha = self.build({"%s.py" % name: ["y" * 99] * 30 for name in "abcde"})
        text = classify.diff_excerpt(repo, [sha])
        self.assertEqual(text.count("=== "), 2)   # each is cut to 1500 characters and a note; a third would pass 4500
        self.assertTrue(text.endswith("[3 more files not shown]"))

    def test_an_unknown_commit_gives_an_empty_excerpt(self):
        repo, sha = self.build({"app.py": lines("a")})
        self.assertEqual(classify.diff_excerpt(repo, ["0" * 40]), "")


class Import(helpers.Case):
    """One feature, and a fix that replaced two of its lines: the fix has exactly one candidate."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        folder = cls.class_tmp.name
        history = helpers.History(os.path.join(folder, "repo"))
        cls.template = os.path.join(folder, "data")
        history.commit("add parser", {"a.py": lines("a")}, date=at(0))
        history.commit("fix parser", {"a.py": lines("repaired", 2) + lines("a")[2:]}, name="Bora", date=at(5))
        history.commit("add export", {"b.py": lines("b")}, date=at(10))
        history.build()
        helpers.collect(cls.template, history.path)
        cls.ids = helpers.unit_ids(cls.template)
        cls.feature, cls.fix, cls.other = (cls.ids[t] for t in ("add parser", "fix parser", "add export"))

    def setUp(self):
        super().setUp()
        self.data = helpers.copy_data(self.template, self.tmp)

    def take(self, results, depth="title"):
        return helpers.answer(self.data, self.tmp, results, depth=depth)

    def reasons(self, results, depth="title"):
        code, out = self.take(results, depth)
        self.assertEqual(out["ok"], not out["rejected"])
        self.assertEqual(code, 1 if out["rejected"] else 0)
        return [r["why"] for r in out["rejected"]]

    def stored(self):
        return rows(self.data, "SELECT unit_id, parts, confidence, depth FROM unit_class ORDER BY unit_id")

    def test_a_good_answer_is_stored_with_who_gave_it(self):
        code, out = helpers.answer(self.data, self.tmp, [unit(self.feature, "feature", 0.9, summary="Adds a parser.")],
                                   source="some model")
        self.assertEqual((code, out), (0, {"ok": True, "stored": {"units": 1, "comments": 0, "repairs": 0},
                                           "rejected": [], "rejected_total": 0}))
        self.assertEqual(rows(self.data, "SELECT unit_id, parts, confidence, summary, source, depth FROM unit_class"),
                         [(self.feature, '{"feature": 1.0}', 0.9, "Adds a parser.", "some model", "title")])

    def test_shares_that_do_not_fit_are_refused(self):
        self.assertEqual(self.reasons([
            unit(self.feature, {"feature": 0.9, "fix": 0.6}),
            unit(self.feature, {"feature": 0.5}),
            unit(self.feature, {"feature": 1.2, "fix": -0.2}),
            unit(self.feature, {"feature": "1.0"}),
            unit(self.feature, {"feature": None}),
            unit(self.feature, {}),
            dict(unit(self.feature, "feature"), parts=["feature"]),
            unit(self.feature, {"bugfix": 1.0}),
            unit(self.feature, {"feature": 0.0}),
        ]), [
            "shares must sum to 1, got 1.50",
            "shares must sum to 1, got 0.50",
            "share must be a non-negative number",
            "share must be a non-negative number",
            "share must be a non-negative number",
            "parts must be an object of type: share",
            "parts must be an object of type: share",
            "unknown type 'bugfix'",
            "shares must sum to 1, got 0.00",
        ])
        self.assertEqual(self.stored(), [])
        self.assertEqual(rows(self.data, "SELECT COUNT(*) FROM class_history"), [(0,)])

    def test_shares_that_are_slightly_off_are_accepted_and_made_to_sum_to_one(self):
        self.assertEqual(self.reasons([unit(self.feature, {"feature": 0.6, "fix": 0.42, "chore": 0})]), [])
        self.assertEqual(self.stored(), [(self.feature, '{"feature": 0.5882, "fix": 0.4118}', 0.9, "title")])

    def test_unknown_ids_and_things_that_are_not_answers_are_refused(self):
        code, out = self.take([unit(99999, "feature"), unit(None, "feature"), unit(str(self.feature), "feature"),
                               {"parts": {"feature": 1.0}, "confidence": 0.9}, "feature", 7, None])
        self.assertEqual(code, 1)
        self.assertEqual([r["why"] for r in out["rejected"]], ["unknown id"] * 7)
        self.assertEqual([r["id"] for r in out["rejected"]], [99999, None, str(self.feature), None, None, None, None])
        self.assertEqual(self.stored(), [])

    def test_a_confidence_that_is_missing_or_out_of_range_is_refused(self):
        self.assertEqual(self.reasons([
            {"id": self.feature, "parts": {"feature": 1.0}},
            unit(self.feature, "feature", 1.5), unit(self.feature, "feature", -0.1), unit(self.feature, "feature", "high"),
        ]), ["confidence must be between 0 and 1"] * 4)

    def test_good_answers_are_kept_when_others_in_the_file_are_refused(self):
        code, out = self.take([unit(self.feature, "feature"), unit(99999, "fix"), unit(self.fix, "fix")])
        self.assertEqual((code, out["ok"], out["stored"]["units"], out["rejected_total"]), (1, False, 2, 1))
        self.assertEqual([r[0] for r in self.stored()], [self.feature, self.fix])
        self.assertTrue(out["rejected"][0]["file"].endswith(".answers.json"))

    def test_a_file_that_is_not_an_answers_file_is_refused_and_the_others_are_read(self):
        broken = os.path.join(self.tmp, "broken.answers.json")
        with open(broken, "w", encoding="utf-8") as handle:
            handle.write('{"results": [{"id": 1, ')
        no_results = helpers.dump(os.path.join(self.tmp, "no-results.answers.json"), {"items": []})
        not_a_list = helpers.dump(os.path.join(self.tmp, "not-a-list.answers.json"), {"results": {"id": 1}})
        a_list = helpers.dump(os.path.join(self.tmp, "a-list.answers.json"), [unit(self.feature, "feature")])
        missing = os.path.join(self.tmp, "missing.answers.json")
        good = helpers.dump(os.path.join(self.tmp, "good.answers.json"), {"results": [unit(self.feature, "feature")]})
        code, out = quiet(classify.main, ["import", "--data", self.data, "--source", "test", broken, no_results,
                                          not_a_list, a_list, missing, good])
        self.assertEqual((code, out["ok"], out["rejected_total"], out["stored"]["units"]), (1, False, 5, 1))
        self.assertEqual([r["file"] for r in out["rejected"]], [broken, no_results, not_a_list, a_list, missing])
        self.assertTrue(all(r["why"].startswith('not readable as {"results": [...]}') for r in out["rejected"]))

    def test_the_list_of_refusals_is_cut_but_the_count_is_not(self):
        code, out = self.take([unit(100000 + n, "feature") for n in range(60)])
        self.assertEqual((len(out["rejected"]), out["rejected_total"]), (50, 60))

    def test_an_id_that_is_not_a_number_is_refused_like_any_other_unknown_id(self):
        self.assertEqual(self.reasons([unit([self.feature], "feature"), unit(self.other, "feature")]), ["unknown id"])

    def test_what_a_fix_repairs_is_stored_only_from_the_pass_that_read_the_diff(self):
        code, out = self.take([unit(self.fix, "fix", repairs=[self.feature])], depth="title")
        self.assertEqual((code, out["stored"]), (0, {"units": 1, "comments": 0, "repairs": 0}))
        self.assertEqual(rows(self.data, "SELECT COUNT(*) FROM repairs"), [(0,)])
        code, out = helpers.answer(self.data, self.tmp, [unit(self.fix, "fix", repairs=[self.feature])], depth="diff",
                                   source="strong model")
        self.assertEqual((code, out["stored"]), (0, {"units": 1, "comments": 0, "repairs": 1}))
        self.assertEqual(rows(self.data, "SELECT src, dst, confidence, source FROM repairs"),
                         [(self.fix, self.feature, 0.9, "strong model")])
        self.assertEqual(self.stored(), [(self.fix, '{"fix": 1.0}', 0.9, "diff")])

    def test_repairs_must_name_one_of_the_changes_own_candidates(self):
        self.assertEqual(self.reasons([
            unit(self.fix, "fix", repairs=[self.other]),          # a real change, but not one whose lines it replaced
            unit(self.fix, "fix", repairs=[self.fix]),
            unit(self.fix, "fix", repairs=[99999]),
            unit(self.other, "fix", repairs=[self.feature]),      # this change has no candidates at all
            unit(self.fix, "fix", repairs=[self.feature, self.other]),
        ], depth="diff"), [
            "repairs names %d, which is not one of this item's candidates" % self.other,
            "repairs names %d, which is not one of this item's candidates" % self.fix,
            "repairs names 99999, which is not one of this item's candidates",
            "repairs names %d, which is not one of this item's candidates" % self.feature,
            "repairs names %d, which is not one of this item's candidates" % self.other,
        ])
        # A refused answer leaves nothing behind: not the type, not the links.
        self.assertEqual(self.stored(), [])
        self.assertEqual(rows(self.data, "SELECT COUNT(*) FROM repairs"), [(0,)])
        self.assertEqual(rows(self.data, "SELECT COUNT(*) FROM class_history"), [(0,)])

    def test_repairs_in_the_wrong_shape_are_refused(self):
        self.assertEqual(self.reasons([
            dict(unit(self.fix, "fix"), repairs=None),
            dict(unit(self.fix, "fix"), repairs={"id": self.feature, "confidence": 0.9}),
            dict(unit(self.fix, "fix"), repairs=[self.feature]),
            dict(unit(self.fix, "fix"), repairs=[{"id": self.feature}]),
            dict(unit(self.fix, "fix"), repairs=[{"id": self.feature, "confidence": 7}]),
        ], depth="diff"), [
            "repairs must be a list",
            "repairs must be a list",
            "repairs names %d, which is not one of this item's candidates" % self.feature,
            "each repair needs a confidence between 0 and 1",
            "each repair needs a confidence between 0 and 1",
        ])

    def test_an_answer_without_repairs_or_with_an_empty_list_names_nobody(self):
        self.assertEqual(self.reasons([unit(self.fix, "fix"), unit(self.other, "feature", repairs=[])], depth="diff"), [])
        self.assertEqual(rows(self.data, "SELECT COUNT(*) FROM repairs"), [(0,)])
        self.assertEqual([r[3] for r in self.stored()], ["diff", "diff"])

    def test_reading_the_diff_again_replaces_what_the_fix_was_said_to_repair(self):
        self.take([unit(self.fix, "fix", repairs=[self.feature])], depth="diff")
        self.take([unit(self.fix, "fix", repairs=[])], depth="diff")
        self.assertEqual(rows(self.data, "SELECT COUNT(*) FROM repairs"), [(0,)])
        self.assertEqual(rows(self.data, "SELECT depth, repairs FROM class_history ORDER BY rowid"),
                         [("diff", "[%d]" % self.feature), ("diff", "[]")])

    def test_a_second_opinion_and_a_repeat_replace_nothing(self):
        self.take([unit(self.feature, "feature"), unit(self.fix, "fix"), unit(self.other, "feature")])
        self.take([unit(self.fix, "fix", repairs=[self.feature])], depth="diff")
        before = (self.stored(), rows(self.data, "SELECT src, dst, confidence, source FROM repairs"))
        for depth in ("audit", "repeat"):
            code, out = self.take([unit(self.fix, "feature", repairs=[]), unit(self.feature, "fix", 0.6, repairs=[]),
                                   unit(self.other, "chore", repairs=[])], depth=depth)
            self.assertEqual((code, out["stored"]), (0, {"units": 3, "comments": 0, "repairs": 0}))
        self.assertEqual((self.stored(), rows(self.data, "SELECT src, dst, confidence, source FROM repairs")), before)
        # They are kept, to be compared.
        self.assertEqual(rows(self.data, "SELECT depth, COUNT(*) FROM class_history GROUP BY 1 ORDER BY 1"),
                         [("audit", 3), ("diff", 1), ("repeat", 3), ("title", 3)])

    def test_a_second_opinion_is_checked_like_any_other_answer(self):
        self.assertEqual(self.reasons([unit(self.fix, "fix", repairs=[self.other])], depth="audit"),
                         ["repairs names %d, which is not one of this item's candidates" % self.other])
        self.assertEqual(rows(self.data, "SELECT COUNT(*) FROM class_history"), [(0,)])

    def test_severities_of_comments(self):
        helpers.execute(self.data, "INSERT INTO comments(id, unit_id, author, created_at, body, kind) VALUES"
                                   " (501, ?, 'bora', '2024-01-01T10:00:00Z', 'off by one', 'inline')", (self.feature,))
        code, out = helpers.answer(self.data, self.tmp, [
            {"id": 501, "severity": "bug", "confidence": 0.8},
            {"id": 502, "severity": "bug", "confidence": 0.8},
            {"id": 501, "severity": "blocker", "confidence": 0.8},
            {"id": 501, "severity": "nit"},
            {"id": 501, "severity": "nit", "confidence": 2},
        ], source="cheap model")
        self.assertEqual((code, out["stored"]["comments"]), (1, 1))
        self.assertEqual([r["why"] for r in out["rejected"]], [
            "unknown id", "unknown severity 'blocker'", "confidence must be between 0 and 1",
            "confidence must be between 0 and 1"])
        self.assertEqual(rows(self.data, "SELECT comment_id, severity, confidence, source FROM comment_class"),
                         [(501, "bug", 0.8, "cheap model")])


class Brief(unittest.TestCase):
    def brief(self, kind):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(classify.main(["brief", kind]), 0)
        return out.getvalue()

    def test_the_brief_for_the_diff_pass_has_the_types_and_the_repairs_but_not_the_comments(self):
        text = self.brief("deep")
        self.assertIn("corrective_rewrite", text)
        self.assertIn("`repairs` ids must come from that item's own `candidates`", text)
        self.assertNotIn("## `comments-", text)
        self.assertIn("## Before you finish", text)
        self.assertTrue(text.rstrip().endswith("No explanations, no summary of the items."))

    def test_the_brief_for_the_first_pass_leaves_out_the_diff_pass(self):
        text = self.brief("units")
        self.assertIn("## `units-*.json`", text)
        self.assertNotIn("## `deep-", text)
        self.assertNotIn("## `comments-", text)


if __name__ == "__main__":
    unittest.main()
