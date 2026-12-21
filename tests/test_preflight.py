import os
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))

import preflight  # noqa: E402


def git(cwd, *args, **env):
    full_env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull, **env)
    subprocess.run(["git"] + list(args), cwd=cwd, check=True, capture_output=True, env=full_env)


def commit(cwd, message, name="Ana", email="ana@example.com", date="2025-01-01T10:00:00+00:00"):
    with open(os.path.join(cwd, "file.txt"), "a") as handle:
        handle.write(message + "\n")
    git(cwd, "add", "file.txt")
    git(cwd, "-c", "user.name=" + name, "-c", "user.email=" + email, "commit", "-m", message,
        GIT_AUTHOR_DATE=date, GIT_COMMITTER_DATE=date)


class ParseRemote(unittest.TestCase):
    def check(self, url, provider, owner, name):
        info = preflight.parse_remote(url)
        self.assertEqual((info["provider"], info["owner"], info["name"]), (provider, owner, name))

    def test_github_https(self):
        self.check("https://github.com/agentchatham/10x-or-not.git", "github", "agentchatham", "10x-or-not")

    def test_github_ssh(self):
        self.check("git@github.com:agentchatham/10x-or-not.git", "github", "agentchatham", "10x-or-not")

    def test_github_with_credentials_in_url(self):
        self.check("https://user:secret@github.com/o/r", "github", "o", "r")

    def test_gitlab_subgroups(self):
        self.check("https://gitlab.example.com/group/sub/repo.git", "gitlab", "group/sub", "repo")

    def test_azure_devops(self):
        self.check("https://dev.azure.com/org/project/_git/repo", "azure-devops", "org/project", "repo")

    def test_unknown_host_is_not_guessed(self):
        self.check("https://git.internal.example/team/repo.git", None, "team", "repo")

    def test_not_a_url(self):
        self.check("", None, None, None)


class Preflight(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = os.path.join(self.tmp.name, "repo")
        os.mkdir(self.repo)
        git(self.repo, "init", "-b", "main")

    def run_preflight(self, target=None):
        return preflight.preflight(target or self.repo, os.path.join(self.tmp.name, "work"))

    def test_local_repo_without_remote_is_reduced_mode(self):
        commit(self.repo, "first", date="2025-01-01T10:00:00+00:00")
        commit(self.repo, "second", name="Bora", email="bora@example.com", date="2025-03-01T10:00:00+00:00")
        report = self.run_preflight()
        self.assertTrue(report["ok"])
        self.assertEqual(report["branch"], "main")
        self.assertEqual(report["mode"], "reduced")
        self.assertEqual(report["mode_reason"], "the repository has no remote")
        self.assertEqual(report["history"]["commits"], 2)
        self.assertEqual(report["history"]["commit_author_emails"], 2)
        self.assertTrue(report["history"]["first_commit"].startswith("2025-01-01"))
        self.assertTrue(report["history"]["last_commit"].startswith("2025-03-01"))
        self.assertFalse(report["agent_traces"]["found"])

    def test_agent_recognized_only_by_explicit_trace(self):
        commit(self.repo, "by hand", date="2025-01-01T10:00:00+00:00")
        commit(self.repo, "with agent\n\nCo-Authored-By: Claude Opus 4 <noreply@anthropic.com>",
               date="2025-02-01T10:00:00+00:00")
        commit(self.repo, "pair\n\nCo-authored-by: Bora <bora@example.com>", date="2025-03-01T10:00:00+00:00")
        traces = self.run_preflight()["agent_traces"]
        self.assertTrue(traces["found"])
        self.assertEqual(traces["commits"], 1)
        self.assertEqual(traces["names"], {"Claude Opus 4": 1})
        self.assertTrue(traces["first_seen"].startswith("2025-02-01"))

    def test_service_accounts_are_neither_people_nor_agents(self):
        commit(self.repo, "feature")
        commit(self.repo, "bump", name="dependabot[bot]", email="49699333+dependabot[bot]@users.noreply.github.com")
        commit(self.repo, "lint", name="pre-commit-ci[bot]", email="ci@example.com")
        report = self.run_preflight()
        self.assertEqual(report["history"]["commit_author_emails"], 1)
        self.assertEqual(report["history"]["service_accounts"], ["dependabot[bot]", "pre-commit-ci[bot]"])
        self.assertFalse(report["agent_traces"]["found"])

    def test_agent_account_as_author_is_a_trace(self):
        commit(self.repo, "feature")
        commit(self.repo, "agent work", name="copilot-swe-agent[bot]", email="bot@example.com")
        report = self.run_preflight()
        self.assertEqual(report["history"]["commit_author_emails"], 1)
        self.assertEqual(report["agent_traces"]["names"], {"copilot-swe-agent[bot]": 1})

    def test_empty_repo_blocks(self):
        report = self.run_preflight()
        self.assertFalse(report["ok"])
        self.assertIn("no commits", report["problems"][0])

    def test_missing_path_blocks_without_guessing(self):
        report = self.run_preflight("no-such-repo")
        self.assertFalse(report["ok"])
        self.assertIn("neither a link nor an existing directory", report["problems"][0])

    def test_directory_that_is_not_a_repo_blocks(self):
        report = self.run_preflight(self.tmp.name)
        self.assertFalse(report["ok"])
        self.assertIn("not a git repository", report["problems"][0])

    def test_shallow_clone_blocks(self):
        commit(self.repo, "first")
        commit(self.repo, "second")
        shallow = os.path.join(self.tmp.name, "shallow")
        git(self.tmp.name, "clone", "--depth", "1", "file://" + self.repo, shallow)
        report = self.run_preflight(shallow)
        self.assertFalse(report["ok"])
        self.assertIn("shallow", report["problems"][0])


if __name__ == "__main__":
    unittest.main()
