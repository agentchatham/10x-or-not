#!/usr/bin/env python3
"""Check one repository and report what can be analyzed.

Usage: preflight.py <link-or-local-path> [--workdir DIR]

Prints one JSON object on stdout. Exit code 0 when the analysis can proceed,
1 when something blocks it (see "problems"). Standard library only.
"""

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from common import DEFAULT_WORKDIR, data_dir, is_agent, is_service, run, slugify  # noqa: E402

MIN_PYTHON = (3, 9)
URL_RE = re.compile(r"^(https?://|ssh://|git://|git@)", re.IGNORECASE)


def parse_remote(url):
    """Split a remote URL into provider, host, owner and repository name.

    The provider is None when the host is not one we recognize: the caller
    reports that instead of guessing.
    """
    url = (url or "").strip()
    match = re.match(r"^[\w.-]+@([^:/]+):(.+)$", url)  # git@host:owner/name.git
    if match:
        host, path = match.group(1), match.group(2)
    else:
        match = re.match(r"^[a-z+]+://(?:[^@/]+@)?([^/:]+)(?::\d+)?/(.+)$", url, re.IGNORECASE)
        if not match:
            return {"provider": None, "host": None, "owner": None, "name": None}
        host, path = match.group(1), match.group(2)

    host = host.lower()
    path = re.sub(r"\.git/?$", "", path.strip("/"))
    parts = [p for p in path.split("/") if p]

    if host == "github.com":
        provider = "github"
    elif "gitlab" in host:
        provider = "gitlab"
    elif host in ("dev.azure.com", "ssh.dev.azure.com") or host.endswith("visualstudio.com"):
        provider = "azure-devops"
        parts = [p for p in parts if p not in ("_git", "v3")]
    elif host == "bitbucket.org":
        provider = "bitbucket"
    else:
        provider = None

    if len(parts) < 2:
        return {"provider": provider, "host": host, "owner": None, "name": None}
    return {
        "provider": provider,
        "host": host,
        "owner": "/".join(parts[:-1]),
        "name": parts[-1],
    }


def repo_slug(remote, path):
    """A stable directory name for one repository's working data."""
    if remote and remote.get("name"):
        return slugify("%s__%s__%s" % (remote["host"], remote["owner"], remote["name"]))
    digest = hashlib.sha1(os.path.abspath(path).encode()).hexdigest()[:8]
    return slugify("local__%s__%s" % (os.path.basename(os.path.abspath(path)), digest))


def resolve_repo(target, workdir, problems):
    """Return (path to a git repository, remote URL or None)."""
    if URL_RE.match(target):
        info = parse_remote(target)
        if not info["name"]:
            problems.append("Could not read a repository name from the link: %s" % target)
            return None, target
        slug = repo_slug(info, None)
        dest = os.path.join(workdir, "repos", slug + ".git")
        if os.path.isdir(dest):
            code, _, err = run(["git", "fetch", "--prune", "origin", "+refs/heads/*:refs/heads/*"], cwd=dest)
            if code != 0:
                problems.append("Could not update the existing clone at %s: %s" % (dest, err))
                return None, target
        else:
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            code, _, err = run(["git", "clone", "--bare", target, dest], timeout=3600)
            if code != 0:
                problems.append(
                    "Could not clone %s. Check the link and that your git credentials "
                    "can read it. git said: %s" % (target, err.splitlines()[-1] if err else "nothing")
                )
                return None, target
        return dest, target

    path = os.path.abspath(os.path.expanduser(target))
    if not os.path.isdir(path):
        problems.append(
            "'%s' is neither a link nor an existing directory. Give a link "
            "(https://… or git@…) or the path to a local clone." % target
        )
        return None, None
    code, _, _ = run(["git", "rev-parse", "--git-dir"], cwd=path)
    if code != 0:
        problems.append("%s is not a git repository." % path)
        return None, None
    code, remote, _ = run(["git", "remote", "get-url", "origin"], cwd=path)
    if code != 0:
        code, names, _ = run(["git", "remote"], cwd=path)
        first = names.splitlines()[0] if code == 0 and names else None
        remote = run(["git", "remote", "get-url", first], cwd=path)[1] if first else None
    return path, remote or None


