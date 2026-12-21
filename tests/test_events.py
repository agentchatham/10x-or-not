"""events.py: each kind of event `detect` claims to find, and what `add`, `set` and `remove` do to them."""

import os
import unittest

import helpers
from helpers import at, comment, day, lines, pull_request, quiet, review, rows, thread

import events  # noqa: E402  (helpers puts tools/ on the path)

CLAUDE = "\n\nCo-Authored-By: %s <noreply@anthropic.com>"


def detect(data):
    code, out = quiet(events.main, ["detect", "--data", data])
    assert code == 0, out
    return out["events"]


def listed(data):
    return quiet(events.main, ["list", "--data", data])[1]["events"]


def brief(found, *kinds):
    return [(e["date"], e["type"], e["title"], e["subject"], e["certainty"], e["importance"])
            for e in found if not kinds or e["type"] in kinds]


class NothingCollected(helpers.Case):
    def test_detect_before_collecting_says_so(self):
        code, out = quiet(events.main, ["detect", "--data", os.path.join(self.tmp, "data")])
        self.assertEqual((code, out), (1, {"ok": False, "error": "no history collected yet"}))


class FilesThatChangeHowTheTeamWorks(helpers.Case):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        folder = cls.class_tmp.name
        history = helpers.History(os.path.join(folder, "repo"))
        cls.template = os.path.join(folder, "data")
        steps = [
            (0, {"app.py": lines("a")}),
            (10, {"CLAUDE.md": lines("rule", 3)}),
            (20, {"AGENTS.md": lines("rule", 3)}),
            (21, {".cursor/rules/style.mdc": lines("rule", 3)}),
            (22, {".cursor/rules/tests.mdc": lines("rule", 3)}),
            (30, {".claude/skills/review/SKILL.md": lines("skill", 3)}),
            (31, {".claude/commands/ship.md": lines("skill", 3), ".claude/skills/review/notes.md": lines("n", 2)}),
            (40, {".mcp.json": "{}\n"}),
            (41, {".github/workflows/ci.yml": lines("step", 3)}),
            (50, {".github/CODEOWNERS": "* @ana\n"}),
            (60, {"CLAUDE.md": lines("rule", 5), "docs/AGENTS.md": lines("not instructions", 2)}),
        ]
        for when, files in steps:
            history.commit("change on day %d" % when, files, date=at(when))
        cls.shas = dict(zip([when for when, _ in steps], history.build()))
        helpers.collect(cls.template, history.path)

    def setUp(self):
        super().setUp()
        self.data = helpers.copy_data(self.template, self.tmp)

    def test_instructions_skills_tools_and_codeowners_are_found_once_each(self):
        found = detect(self.data)
        self.assertEqual(brief(found), [
            (day(10), "instructions", "Agent instructions added: CLAUDE.md", "CLAUDE.md", "sure", "major"),
            (day(20), "instructions", "Agent instructions added: AGENTS.md", "AGENTS.md", "sure", "minor"),
            (day(21), "instructions", "Agent instructions added: .cursor/rules", ".cursor/rules", "sure", "minor"),
            (day(30), "skill", "Agent skill added: review", "review", "sure", "major"),
            (day(31), "skill", "Agent skill added: ship.md", "ship.md", "sure", "minor"),
            (day(40), "tool", "Agent tool configuration added: .mcp.json", ".mcp.json", "sure", "minor"),
            (day(41), "tool", "CI workflow added: ci.yml", "ci.yml", "sure", "minor"),
            (day(50), "reviewers", "CODEOWNERS added", "CODEOWNERS", "sure", "minor"),
        ])
        self.assertEqual(found[0]["evidence"], "commit %s touches CLAUDE.md" % self.shas[10][:10])
        self.assertEqual({e["source"] for e in found}, {"auto"})

    def test_detecting_again_finds_the_same_events_and_no_more(self):
        first = brief(detect(self.data))
        self.assertEqual(brief(detect(self.data)), first)

    def test_a_changed_event_keeps_the_change_when_detect_runs_again(self):
        found = {e["title"]: e["id"] for e in detect(self.data)}
        code, out = quiet(events.main, ["set", "--data", self.data, str(found["Agent skill added: review"]),
                                        "--certainty", "unsure"])
        self.assertEqual((code, out), (0, {"ok": True}))
        quiet(events.main, ["set", "--data", self.data, str(found["CI workflow added: ci.yml"]), "--importance", "major",
                            "--title", "CI was introduced"])
        again = detect(self.data)
        self.assertEqual(len(again), 8)
        by_subject = {(e["type"], e["subject"]): e for e in again}
        self.assertEqual((by_subject[("skill", "review")]["certainty"], by_subject[("skill", "review")]["source"]),
                         ("unsure", "agent"))
        ci = by_subject[("tool", "ci.yml")]
        self.assertEqual((ci["importance"], ci["title"], ci["source"], ci["date"]),
                         ("major", "CI was introduced", "agent", day(41)))
        self.assertEqual(by_subject[("instructions", "CLAUDE.md")]["source"], "auto")

    def test_setting_an_event_that_does_not_exist_is_an_error(self):
        detect(self.data)
        code, out = quiet(events.main, ["set", "--data", self.data, "999", "--certainty", "unsure"])
        self.assertEqual((code, out), (1, {"ok": False, "error": "no event with id 999"}))

    def test_a_removed_event_is_gone(self):
        found = {e["title"]: e["id"] for e in detect(self.data)}
        code, out = quiet(events.main, ["remove", "--data", self.data, str(found["CODEOWNERS added"])])
        self.assertEqual((code, out), (0, {"ok": True}))
        self.assertEqual(len(listed(self.data)), 7)
        self.assertNotIn("CODEOWNERS added", [e["title"] for e in listed(self.data)])

    def test_an_event_the_user_names_is_added_as_major_and_survives_detect(self):
        code, out = quiet(events.main, ["add", "--data", self.data, "--date", day(45), "--type", "process",
                                        "--title", "Pair review became mandatory"])
        self.assertEqual(code, 0)
        self.assertTrue(out["ok"])
        added = [e for e in detect(self.data) if e["id"] == out["id"]]
        self.assertEqual(brief(added), [(day(45), "process", "Pair review became mandatory", None, "sure", "major")])
        self.assertEqual(added[0]["source"], "user")
        # The list is in order of date, whoever added what.
        dates = [e["date"] for e in listed(self.data)]
        self.assertEqual(dates, sorted(dates))
        self.assertEqual(len(dates), 9)

    def test_an_event_added_by_hand_is_not_found_a_second_time(self):
        quiet(events.main, ["add", "--data", self.data, "--date", day(10), "--type", "instructions",
                            "--title", "We wrote CLAUDE.md", "--subject", "CLAUDE.md", "--source", "agent",
                            "--certainty", "unsure", "--importance", "minor", "--evidence", "the user said so"])
        found = [e for e in detect(self.data) if e["subject"] == "CLAUDE.md"]
        self.assertEqual([(e["title"], e["source"], e["certainty"], e["importance"], e["evidence"]) for e in found],
                         [("We wrote CLAUDE.md", "agent", "unsure", "minor", "the user said so")])

    # Suspected bug: after `set --date`, the next `detect` finds the event again at its old date,
    def test_an_event_moved_to_another_date_is_not_found_again_at_the_old_one(self):
        found = {e["title"]: e["id"] for e in detect(self.data)}
        quiet(events.main, ["set", "--data", self.data, str(found["Agent skill added: review"]), "--date", day(33)])
        again = [e for e in detect(self.data) if (e["type"], e["subject"]) == ("skill", "review")]
        self.assertEqual([e["date"] for e in again], [day(33)])

    def test_an_event_that_was_removed_is_not_found_again(self):
        found = {e["title"]: e["id"] for e in detect(self.data)}
        code, out = quiet(events.main, ["remove", "--data", self.data, str(found["Agent skill added: review"])])
        self.assertEqual((code, out), (0, {"ok": True}))
        self.assertNotIn(("skill", "review"), {(e["type"], e["subject"]) for e in detect(self.data)})

    def test_removing_or_dating_an_event_wrongly_is_refused(self):
        code, out = quiet(events.main, ["remove", "--data", self.data, "99999"])
        self.assertEqual((code, out["ok"]), (1, False))
        code, out = quiet(events.main, ["add", "--data", self.data, "--date", "next spring", "--type", "tool",
                                        "--title", "A tool the user told us about"])
        self.assertEqual((code, out["ok"]), (1, False))
        found = detect(self.data)
        code, out = quiet(events.main, ["set", "--data", self.data, str(found[0]["id"]), "--date", "2026-13-45"])
        self.assertEqual((code, out["ok"]), (1, False))
        self.assertEqual(detect(self.data)[0]["date"], found[0]["date"])


