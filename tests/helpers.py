"""Shared by the test files: a synthetic git history, canned GitHub answers, and running a tool.

Standard library only. Everything is written inside the temporary directory the test owns.
"""

import contextlib
import datetime
import gc
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

TOOLS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "tools")
sys.path.insert(0, TOOLS)

import classify  # noqa: E402
import collect_git  # noqa: E402
import collect_github  # noqa: E402
import common  # noqa: E402

# The user's own git configuration must not decide what a test sees.
GIT_ENV = {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}


def git(cwd, *args, **env):
    full_env = dict(os.environ, **GIT_ENV)
    full_env.update(env)
    return subprocess.run(["git"] + list(args), cwd=cwd, check=True, capture_output=True, env=full_env)


def quiet(function, *args):
    """Run a tool's main() and return (exit code, what it printed, parsed)."""
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
        code = function(*args)
    return code, json.loads(out.getvalue())


def load(path):
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def dump(path, value):
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(value, handle)
    return path


def read(path):
    with open(path, encoding="utf-8") as handle:
        return handle.read()


def day(offset, base="2024-01-01"):
    """The date `offset` days after `base`, as YYYY-MM-DD."""
    return (datetime.date.fromisoformat(base) + datetime.timedelta(days=offset)).isoformat()


def at(offset, hour=10, base="2024-01-01"):
    """The same day as a timestamp, in the form GitHub uses."""
    return "%sT%02d:00:00Z" % (day(offset, base), hour)


def lines(prefix, count=10):
    return ["%s %d" % (prefix, i) for i in range(count)]


def release():
    """Let go of every database before its directory is deleted; Windows refuses to delete an open file."""
    common.close_all()
    gc.collect()


class Case(unittest.TestCase):
    """A test with its own temporary directory, shielded from the user's git configuration."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        patcher = mock.patch.dict(os.environ, GIT_ENV)
        patcher.start()
        cls.addClassCleanup(patcher.stop)
        cls.class_tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.class_tmp.cleanup)
        cls.addClassCleanup(release)   # runs first: cleanups run last in, first out

    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp_dir.cleanup)
        self.addCleanup(release)
        self.tmp = self.tmp_dir.name


class History:
    """A git history written in one go. Each commit sets whole files; None deletes one."""

    def __init__(self, path):
        self.path = path
        self.stream = []
        self.count = 0
        self.shas = []

    def commit(self, message, files, name="Ana", date="2024-01-01T10:00:00Z", email=None, parents=None):
        """Returns the commit's index into `shas`. `parents` defaults to the commit before it."""
        self.count += 1
        stamp = int(datetime.datetime.fromisoformat(date.replace("Z", "+00:00")).timestamp())
        who = "%s <%s> %d +0000" % (name, email or "%s@example.com" % name.lower().replace(" ", "."), stamp)
        text = message.encode("utf-8")
        out = ["commit refs/heads/main\n", "mark :%d\n" % self.count, "author %s\n" % who, "committer %s\n" % who,
               "data %d\n" % len(text), text, "\n"]
        if parents is None:
            parents = [self.count - 2] if self.count > 1 else []
        for position, parent in enumerate(parents):
            out.append("%s :%d\n" % ("from" if position == 0 else "merge", parent + 1))
        for path, content in files.items():
            if content is None:
                out.append("D %s\n" % path)
                continue
            if not isinstance(content, str):
                content = "\n".join(content) + "\n"
            blob = content.encode("utf-8")
            out += ["M 100644 inline %s\n" % path, "data %d\n" % len(blob), blob, "\n"]
        self.stream += [part if isinstance(part, bytes) else part.encode("utf-8") for part in out]
        return self.count - 1

    def build(self):
        os.makedirs(self.path, exist_ok=True)
        git(self.path, "init", "-b", "main")
        marks = os.path.join(self.path, ".git", "test-marks")
        subprocess.run(["git", "fast-import", "--quiet", "--export-marks=" + marks], cwd=self.path, check=True,
                       input=b"".join(self.stream), capture_output=True, env=dict(os.environ, **GIT_ENV))
        found = {}
        for line in read(marks).split("\n"):
            if line.strip():
                mark, sha = line.split()
                found[int(mark[1:])] = sha
        self.shas = [found[i + 1] for i in range(self.count)]
        return self.shas