def default_branch(path):
    code, out, _ = run(["git", "symbolic-ref", "--short", "refs/remotes/origin/HEAD"], cwd=path)
    if code == 0 and out:
        return out
    code, out, _ = run(["git", "symbolic-ref", "--short", "HEAD"], cwd=path)
    if code == 0 and out and run(["git", "rev-parse", "--verify", "-q", out], cwd=path)[0] == 0:
        return out
    return None


def count(path, *rev_list_args):
    out = run(["git", "rev-list", "--count"] + list(rev_list_args), cwd=path)[1]
    return int(out) if out.isdigit() else None


def history(path, branch):
    """Size of the history, who wrote it and explicit traces of agents.

    The first-parent counts are what landed on the branch itself: one entry per merge or direct
    push to the branch. People and agent traces are read from every commit,
    because trailers live on the commits inside merged branches.
    """
    # Separators that are neither whitespace nor line breaks to Python.
    sep, trailer_sep = "\x01", "\x02"
    code, out, err = run(
        ["git", "log", "--use-mailmap",
         "--format=%aI" + sep + "%aN" + sep + "%aE" + sep
         + "%(trailers:key=Co-authored-by,valueonly,unfold,separator=%x02)",
         branch],
        cwd=path,
    )
    if code != 0:
        return None, err

    commits = 0
    first = last = None
    people = set()
    service_accounts = set()
    agents = {}
    agent_commits = 0
    agent_first = None

    for line in out.split("\n"):
        fields = line.split(sep)
        if len(fields) < 4:
            continue
        date, name, email, trailers = fields[:4]
        commits += 1
        first = date if first is None or date < first else first
        last = date if last is None or date > last else last

        found = set()
        if is_agent(name) and not is_service(name):
            found.add(name)
        elif name.endswith("[bot]") or is_service(name) or is_service(email):
            service_accounts.add(name)
        else:
            people.add(email.lower())
        for trailer in filter(None, trailers.split(trailer_sep)):
            if is_agent(trailer) and not is_service(trailer):
                found.add(re.sub(r"\s*<[^>]*>\s*$", "", trailer).strip())
        if found:
            agent_commits += 1
            agent_first = date if agent_first is None or date < agent_first else agent_first
            for who in found:
                agents[who] = agents.get(who, 0) + 1

    return {
        "commits": commits,
        "commits_on_the_branch_itself": count(path, "--first-parent", branch),
        "of_those_merges": count(path, "--first-parent", "--merges", branch),
        "first_commit": first,
        "last_commit": last,
        "commit_author_emails": len(people),
        "service_accounts": sorted(service_accounts),
        "agent_traces": {
            "found": bool(agents),
            "commits": agent_commits,
            "first_seen": agent_first,
            "names": dict(sorted(agents.items(), key=lambda kv: -kv[1])[:20]),
        },
    }, None


MERGED_PRS_QUERY = (
    "query($owner:String!,$name:String!){repository(owner:$owner,name:$name){"
    "merged:pullRequests(states:MERGED){totalCount} all:pullRequests{totalCount}}}"
)