class AgentsAndModels(helpers.Case):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        folder = cls.class_tmp.name
        history = helpers.History(os.path.join(folder, "repo"))
        cls.data = os.path.join(folder, "data")
        cls.first = {}

        def add(when, name="Ana", model=None, trailer=None):
            trailer = trailer or (CLAUDE % model if model else "")
            index = history.commit("work on day %d%s" % (when, trailer), {"f%d.py" % when: lines("x", 3)}, name=name,
                                   date=at(when))
            cls.first.setdefault((model or trailer, day(when)[:7]), index)

        add(0, "Bora"), add(1), add(2)                                   # January: nobody uses an agent
        for when in range(31, 36):                                       # February: Bora still does not,
            add(when, "Bora")
        for when in range(40, 50):                                       # Ana does, ten times
            add(when, model="Claude Opus 4")
        for when in range(60, 72):                                       # March: twelve of sixteen name another model
            add(when, model="Claude Sonnet 4.5")
        for when in range(72, 76):
            add(when, model="Claude Opus 4")
        for when in range(91, 101):                                      # April: ten of twenty-two, the most but not half
            add(when, trailer="\n\nCo-authored-by: Codex <codex@openai.com>")
        for when in range(101, 107):
            add(when, model="Claude Sonnet 4.5")
        for when in range(107, 113):
            add(when, model="Claude Opus 4")
        for when in range(121, 126):                                     # May: five commits are too few to say
            add(when, trailer="\n\nCo-Authored-By: Gemini 2.5 Pro <gemini@google.com>")
        cls.shas = history.build()
        helpers.collect(cls.data, history.path)
        cls.found = detect(cls.data)

    def sha(self, model, month):
        return self.shas[self.first[(model, month)]][:10]

    def test_the_first_explicit_trace_of_an_agent(self):
        found = [e for e in self.found if e["type"] == "ai_appeared"]
        self.assertEqual(brief(found), [(day(40), "ai_appeared", "First explicit trace of an AI agent", None, "sure", "major")])
        self.assertEqual(found[0]["evidence"], "commit %s names Claude Opus 4" % self.sha("Claude Opus 4", "2024-02"))

    def test_a_change_of_the_model_most_commits_name(self):
        found = [e for e in self.found if e["type"] == "model_changed"]
        self.assertEqual(brief(found), [
            (day(60), "model_changed", "Primary model changed: Claude Opus 4 → Claude Sonnet 4.5", "Claude Sonnet 4.5",
             "sure", "major"),
            # The most named, but by less than half of the traced commits: said, and marked uncertain.
            (day(91), "model_changed", "Primary model changed: Claude Sonnet 4.5 → Codex", "Codex", "unsure", "major"),
        ])
        self.assertEqual(found[0]["evidence"], "12 of 16 agent-traced commits in 2024-03 name Claude Sonnet 4.5 (first: %s)"
                         % self.sha("Claude Sonnet 4.5", "2024-03"))
        self.assertTrue(found[1]["evidence"].startswith("10 of 22 agent-traced commits in 2024-04 name Codex"))

    def test_the_month_in_which_changes_with_an_agent_trace_became_the_majority(self):
        found = [e for e in self.found if e["type"] == "agent_majority"]
        self.assertEqual(brief(found), [("2024-02-01", "agent_majority",
                                         "Changes with an agent trace became the majority (67%)", None, "sure", "major")])
        self.assertEqual(found[0]["evidence"], "10 of 15 changes merged in 2024-02 carry an explicit agent trace")

    def test_nothing_else_is_made_of_it(self):
        self.assertEqual(sorted({e["type"] for e in self.found}),
                         ["agent_majority", "ai_appeared", "model_changed", "person_left"])


