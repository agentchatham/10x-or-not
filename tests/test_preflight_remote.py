"""preflight.py where it meets a provider: the request to GitHub, a repository with a remote, and a link.

Nothing here reaches a network: the request and the clone are replaced.
"""

import io
import json
import os
import unittest
import urllib.error
from unittest import mock

import helpers
from helpers import at, git, lines, quiet

import preflight  # noqa: E402  (helpers puts tools/ on the path)

GITHUB = {"provider": "github", "host": "github.com", "owner": "o", "name": "r"}


def answering(merged, total, via="gh"):
    return mock.Mock(return_value=({"repository": {"merged": {"totalCount": merged}, "all": {"totalCount": total}}}, via, None))


def commit(cwd, message, name="Ana", when=0):
    with open(os.path.join(cwd, "file.txt"), "a", encoding="utf-8") as handle:
        handle.write(message + "\n")
    git(cwd, "add", "file.txt")
    git(cwd, "-c", "user.name=" + name, "-c", "user.email=%s@example.com" % name.lower(), "commit", "-m", message,
        GIT_AUTHOR_DATE=at(when), GIT_COMMITTER_DATE=at(when))


class Response(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


class TheRequestToGitHub(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(os.environ)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("GH_TOKEN", None)
        os.environ.pop("GITHUB_TOKEN", None)

    def ask(self, gh=None, token_answer=None):
        """`gh` is what the CLI returns, or None when it is not installed."""
        which = mock.patch.object(preflight.shutil, "which", return_value="/bin/gh" if gh else None)
        run = mock.patch.object(preflight, "run", return_value=gh)
        if isinstance(token_answer, Exception):
            urlopen = mock.patch.object(preflight.urllib.request, "urlopen", side_effect=token_answer)
        else:
            urlopen = mock.patch.object(preflight.urllib.request, "urlopen",
                                        return_value=Response(json.dumps(token_answer or {}).encode()))
        with which, run as self.run, urlopen as self.urlopen:
            return preflight.github_graphql("query Q", {"owner": "o", "name": "r"})

    def test_through_the_gh_cli(self):
        result = self.ask(gh=(0, '{"data": {"repository": {"id": 1}}}', ""))
        self.assertEqual(result, ({"repository": {"id": 1}}, "gh", None))
        self.assertEqual(self.run.call_args[0][0],
                         ["gh", "api", "graphql", "-f", "query=query Q", "-f", "owner=o", "-f", "name=r"])
        self.urlopen.assert_not_called()

    def test_gh_answers_with_something_that_is_not_json(self):
        self.assertEqual(self.ask(gh=(0, "<html>", "")), (None, "gh", "gh returned something that is not JSON"))

    def test_gh_fails_and_there_is_no_token(self):
        result = self.ask(gh=(1, "", "error connecting to api.github.com\ngh: To get started, run: gh auth login"))
        self.assertEqual(result, (None, None, "gh: To get started, run: gh auth login"))
        self.urlopen.assert_not_called()

    def test_gh_fails_and_the_token_is_used_instead(self):
        os.environ["GITHUB_TOKEN"] = "from-actions"
        result = self.ask(gh=(1, "", "not logged in"), token_answer={"data": {"repository": {"id": 2}}})
        self.assertEqual(result, ({"repository": {"id": 2}}, "token", None))

    def test_with_a_token_and_no_gh(self):
        os.environ["GH_TOKEN"] = "secret"
        os.environ["GITHUB_TOKEN"] = "the other one"
        result = self.ask(token_answer={"data": {"repository": {"id": 3}}})
        self.assertEqual(result, ({"repository": {"id": 3}}, "token", None))
        self.run.assert_not_called()
        request = self.urlopen.call_args[0][0]
        self.assertEqual(request.full_url, "https://api.github.com/graphql")
        self.assertEqual(request.get_header("Authorization"), "Bearer secret")
        self.assertEqual(json.loads(request.data.decode()), {"query": "query Q", "variables": {"owner": "o", "name": "r"}})

    def test_github_answers_with_an_error(self):
        os.environ["GH_TOKEN"] = "secret"
        self.assertEqual(self.ask(token_answer={"errors": [{"message": "Bad credentials"}]}),
                         (None, "token", "Bad credentials"))

    def test_the_network_is_down(self):
        os.environ["GH_TOKEN"] = "secret"
        data, via, error = self.ask(token_answer=urllib.error.URLError("no route to host"))
        self.assertEqual((data, via), (None, "token"))
        self.assertIn("no route to host", error)

    def test_neither_gh_nor_a_token(self):
        self.assertEqual(self.ask(), (None, None, "no gh CLI and no GH_TOKEN / GITHUB_TOKEN"))
        self.urlopen.assert_not_called()


class WhatIsReachableOnTheProvider(unittest.TestCase):
    def pull_requests(self, remote, github=None):
        self.github = github or answering(12, 20)
        with mock.patch.object(preflight, "github_graphql", self.github):
            return preflight.pull_requests(remote)

    def test_merged_pull_requests_on_github(self):
        result = self.pull_requests(GITHUB)
        self.assertEqual(result, {"reachable": True, "via": "gh", "merged": 12, "total": 20, "reason": None})
        self.assertEqual(self.github.call_args[0][1], {"owner": "o", "name": "r"})

    def test_a_repository_without_merged_pull_requests(self):
        result = self.pull_requests(GITHUB, answering(0, 3))
        self.assertEqual((result["reachable"], result["merged"], result["total"], result["reason"]),
                         (False, 0, 3, "the repository has no merged pull requests"))

    def test_no_access(self):
        result = self.pull_requests(GITHUB, mock.Mock(return_value=(None, None, "HTTP 401")))
        self.assertEqual((result["reachable"], result["reason"]), (False, "GitHub did not give access to o/r (HTTP 401)"))
        result = self.pull_requests(GITHUB, mock.Mock(return_value=({"repository": None}, "gh", None)))
        self.assertEqual(result["reason"], "GitHub did not give access to o/r (repository not visible with these credentials)")
        self.assertIsNone(result["merged"])   # unknown stays unknown

    def test_other_providers_are_named_and_never_asked(self):
        for remote, reason in (
                (preflight.parse_remote("https://gitlab.com/g/r.git"), "pull requests from gitlab are not supported yet"),
                (preflight.parse_remote("https://dev.azure.com/org/p/_git/r"), "pull requests from azure-devops are not supported yet"),
                (preflight.parse_remote("git@bitbucket.org:team/r.git"), "pull requests from bitbucket are not supported yet"),
                (preflight.parse_remote("https://git.internal.example/t/r"), "the host git.internal.example is not a provider this tool knows"),
                (preflight.parse_remote(""), "the repository has no remote"),
                (preflight.parse_remote("https://github.com/only-an-owner"), "could not read owner and name from the remote")):
            result = self.pull_requests(remote)
            self.assertEqual((result["reachable"], result["reason"]), (False, reason))
            self.github.assert_not_called()


class ARepositoryWithARemote(helpers.Case):
    def setUp(self):
        super().setUp()
        self.repo = os.path.join(self.tmp, "repo")
        self.work = os.path.join(self.tmp, "work")
        os.mkdir(self.repo)
        git(self.repo, "init", "-b", "main")
        commit(self.repo, "first")
        commit(self.repo, "second", name="Bora", when=30)

    def preflight(self, github=None, target=None):
        self.github = github or answering(12, 20)
        with mock.patch.object(preflight, "github_graphql", self.github):
            return preflight.preflight(target or self.repo, self.work)

    def test_github_with_merged_pull_requests_is_full_mode(self):
        git(self.repo, "remote", "add", "origin", "git@github.com:acme/shop.git")
        report = self.preflight()
        self.assertTrue(report["ok"])
        self.assertEqual((report["mode"], report["mode_reason"]), ("full", None))
        self.assertEqual(report["remote"], {"provider": "github", "host": "github.com", "owner": "acme", "name": "shop"})
        self.assertEqual(report["pull_requests"], {"reachable": True, "via": "gh", "merged": 12, "total": 20, "reason": None})
        self.assertEqual(self.github.call_args[0][1], {"owner": "acme", "name": "shop"})
        # Working data goes under the work directory, never into the repository.
        self.assertEqual(report["slug"], "github.com__acme__shop")
        self.assertEqual(report["data"], os.path.join(self.work, "data", "github.com__acme__shop"))
        self.assertTrue(os.path.isdir(report["data"]))
        self.assertEqual(report["path"], os.path.abspath(self.repo))
        self.assertEqual(sorted(os.listdir(self.repo)), [".git", "file.txt"])
        self.assertFalse(any("No pull request data" in w for w in report["warnings"]))

    def test_a_short_history_without_agents_is_warned_about(self):
        report = self.preflight()
        self.assertEqual(len(report["warnings"]), 3)
        self.assertTrue(report["warnings"][0].startswith("No pull request data (the repository has no remote)."))
        self.assertTrue(report["warnings"][1].startswith("Only 2 commits on main."))
        self.assertTrue(report["warnings"][2].startswith("No explicit traces of AI agents"))
        self.github.assert_not_called()

    def test_github_that_cannot_be_reached_is_reduced_mode_with_the_reason(self):
        git(self.repo, "remote", "add", "origin", "https://github.com/acme/shop")
        report = self.preflight(mock.Mock(return_value=(None, None, "no gh CLI and no GH_TOKEN / GITHUB_TOKEN")))
        self.assertTrue(report["ok"])
        self.assertEqual(report["mode"], "reduced")
        self.assertEqual(report["mode_reason"],
                         "GitHub did not give access to acme/shop (no gh CLI and no GH_TOKEN / GITHUB_TOKEN)")
        self.assertIn(report["mode_reason"], report["warnings"][0])

    def test_gitlab_is_reduced_mode(self):
        git(self.repo, "remote", "add", "origin", "https://gitlab.com/acme/shop.git")
        report = self.preflight()
        self.assertEqual((report["mode"], report["mode_reason"]), ("reduced", "pull requests from gitlab are not supported yet"))
        self.assertEqual(report["slug"], "gitlab.com__acme__shop")
        self.github.assert_not_called()

    def test_a_remote_that_is_not_called_origin_is_used(self):
        git(self.repo, "remote", "add", "upstream", "https://github.com/acme/shop.git")
        report = self.preflight()
        self.assertEqual((report["remote"]["owner"], report["remote"]["name"], report["mode"]), ("acme", "shop", "full"))

    def test_a_repository_without_a_remote_gets_a_stable_name_of_its_own(self):
        first, second = self.preflight(), self.preflight()
        self.assertRegex(first["slug"], r"^local__repo__[0-9a-f]{8}$")
        self.assertEqual(first["data"], second["data"])
        self.assertEqual(first["remote"], {"provider": None, "host": None, "owner": None, "name": None})

    def test_merges_are_counted_apart_from_what_they_brought_in(self):
        history = helpers.History(os.path.join(self.tmp, "merged"))
        base = history.commit("start", {"a.py": lines("a")}, date=at(0))
        side = history.commit("side work\n\nCo-Authored-By: Claude Opus 4 <noreply@anthropic.com>",
                              {"b.py": lines("b")}, name="Bora", date=at(1), parents=[base])
        history.commit("Merge branch 'side'", {"b.py": lines("b")}, date=at(2), parents=[base, side])
        history.build()
        report = self.preflight(target=history.path)
        self.assertEqual((report["history"]["commits"], report["history"]["commits_on_the_branch_itself"],
                          report["history"]["of_those_merges"]), (3, 2, 1))
        self.assertEqual(report["history"]["commit_author_emails"], 2)
        # The trailer sits on a commit inside the merged branch, and is still found.
        self.assertEqual(report["agent_traces"]["names"], {"Claude Opus 4": 1})
        self.assertFalse(any("No explicit traces" in w for w in report["warnings"]))

    def test_the_tool_prints_json_and_its_exit_code_says_whether_to_go_on(self):
        code, report = quiet(preflight.main, [self.repo, "--workdir", self.work])
        self.assertEqual((code, report["ok"], report["branch"], report["history"]["commits"]), (0, True, "main", 2))
        code, report = quiet(preflight.main, [os.path.join(self.tmp, "nowhere"), "--workdir", self.work])
        self.assertEqual((code, report["ok"]), (1, False))
        self.assertEqual(len(report["problems"]), 1)

    def test_missing_requirements_are_named(self):
        with mock.patch.object(preflight, "run", return_value=(127, "", "git: not found")):
            report = preflight.preflight(self.repo, self.work)
        self.assertEqual((report["ok"], report["problems"]), (False, ["git is not installed or not on PATH."]))
        with mock.patch.object(preflight, "MIN_PYTHON", (99, 0)):
            report = preflight.preflight(self.repo, self.work)
        self.assertFalse(report["ok"])
        self.assertTrue(report["problems"][0].startswith("Python 99.0 or newer is required; this is "))
        self.assertNotIn("path", report)


class ALink(helpers.Case):
    """A link is cloned into the work directory. Here the clone comes from a local repository instead."""

    def setUp(self):
        super().setUp()
        self.source = os.path.join(self.tmp, "source")
        self.work = os.path.join(self.tmp, "work")
        os.mkdir(self.source)
        git(self.source, "init", "-b", "main")
        commit(self.source, "first")
        commit(self.source, "second", when=1)
        self.commands = []

    def preflight(self, link, clone_fails=None, fetch_fails=None):
        real = preflight.run

        def run(args, cwd=None, timeout=600):
            self.commands.append(args)
            if args[:3] == ["git", "clone", "--bare"]:
                if clone_fails:
                    return 128, "", clone_fails
                return real(["git", "clone", "--bare", self.source, args[4]], cwd=cwd, timeout=timeout)
            if args[:2] == ["git", "fetch"] and fetch_fails:
                return 1, "", fetch_fails
            return real(args, cwd=cwd, timeout=timeout)

        with mock.patch.object(preflight, "run", run), mock.patch.object(preflight, "github_graphql", answering(5, 9)):
            return preflight.preflight(link, self.work)

    def test_a_link_is_cloned_into_the_work_directory_and_read_from_there(self):
        report = self.preflight("https://github.com/acme/shop.git")
        self.assertTrue(report["ok"], report["problems"])
        clone = os.path.join(self.work, "repos", "github.com__acme__shop.git")
        self.assertEqual(report["path"], clone)
        self.assertIn(["git", "clone", "--bare", "https://github.com/acme/shop.git", clone], self.commands)
        self.assertEqual((report["branch"], report["history"]["commits"], report["mode"]), ("main", 2, "full"))
        self.assertEqual((report["remote"]["owner"], report["remote"]["name"]), ("acme", "shop"))
        self.assertEqual(report["data"], os.path.join(self.work, "data", "github.com__acme__shop"))

    def test_a_second_run_updates_the_clone_instead_of_cloning_again(self):
        self.preflight("git@github.com:acme/shop.git")
        commit(self.source, "third", when=2)
        self.commands.clear()
        report = self.preflight("git@github.com:acme/shop.git")
        self.assertEqual(report["history"]["commits"], 3)
        self.assertFalse(any(args[:2] == ["git", "clone"] for args in self.commands))
        self.assertTrue(any(args[:2] == ["git", "fetch"] for args in self.commands))

    def test_a_link_that_cannot_be_cloned_blocks_with_what_git_said(self):
        report = self.preflight("https://github.com/acme/private.git",
                                clone_fails="Cloning into bare repository...\nfatal: repository not found")
        self.assertFalse(report["ok"])
        self.assertEqual(len(report["problems"]), 1)
        self.assertRegex(report["problems"][0], r"^Could not clone https://github\.com/acme/private\.git\. .*"
                                                r"git said: fatal: repository not found$")
        self.assertNotIn("path", report)

    def test_a_clone_that_cannot_be_updated_blocks(self):
        self.preflight("https://github.com/acme/shop.git")
        report = self.preflight("https://github.com/acme/shop.git", fetch_fails="fatal: unable to access")
        self.assertFalse(report["ok"])
        self.assertTrue(report["problems"][0].startswith("Could not update the existing clone at "))
        self.assertTrue(report["problems"][0].endswith("fatal: unable to access"))

    def test_a_link_without_a_repository_name_blocks(self):
        report = self.preflight("https://github.com/")
        self.assertEqual((report["ok"], report["problems"]),
                         (False, ["Could not read a repository name from the link: https://github.com/"]))
        self.assertFalse(any(args[:2] == ["git", "clone"] for args in self.commands))


if __name__ == "__main__":
    unittest.main()
