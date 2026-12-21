"""The whole chain without a provider or a model: git -> units -> replaced lines -> scores -> report."""

import json
import os
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))

import classify  # noqa: E402
import collect_git  # noqa: E402
import common  # noqa: E402
import events  # noqa: E402
import report  # noqa: E402
import score  # noqa: E402


def load(path):
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


class Timestamps(unittest.TestCase):
    def test_a_utc_timestamp_written_with_z_is_read_on_every_python(self):
        # Newer git writes UTC as "Z"; Python before 3.11 does not parse that by itself.
        self.assertEqual(collect_git.hours_between("2024-01-01T10:00:00Z", "2024-01-01T13:00:00+00:00"), 3.0)
        self.assertEqual(classify.days_between("2024-01-01T10:00:00Z", "2024-01-03T10:00:00Z"), 2.0)
        self.assertEqual(common.day("2024-01-01T23:30:00Z"), "2024-01-01")


class Batches(unittest.TestCase):
    def test_files_stay_small_enough_to_be_read_in_one_step(self):
        items = [{"id": i, "diff": "x" * 20000} for i in range(5)] + [{"id": 9, "diff": "x" * 90000}]
        with tempfile.TemporaryDirectory() as out:
            paths = classify.write_batches(out, "deep", items, 8)
            groups = [[item["id"] for item in load(p)["items"]] for p in paths]
        self.assertEqual(sorted(i for g in groups for i in g), [0, 1, 2, 3, 4, 9])
        # One oversized item gets a file of its own; the others never share past the limit.
        self.assertIn([9], groups)
        self.assertTrue(all(len(g) <= 1 for g in groups))

    def test_small_items_fill_a_file_up_to_the_count(self):
        with tempfile.TemporaryDirectory() as out:
            paths = classify.write_batches(out, "units", [{"id": i} for i in range(25)], 10)
            self.assertEqual([len(load(p)["items"]) for p in paths], [10, 10, 5])
            self.assertGreater(classify.cost(paths)["expect_about_this_many_tokens_at_the_input_price"],
                               classify.cost(paths)["tokens_in_the_files"])

    def test_answers_nobody_imported_are_kept_when_the_files_are_written_again(self):
        with tempfile.TemporaryDirectory() as out:
            for name in ("deep-001.json", "deep-001.json.answers.json", "audit-001.json"):
                with open(os.path.join(out, name), "w") as handle:
                    handle.write("{}")
            classify.set_aside(out, ("deep",))
            self.assertEqual(sorted(os.listdir(out)), ["audit-001.json", "previous"])
            self.assertEqual(os.listdir(os.path.join(out, "previous")), ["deep-001.json.answers.json"])

    def test_brief_is_complete_for_one_kind_and_leaves_out_the_others(self):
        import contextlib
        import io
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            classify.main(["brief", "comments"])
        text = out.getvalue()
        self.assertIn("comments-*.json", text.split("## How to work")[0].split("## `")[1])
        self.assertNotIn("corrective_rewrite", text)
        self.assertIn("## How to work", text)


def git(cwd, *args, **env):
    full_env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull, **env)
    subprocess.run(["git"] + list(args), cwd=cwd, check=True, capture_output=True, env=full_env)


def quiet(function, *args):
    """Run a tool's main() and return what it printed, parsed."""
    import contextlib
    import io
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
        code = function(*args)
    return code, json.loads(out.getvalue())


class ParseDiff(unittest.TestCase):
    def test_removed_line_that_looks_like_a_header_is_content(self):
        diff = "\n".join([
            "diff --git a/q.sql b/q.sql", "--- a/q.sql", "+++ b/q.sql",
            "@@ -3,2 +3 @@", "--- old comment", "-select 1;", "+select 2;",
            "@@ -10 +9,0 @@", "-gone",
        ])
        files = collect_git.parse_diff(diff)
        self.assertEqual(files, {"q.sql": ["q.sql", 1, [(3, 4), (10, 10)]]})

    def test_generated_files_are_left_out(self):
        diff = "\n".join(["diff --git a/package-lock.json b/package-lock.json", "--- a/package-lock.json",
                          "+++ b/package-lock.json", "@@ -1 +1 @@", "-a", "+b"])
        self.assertEqual(collect_git.parse_diff(diff), {})