class PeopleJoiningAndLeaving(helpers.Case):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        folder = cls.class_tmp.name
        history = helpers.History(os.path.join(folder, "repo"))
        cls.template = os.path.join(folder, "data")
        work = [(when, "Ana") for when in range(0, 201, 10)]                 # there from the start to the end
        work += [(when, "Bora") for when in (31, 41, 51, 61, 71)]            # came after the first month, then stopped
        work += [(when, "Cira") for when in (30, 50, 70, 90, 110)]           # within the first month: a founder
        work += [(when, "Dan") for when in (100, 101, 102, 103)]             # four changes: too few to say
        work += [(when, "Eve") for when in range(60, 80)]                    # twenty changes: it matters
        work += [(when, "Fay") for when in (100, 101, 102, 103, 104, 111)]   # last seen 89 days before the end
        work += [(when, "dependabot[bot]") for when in range(120, 126)]
        work += [(when, "Claude") for when in range(130, 135)]
        for index, (when, name) in enumerate(sorted(work)):
            history.commit("%s on day %d" % (name, when), {"w%d.py" % index: lines("w", 3)}, name=name, date=at(when))
        history.build()
        helpers.collect(cls.template, history.path)

    def people(self, data):
        return [(e["date"], e["type"], e["subject"], e["importance"]) for e in detect(data)
                if e["type"] in ("person_joined", "person_left")]

    def test_who_joined_and_who_left(self):
        found = detect(self.template)
        self.assertEqual([(e["date"], e["type"], e["subject"], e["importance"]) for e in found
                          if e["type"] in ("person_joined", "person_left")], [
            (day(31), "person_joined", "Bora", "minor"),
            (day(60), "person_joined", "Eve", "major"),
            (day(71), "person_left", "Bora", "minor"),
            (day(79), "person_left", "Eve", "major"),
            (day(100), "person_joined", "Fay", "minor"),
            (day(110), "person_left", "Cira", "minor"),   # exactly ninety days before the end
        ])
        by_title = {e["title"]: e for e in found}
        self.assertEqual(by_title["Bora joined"]["evidence"], "first merged change on %s; 5 changes in total" % day(31))
        self.assertEqual(by_title["Bora left"]["evidence"],
                         "no activity after %s (129 days before the end of the history)" % day(71))
        self.assertEqual(by_title["Bora left"]["certainty"], "sure")

    def test_someone_who_still_reviews_has_not_left(self):
        data = helpers.copy_data(self.template, self.tmp)
        unit = rows(data, "SELECT id FROM units LIMIT 1")[0][0]
        helpers.execute(data, "INSERT INTO comments(unit_id, author, is_bot, created_at, body, kind) VALUES (?,?,0,?,?,?)",
                        (unit, "Bora", at(150), "have you tried it on Windows?", "conversation"))
        found = self.people(data)
        self.assertNotIn((day(71), "person_left", "Bora", "minor"), found)
        self.assertEqual([e for e in found if e[2] == "Bora"], [(day(31), "person_joined", "Bora", "minor")])

    def test_how_long_someone_must_be_gone_comes_from_the_weights(self):
        import common
        data = helpers.copy_data(self.template, self.tmp)
        weights = dict(common.load_weights(), left_after_days=89)
        path = helpers.dump(os.path.join(self.tmp, "weights.json"), weights)
        code, out = quiet(events.main, ["detect", "--data", data, "--weights", path])
        self.assertIn((day(111), "person_left", "Fay"), [(e["date"], e["type"], e["subject"]) for e in out["events"]])