# -- canned GitHub answers ----------------------------------------------------

def account(login, bot=False):
    return None if login is None else {"login": login, "__typename": "Bot" if bot else "User"}


def review(login, state, when, body="", bot=False):
    return {"author": account(login, bot), "state": state, "submittedAt": when, "body": body}


def comment(login, when, body, bot=False):
    return {"author": account(login, bot), "createdAt": when, "body": body}


def thread(path, line, comments, original_line=None):
    return {"path": path, "line": line, "originalLine": original_line, "comments": {"nodes": list(comments)}}


def pull_request(number, sha, title, author="ana", created=None, merged=None, body="", commits=None,
                 reviews=(), threads=(), comments=(), issues=(), labels=(), bot=False, totals=None):
    """One merged pull request as the GraphQL query returns it. `commits` is [(sha, when), ...]."""
    created = created or at(0, 8)
    merged = merged or at(0, 10)
    commits = [(sha, created)] if commits is None else commits
    totals = totals or {}
    return {
        "number": number, "title": title, "body": body, "url": "https://github.com/o/r/pull/%d" % number,
        "createdAt": created, "mergedAt": merged, "baseRefName": "main",
        "author": account(author, bot),
        "mergeCommit": {"oid": sha} if sha else None,
        "labels": {"nodes": [{"name": n} for n in labels]},
        "closingIssuesReferences": {"nodes": [{"number": n} for n in issues]},
        "commits": {"totalCount": totals.get("commits", len(commits)),
                    "nodes": [{"commit": {"oid": oid, "committedDate": when}} for oid, when in commits]},
        "reviews": {"totalCount": totals.get("reviews", len(reviews)), "nodes": list(reviews)},
        "reviewThreads": {"totalCount": totals.get("reviewThreads", len(threads)), "nodes": list(threads)},
        "comments": {"totalCount": totals.get("comments", len(comments)), "nodes": list(comments)},
    }


class FakeGitHub:
    """Stands in for the one function that sends a request. Serves pages; a string is an error."""

    def __init__(self, *pages):
        self.pages = pages
        self.calls = []

    def __call__(self, query, variables):
        self.calls.append((query, dict(variables)))
        index = int(variables.get("cursor", 0))
        page = self.pages[index]
        if callable(page):
            page = page()
        if isinstance(page, str):
            return None, "gh", page
        if page is None:
            return {"repository": None}, "gh", None
        return {"repository": {"pullRequests": {
            "pageInfo": {"hasNextPage": index + 1 < len(self.pages), "endCursor": str(index + 1)},
            "nodes": page}}}, "gh", None


def collect_prs(data, *pages, since=None, github=None):
    """Run collect_github.py against canned pages. Returns (exit code, output, the fake)."""
    fake = github or FakeGitHub(*pages)
    argv = ["--data", data, "--owner", "o", "--name", "r"] + (["--since", since] if since else [])
    with mock.patch.object(collect_github, "github_graphql", fake), \
            mock.patch.object(collect_github.time, "sleep") as sleep:
        code, out = quiet(collect_github.main, argv)
    fake.sleeps = sleep.call_count
    return code, out, fake


def collect(data, repo, *extra):
    return quiet(collect_git.main, ["--data", data, "--repo", repo, "--branch", "main", "--jobs", "4"] + list(extra))


# -- the database ---------------------------------------------------------------

def rows(data, sql, args=()):
    """Run one query and close the database again, so that Windows can delete the directory."""
    db = common.open_db(data)
    try:
        return [tuple(r) for r in db.execute(sql, args)]
    finally:
        db.close()


def execute(data, sql, args=()):
    db = common.open_db(data)
    try:
        db.execute(sql, args)
        db.commit()
    finally:
        db.close()


def meta(data, key, default=None):
    db = common.open_db(data)
    try:
        return common.get_meta(db, key, default)
    finally:
        db.close()


def unit_ids(data):
    return {title: unit for unit, title in rows(data, "SELECT id, title FROM units")}