def github_graphql(query, variables):
    """Returns (data or None, how we authenticated or None, error or None)."""
    if shutil.which("gh"):
        args = ["gh", "api", "graphql", "-f", "query=" + query]
        for key, value in variables.items():
            args += ["-f", "%s=%s" % (key, value)]
        code, out, err = run(args, timeout=60)
        if code == 0:
            try:
                return json.loads(out).get("data"), "gh", None
            except ValueError:
                return None, "gh", "gh returned something that is not JSON"
        gh_error = err.splitlines()[-1] if err else "gh failed"
    else:
        gh_error = None

    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if not token:
        return None, None, gh_error or "no gh CLI and no GH_TOKEN / GITHUB_TOKEN"
    request = urllib.request.Request(
        "https://api.github.com/graphql",
        data=json.dumps({"query": query, "variables": variables}).encode(),
        headers={"Authorization": "Bearer " + token, "User-Agent": "10x-or-not"},
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            body = json.loads(response.read().decode())
    except (urllib.error.URLError, ValueError) as exc:
        return None, "token", str(exc)
    if body.get("errors"):
        return None, "token", body["errors"][0].get("message", "GraphQL error")
    return body.get("data"), "token", None


def pull_requests(remote):
    """What we can reach on the provider. Never guesses: unknown stays unknown."""
    result = {"reachable": False, "via": None, "merged": None, "total": None, "reason": None}
    if not remote["provider"]:
        result["reason"] = (
            "the repository has no remote" if not remote["host"]
            else "the host %s is not a provider this tool knows" % remote["host"]
        )
        return result
    if remote["provider"] != "github":
        result["reason"] = "pull requests from %s are not supported yet" % remote["provider"]
        return result
    if not remote["owner"] or not remote["name"]:
        result["reason"] = "could not read owner and name from the remote"
        return result

    data, via, error = github_graphql(MERGED_PRS_QUERY, {"owner": remote["owner"], "name": remote["name"]})
    result["via"] = via
    repo = (data or {}).get("repository")
    if not repo:
        result["reason"] = "GitHub did not give access to %s/%s (%s)" % (
            remote["owner"], remote["name"], error or "repository not visible with these credentials")
        return result
    result["merged"] = repo["merged"]["totalCount"]
    result["total"] = repo["all"]["totalCount"]
    if result["merged"] == 0:
        result["reason"] = "the repository has no merged pull requests"
        return result
    result["reachable"] = True
    return result


def preflight(target, workdir):
    problems, warnings = [], []
    report = {"ok": False, "target": target, "problems": problems, "warnings": warnings}

    if sys.version_info < MIN_PYTHON:
        problems.append("Python %d.%d or newer is required; this is %s." % (
            MIN_PYTHON[0], MIN_PYTHON[1], sys.version.split()[0]))
    code, git_version, _ = run(["git", "--version"])
    if code != 0:
        problems.append("git is not installed or not on PATH.")
    report["requirements"] = {"python": sys.version.split()[0], "git": git_version or None}
    if problems:
        return report

    path, remote_url = resolve_repo(target, workdir, problems)
    if not path:
        return report
    report["path"] = path
    remote = parse_remote(remote_url) if remote_url else parse_remote("")
    report["remote"] = remote
    report["slug"] = repo_slug(remote, path)
    report["data"] = data_dir(workdir, report["slug"])

    if run(["git", "rev-parse", "--is-shallow-repository"], cwd=path)[1] == "true":
        problems.append(
            "The clone is shallow, so most of the history is missing. "
            "Run `git fetch --unshallow` in %s and try again." % path)
        return report

    branch = default_branch(path)
    if not branch:
        problems.append("The repository has no commits on a default branch.")
        return report
    report["branch"] = branch

    stats, error = history(path, branch)
    if stats is None:
        problems.append("Could not read the history of %s: %s" % (branch, error))
        return report
    report["history"] = {k: v for k, v in stats.items() if k != "agent_traces"}
    report["agent_traces"] = stats["agent_traces"]

    prs = pull_requests(remote)
    report["pull_requests"] = prs
    if prs["reachable"]:
        report["mode"] = "full"
        report["mode_reason"] = None
    else:
        report["mode"] = "reduced"
        report["mode_reason"] = prs["reason"]
        warnings.append(
            "No pull request data (%s). The analysis is less reliable: only outcome "
            "quality and throughput can be computed, not first-draft quality or "
            "reviewer scores." % prs["reason"])

    if stats["commits"] < 200:
        warnings.append(
            "Only %d commits on %s. Changes around events will mostly be below the "
            "threshold for showing a number." % (stats["commits"], branch))
    if not stats["agent_traces"]["found"]:
        warnings.append(
            "No explicit traces of AI agents (Co-Authored-By trailers or bot accounts). "
            "The repository is treated as having no agents unless the user says otherwise.")

    report["ok"] = True
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("repo", help="link or path to a local clone")
    parser.add_argument("--workdir", default=DEFAULT_WORKDIR,
                        help="where clones and working data go (default: %(default)s)")
    args = parser.parse_args(argv)
    report = preflight(args.repo, args.workdir)
    json.dump(report, sys.stdout, indent=2, ensure_ascii=False)
    sys.stdout.write("\n")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