class AppAccountsAndReviewers(helpers.Case):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        folder = cls.class_tmp.name
        history = helpers.History(os.path.join(folder, "repo"))
        cls.data = os.path.join(folder, "data")
        # (number, day merged, account that opened it, is an app, reviewers)
        plan = [(1, 9, "ana", False, ["bora"]), (2, 19, "ana", False, ["bora"]),
                (3, 40, "devin-ai-integration", True, ["ana"]), (4, 50, "devin-ai-integration", True, ["ana"]),
                (5, 55, "dependabot", True, ["ana"]),
                (6, 69, "ana", False, ["bora"]), (7, 79, "ana", False, ["bora"])]
        plan += [(8 + n, 91 + n, "ana", False, ["bora", "cira"]) for n in range(10)]
        for number, when, login, _, _ in plan:
            history.commit("Change (#%d)" % number, {"p%d.py" % number: lines("p", 3)}, date=at(when))
        shas = history.build()
        prs = []
        for (number, when, login, bot, reviewers), sha in zip(plan, shas):
            reviews = [review(name, "APPROVED", at(when, 9)) for name in reviewers]
            threads, comments = [], []
            if number == 1:
                # The author's own review and an app's review are not reviewers.
                reviews += [review("ana", "COMMENTED", at(when, 9), "note to self"),
                            review("copilot-pull-request-reviewer", "COMMENTED", at(when, 9), "Summary", bot=True)]
                reviews += [review("sourcery-ai", "COMMENTED", at(when, 9), "remark %d" % n, bot=True) for n in range(18)]
                threads = [thread("p1.py", 1, [comment("coderabbitai", at(when - 1, 9), "remark %d" % n, bot=True)
                                               for n in range(10)]),
                           thread("p1.py", 2, [comment("codecov-commenter", at(when, 9), "coverage %d" % n) for n in range(25)])]
                comments = [comment("chatty-app", at(when, 9), "hello %d" % n, bot=True) for n in range(25)]
            if number == 2:
                threads = [thread("p2.py", 1, [comment("coderabbitai", at(when, 9), "remark %d" % n, bot=True)
                                               for n in range(10)])]
            prs.append(pull_request(number, sha, "Change %d" % number, author=login, bot=bot, created=at(when - 2),
                                    merged=at(when), reviews=reviews, threads=threads, comments=comments))
        helpers.collect_prs(cls.data, prs)
        helpers.collect(cls.data, history.path)
        cls.found = detect(cls.data)

    def of(self, kind):
        return [e for e in self.found if e["type"] == kind]

    def test_an_app_account_that_opens_pull_requests(self):
        found = self.of("agent_account")
        self.assertEqual(brief(found), [(day(40), "agent_account",
                                         "Pull requests opened by the app account devin-ai-integration begin",
                                         "devin-ai-integration", "sure", "major")])
        self.assertEqual(found[0]["evidence"], "pull request #3 is the first one opened by devin-ai-integration")

    def test_an_app_account_is_an_explicit_trace_of_an_agent(self):
        found = self.of("ai_appeared")
        self.assertEqual(brief(found), [(day(40), "ai_appeared", "First explicit trace of an AI agent", None, "sure", "major")])
        self.assertEqual(found[0]["evidence"], "pull request #3 was opened by the account devin-ai-integration")

    def test_an_app_account_that_starts_reviewing(self):
        found = self.of("ai_reviewer")
        # Twenty remarks on lines or in reviews. Nineteen are too few; a service and plain conversation do not count.
        self.assertEqual(brief(found), [(day(8), "ai_reviewer", "Reviews by the app account coderabbitai begin",
                                         "coderabbitai", "sure", "major")])
        self.assertEqual(found[0]["evidence"], "20 review comments by coderabbitai, the first on %s" % day(8))

    def test_more_reviewers_per_pull_request(self):
        found = self.of("reviewers")
        self.assertEqual(brief(found), [("2024-04-01", "reviewers", "More reviewers per pull request (1.0 → 2.0)", None,
                                         "unsure", "minor")])

    def test_app_accounts_neither_join_nor_leave(self):
        self.assertEqual(self.of("person_joined") + self.of("person_left"), [])
        self.assertEqual(sorted({e["type"] for e in self.found}), ["agent_account", "ai_appeared", "ai_reviewer", "reviewers"])


if __name__ == "__main__":
    unittest.main()