class AgentNames(unittest.TestCase):
    def test_a_person_called_devin_is_not_an_agent(self):
        self.assertFalse(common.is_agent("Devin Novak <devin@example.com>"))
        self.assertFalse(common.is_agent("Jules Verne"))
        self.assertTrue(common.is_agent("Devin AI <158243242+devin-ai-integration[bot]@users.noreply.github.com>"))
        self.assertTrue(common.is_agent("Claude Opus 4 <noreply@anthropic.com>"))
        self.assertEqual(common.model_name("devin-ai-integration[bot] <x@y>"), "Devin")
        self.assertEqual(common.model_name("Claude Opus 4.6 (1M context) <noreply@anthropic.com>"), "Claude Opus 4.6")

    def test_robot_accounts_are_services(self):
        self.assertTrue(common.is_service("marvin-robot"))
        self.assertTrue(common.is_service("acme-ci-bot-public"))
        self.assertFalse(common.is_service("abbott"))


class Pipeline(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(common.close_all)   # runs first; Windows cannot delete an open database
        self.repo = os.path.join(self.tmp.name, "repo")
        self.data = os.path.join(self.tmp.name, "data")
        os.mkdir(self.repo)
        git(self.repo, "init", "-b", "main")

    def commit(self, lines, message, name, date):
        with open(os.path.join(self.repo, "app.py"), "w") as handle:
            handle.write("\n".join(lines) + "\n")
        git(self.repo, "add", "app.py")
        git(self.repo, "-c", "user.name=" + name, "-c", "user.email=%s@example.com" % name.lower(),
            "commit", "-m", message, GIT_AUTHOR_DATE=date, GIT_COMMITTER_DATE=date)

    def build(self):
        original = ["line %d" % i for i in range(10)]
        self.commit(original, "feat: add the thing", "Ana", "2025-01-01T10:00:00+00:00")
        # Two days later Bora repairs four of Ana's ten lines.
        repaired = ["fixed %d" % i for i in range(4)] + original[4:]
        self.commit(repaired, "fix: the thing was wrong", "Bora", "2025-01-03T10:00:00+00:00")
        # Much later Ana builds on it without touching anyone's lines.
        self.commit(repaired + ["more %d" % i for i in range(5)],
                    "more of the thing\n\nCo-Authored-By: Claude Opus 4 <noreply@anthropic.com>",
                    "Ana", "2025-03-01T10:00:00+00:00")
        code, out = quiet(collect_git.main, ["--data", self.data, "--repo", self.repo, "--branch", "main", "--jobs", "2"])
        self.assertEqual(code, 0)
        return out

    def test_units_and_replaced_lines(self):
        out = self.build()
        self.assertEqual(out["units_landed"], {"direct": 3})
        self.assertEqual(out["lines_replaced"], 4)
        db = common.open_db(self.data)
        edges = [tuple(r) for r in db.execute(
            "SELECT s.author, d.author, e.lines FROM edges e JOIN units s ON s.id=e.src JOIN units d ON d.id=e.dst")]
        self.assertEqual(edges, [("Bora", "Ana", 4)])

    def test_running_again_keeps_units_and_scans_nothing(self):
        self.build()
        db = common.open_db(self.data)
        before = [tuple(r) for r in db.execute("SELECT id, key FROM units ORDER BY id")]
        db.close()
        code, out = quiet(collect_git.main, ["--data", self.data, "--repo", self.repo, "--branch", "main"])
        self.assertEqual(out["scanned_now"], 0)
        db = common.open_db(self.data)
        self.assertEqual([tuple(r) for r in db.execute("SELECT id, key FROM units ORDER BY id")], before)

    def test_scores_follow_the_weights(self):
        self.build()
        batches = os.path.join(self.tmp.name, "batches")
        code, exported = quiet(classify.main, ["export", "--data", self.data, "--out", batches])
        self.assertEqual(exported["units_to_classify"], 3)   # title prefixes alone are not sure enough

        db = common.open_db(self.data)
        ids = {r["title"]: r["id"] for r in db.execute("SELECT * FROM units")}
        db.close()
        answers = os.path.join(self.tmp.name, "a.answers.json")
        with open(answers, "w") as handle:
            json.dump({"results": [
                {"id": ids["feat: add the thing"], "parts": {"feature": 1.0}, "confidence": 0.9},
                {"id": ids["fix: the thing was wrong"], "parts": {"fix": 1.0}, "confidence": 0.9},
                {"id": 99999, "parts": {"fix": 1.0}, "confidence": 0.9},
                {"id": ids["feat: add the thing"], "parts": {"nonsense": 1.0}, "confidence": 0.9},
            ]}, handle)
        code, imported = quiet(classify.main, ["import", "--data", self.data, "--source", "test", answers])
        self.assertEqual(imported["stored"]["units"], 2)
        self.assertEqual(imported["rejected_total"], 2)

        # From the title alone a fix counts against nobody: what it repairs is not determined.
        model = score.Model(common.open_db(self.data), common.load_weights())
        self.assertAlmostEqual(model.outcome(model.units[ids["feat: add the thing"]]), 1.0)

        # The pass that reads the diff names what the fix repairs. A target that blame did not
        # offer as a candidate is refused.
        deep_dir = os.path.join(self.tmp.name, "deep")
        code, exported = quiet(classify.main, ["deep", "--data", self.data, "--repo", self.repo, "--out", deep_dir])
        with open(exported["files"][0]) as handle:
            items = {item["id"]: item for item in json.load(handle)["items"]}
        fix_item = items[ids["fix: the thing was wrong"]]
        # The first pass was sure of the fix, so only its cause is asked for, without the diff.
        self.assertEqual(fix_item["diff"], classify.NO_DIFF)
        code, full = quiet(classify.main, ["deep", "--data", self.data, "--repo", self.repo, "--out", deep_dir, "--full"])
        with open(full["files"][0]) as handle:
            items = {item["id"]: item for item in json.load(handle)["items"]}
        fix_item = items[ids["fix: the thing was wrong"]]
        self.assertIn("-line 0", fix_item["diff"])
        self.assertEqual([c["id"] for c in fix_item["candidates"]], [ids["feat: add the thing"]])
        deep_answers = os.path.join(self.tmp.name, "d.answers.json")
        with open(deep_answers, "w") as handle:
            json.dump({"results": [
                {"id": ids["fix: the thing was wrong"], "parts": {"fix": 1.0}, "confidence": 0.9,
                 "repairs": [{"id": ids["feat: add the thing"], "confidence": 0.9}]},
                {"id": ids["feat: add the thing"], "parts": {"feature": 1.0}, "confidence": 0.9,
                 "repairs": [{"id": ids["fix: the thing was wrong"], "confidence": 0.9}]},
            ]}, handle)
        code, imported = quiet(classify.main, ["import", "--data", self.data, "--source", "test", "--depth", "diff", deep_answers])
        self.assertEqual(imported["stored"]["units"], 1)
        self.assertEqual(imported["stored"]["repairs"], 1)
        self.assertIn("not one of this item's candidates", imported["rejected"][0]["why"])

        quiet(events.main, ["detect", "--data", self.data])
        code, _ = quiet(score.main, ["--data", self.data])
        self.assertEqual(code, 0)
        with open(os.path.join(self.data, "results.json")) as handle:
            results = json.load(handle)

        people = {p["person"]: p for p in results["people"]}
        self.assertEqual(results["totals"]["people"], 2)
        # A fix within the hotfix window costs the full weight: 4 of Ana's 10 lines, times 1.0.
        worst = results["worst"]
        self.assertEqual(worst, [])   # below the size threshold for the list, but scored:
        model = score.Model(common.open_db(self.data), common.load_weights())
        ana_first = model.units[ids["feat: add the thing"]]
        self.assertAlmostEqual(model.outcome(ana_first), 0.6)
        # Bora earns half of what the repair took off.
        self.assertAlmostEqual(model.units[ids["fix: the thing was wrong"]]["repair"], 0.2)
        # The third unit was never classified: unclear, neutral, and reported as such.
        self.assertEqual(results["findings"]["unclear_units_share"], round(1 / 3, 3))
        self.assertTrue(any("never classified" in line for line in results["findings"]["missing"]))
        self.assertTrue(any("No pull request data" in line for line in results["findings"]["missing"]))
        self.assertEqual(people, {})   # nobody has enough changes to be listed

        kinds = {e["type"] for e in results["events"]}
        self.assertIn("ai_appeared", kinds)

        out_file = os.path.join(self.tmp.name, "report.html")
        code, printed = quiet(report.main, ["--data", self.data, "--out", out_file])
        self.assertEqual(code, 0)
        with open(out_file) as handle:
            page = handle.read()
        self.assertIn("What was recognized", page)
        self.assertNotIn("http://", page.replace("http://www.w3.org", ""))   # no outside resources


if __name__ == "__main__":
    unittest.main()