def answer(data, folder, results, depth="title", source="test", name=None):
    """Import classification answers the way a model's answers file would be imported."""
    path = dump(os.path.join(folder, name or "%s-%d.answers.json" % (depth, len(os.listdir(folder)))),
                {"results": results})
    return quiet(classify.main, ["import", "--data", data, "--source", source, "--depth", depth, path])


def unit(unit_id, kind, confidence=0.9, repairs=None, **more):
    """One answer: a change that is wholly `kind`, or a mixture when `kind` is a dict."""
    result = {"id": unit_id, "parts": kind if isinstance(kind, dict) else {kind: 1.0}, "confidence": confidence}
    if repairs is not None:
        result["repairs"] = [r if isinstance(r, dict) else {"id": r, "confidence": 0.9} for r in repairs]
    result.update(more)
    return result


# -- a history long enough to compare two sides of an event ---------------------

EVENT_DAY = 90


def comparison_history(folder):
    """Ninety days before an event and ninety after, two people throughout. Returns (repo, data).

    Before (days 0-87, every third day): 12 features, 3 fixes that each repair one of them nine
    days after it merged, 15 chores. After: 16 features on days 90-105, 8 fixes on days 110-117
    that each repair one of those twenty days after it merged, and 8 features on days 172-179,
    which have been watched for less than thirty days when the history ends.
    """
    history = History(os.path.join(folder, "repo"))
    data = os.path.join(folder, "data")
    kinds, fixes = {}, {}

    def add(title, kind, path, content, when, index):
        history.commit(title, {path: content}, name="Ana" if index % 2 == 0 else "Bora", date=at(when))
        kinds[title] = kind

    def broken(prefix):
        return lines("repaired", 2) + lines(prefix)[2:]

    for i in range(12):
        add("before feature %d" % i, "feature", "b%d.py" % i, lines("b%d" % i), 3 * i, i)
    for i in range(12, 15):
        add("before fix %d" % i, "fix", "b%d.py" % (i - 3), broken("b%d" % (i - 3)), 3 * i, i)
        fixes["before fix %d" % i] = "before feature %d" % (i - 3)
    for i in range(15, 30):
        add("before chore %d" % i, "chore", "c%d.py" % i, lines("c%d" % i), 3 * i, i)
    for k in range(16):
        add("after feature %d" % k, "feature", "a%d.py" % k, lines("a%d" % k), EVENT_DAY + k, k)
    for k in range(8):
        add("after fix %d" % k, "fix", "a%d.py" % k, broken("a%d" % k), EVENT_DAY + 20 + k, k)
        fixes["after fix %d" % k] = "after feature %d" % k
    for k in range(16, 24):
        add("after feature %d" % k, "feature", "a%d.py" % k, lines("a%d" % k), EVENT_DAY + 66 + k, k)
    history.build()
    collect(data, history.path)
    ids = unit_ids(data)
    answer(data, folder, [unit(ids[title], kind) for title, kind in kinds.items()], name="first.answers.json")
    answer(data, folder, [unit(ids[fix], "fix", repairs=[ids[target]]) for fix, target in fixes.items()],
           depth="diff", name="second.answers.json")
    return history.path, data


def copy_data(source, folder):
    """A private copy of a collected database, so that one test's imports do not reach the next."""
    data = os.path.join(folder, "data")
    os.makedirs(data)
    with open(os.path.join(source, "10x.db"), "rb") as original, open(os.path.join(data, "10x.db"), "wb") as copy:
        copy.write(original.read())
    return data


def comparison_events(data):
    """Five events on the comparison history: a group of two, one on its own, a minor and an uncertain one."""
    import events

    def add(when, title, kind="skill", *extra):
        quiet(events.main, ["add", "--data", data, "--date", day(when), "--type", kind, "--title", title] + list(extra))

    add(EVENT_DAY, "Agents arrive", "ai_appeared", "--evidence", "the user said so")
    add(EVENT_DAY + 21, "Skill added")                      # exactly three weeks later
    add(EVENT_DAY + 43, "Model changed", "model_changed")   # 22 days after the one before
    add(EVENT_DAY + 5, "CI added", "tool", "--importance", "minor")
    add(60, "Maybe a new process", "process", "--certainty", "unsure")
