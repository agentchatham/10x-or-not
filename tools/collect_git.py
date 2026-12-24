#!/usr/bin/env python3
"""Read the git history: commits, which unit each belongs to, and whose lines each replaced.

Usage: collect_git.py --data DIR --repo PATH --branch BRANCH [--jobs N]

Run after collect_github.py when pull requests are available. Safe to stop and
run again: commits already scanned are not scanned twice.
"""

import argparse
import collections
import concurrent.futures
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from common import (  # noqa: E402
    day, is_agent, is_excluded_path, is_service, model_name, get_meta, open_db, run, set_meta,
)

SEP, TRAILER_SEP, END = "\x01", "\x02", "\x03"
HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
BLAME_RE = re.compile(r"^([0-9a-f]{40}) \d+ (\d+)(?: \d+)?$")
DIRECT_GAP_HOURS = 8
MAX_RANGES = 50


def read_commits(db, repo, branch):
    code, out, err = run(
        ["git", "log", "--use-mailmap",
         "--format=%H" + SEP + "%P" + SEP + "%aN" + SEP + "%aE" + SEP + "%aI" + SEP + "%s" + SEP
         + "%(trailers:key=Co-authored-by,valueonly,unfold,separator=%x02)" + END,
         branch],
        cwd=repo, timeout=3600)
    if code != 0:
        raise SystemExit("git log failed: %s" % err)
    rows = []
    for record in out.split(END):
        fields = record.strip("\n").split(SEP)
        if len(fields) < 7:
            continue
        sha, parents, name, email, date, subject, trailers = fields[:7]
        agents = set()
        if is_agent(name + " " + email) and not is_service(name):
            agents.add(model_name(name))
        for trailer in filter(None, trailers.split(TRAILER_SEP)):
            if is_agent(trailer) and not is_service(trailer):
                agents.add(model_name(trailer))
        rows.append((sha, parents, name, email, date, subject, json.dumps(sorted(agents))))
    db.executemany(
        "INSERT INTO commits(sha, parents, author_name, author_email, date, subject, agents)"
        " VALUES (?,?,?,?,?,?,?) ON CONFLICT(sha) DO UPDATE SET author_name=excluded.author_name,"
        " author_email=excluded.author_email, agents=excluded.agents", rows)
    return len(rows)


def parse_diff(text):
    """Per file: lines added, and the ranges of old lines that were removed or replaced.

    Returns {new path: (old path or None, added, [(first, last), ...])}.
    """
    files = {}
    old = new = None
    minus = plus = 0   # content lines still expected in the current hunk
    for line in text.split("\n"):
        if minus or plus:
            if line.startswith("-") and minus:
                minus -= 1
                continue
            if line.startswith("+") and plus:
                plus -= 1
                continue
            if line.startswith("\\"):
                continue
            minus = plus = 0
        if line.startswith("diff --git "):
            old = new = None
        elif line.startswith("--- "):
            old = None if line[4:] == "/dev/null" else line[4:].split("\t")[0][2:]
        elif line.startswith("+++ "):
            new = None if line[4:] == "/dev/null" else line[4:].split("\t")[0][2:]
        else:
            match = HUNK_RE.match(line)
            if not match:
                continue
            start, count = int(match.group(1)), int(match.group(2) or 1)
            added = int(match.group(4) or 1)
            minus, plus = count, added
            path = new or old
            if not path or is_excluded_path(path):
                continue
            entry = files.setdefault(path, [old, 0, []])
            entry[1] += added
            if count and old:
                entry[2].append((start, start + count - 1))
    return files


def scan_commit(repo, sha, has_parent, ignore_revs):
    """Returns (sha, {path: [added, deleted]}, {(origin sha, path): lines})."""
    code, out, _ = run(
        ["git", "-c", "core.quotepath=off", "diff-tree", "-p", "-r", "-M", "-w", "-U0",
         "--no-color", "--no-ext-diff", "--root", "--no-commit-id", sha],
        cwd=repo, timeout=900)
    if code != 0:
        return sha, None, None
    stats, origins = {}, collections.Counter()
    for path, (old, added, ranges) in parse_diff(out).items():
        deleted = sum(last - first + 1 for first, last in ranges)
        stats[path] = [added, deleted]
        if not ranges or not has_parent:
            continue
        wanted = set()
        for first, last in ranges:
            wanted.update(range(first, last + 1))
        args = ["git", "blame", "-w", "-M", "--porcelain"]
        if ignore_revs:
            args += ["--ignore-revs-file", ignore_revs]
        if len(ranges) <= MAX_RANGES:
            for first, last in ranges:
                args += ["-L", "%d,%d" % (first, last)]
        else:
            args += ["-L", "%d,%d" % (min(wanted), max(wanted))]
        code, blame, _ = run(args + [sha + "^", "--", old], cwd=repo, timeout=900)
        if code != 0:
            continue
        for line in blame.split("\n"):
            match = BLAME_RE.match(line)
            if match and int(match.group(2)) in wanted:
                origins[(match.group(1), old)] += 1
    return sha, stats, origins


def scan(db, repo, jobs, since=None):
    ignore_revs = None
    for name in (".git-blame-ignore-revs",):
        code, text, _ = run(["git", "show", "HEAD:" + name], cwd=repo)
        if code == 0 and text.strip():
            ignore_revs = os.path.join(os.path.dirname(db.execute("PRAGMA database_list").fetchone()[2]), name)
            with open(ignore_revs, "w", encoding="utf-8") as handle:
                handle.write(text + "\n")
    todo = db.execute("SELECT sha, parents, date FROM commits WHERE scanned=0").fetchall()
    todo = [(r["sha"], r["parents"]) for r in todo
            if len(r["parents"].split()) < 2 and (since is None or day(r["date"]) >= since)]
    done = failed = 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=jobs) as pool:
        futures = [pool.submit(scan_commit, repo, sha, bool(parents), ignore_revs) for sha, parents in todo]
        for future in concurrent.futures.as_completed(futures):
            sha, stats, origins = future.result()
            done += 1
            if stats is None:
                failed += 1
                continue
            db.execute("UPDATE commits SET scanned=1, added=?, deleted=?, files=? WHERE sha=?",
                       (sum(v[0] for v in stats.values()), sum(v[1] for v in stats.values()),
                        json.dumps(stats), sha))
            db.executemany("INSERT OR REPLACE INTO replaced(src_sha, dst_sha, path, lines) VALUES (?,?,?,?)",
                           [(sha, origin, path, lines) for (origin, path), lines in origins.items()])
            if done % 200 == 0:
                db.commit()
                print("scanned %d of %d commits" % (done, len(todo)), file=sys.stderr)
    db.execute("UPDATE commits SET scanned=1 WHERE scanned=0 AND parents LIKE '% %'")
    # (commits from before the period stay unscanned: they are only ever blamed, never measured)
    db.commit()
    return len(todo), failed


def assign_units(db, repo, branch, since=None):
    """Decide which unit each commit belongs to. The innermost unit wins."""
    db.execute("UPDATE commits SET unit_id=NULL")
    existing = {r["key"]: r["id"] for r in db.execute("SELECT id, key FROM units WHERE kind!='pr'")}
    used = set()
    commits = {r["sha"]: r for r in db.execute("SELECT * FROM commits")}
    owner = {}

    def other_unit(kind, key, title, author, merged_at, created_at):
        """A unit that is not a pull request keeps its id (and classification) across runs."""
        if key in existing:
            db.execute("UPDATE units SET kind=?, title=?, author=?, merged_at=?, created_at=? WHERE id=?",
                       (kind, title, author, merged_at, created_at, existing[key]))
            used.add(existing[key])
            return existing[key]
        unit = db.execute(
            "INSERT INTO units(kind, key, title, author, merged_at, created_at) VALUES (?,?,?,?,?,?)",
            (kind, key, title, author, merged_at, created_at)).lastrowid
        used.add(unit)
        return unit

    def members(merge_sha):
        code, out, _ = run(["git", "rev-list", merge_sha + "^1.." + merge_sha], cwd=repo)
        return [s for s in out.split("\n") if s in commits] if code == 0 else []

    def take(shas, unit):
        mine = [s for s in shas if s not in owner]
        for sha in mine:
            owner[sha] = unit
        return mine

    prs = db.execute("SELECT id, number, merged_at FROM units WHERE kind='pr' ORDER BY merged_at").fetchall()
    not_landed = 0

    merges = []
    for pr in prs:
        info = {r["date"]: r["sha"] for r in db.execute(
            "SELECT sha, date FROM pr_commits WHERE unit_id=? AND (date='merge' OR date LIKE 'count:%')",
            (pr["id"],))}
        sha = info.get("merge")
        count = next((int(k.split(":")[1]) for k in info if k.startswith("count:")), 1)
        if not sha or sha not in commits:
            not_landed += 1
            continue
        parents = commits[sha]["parents"].split()
        if len(parents) >= 2:
            merges.append((pr["id"], sha))
            continue
        # Squash merge: the one commit is the pull request.
        take([sha], pr["id"])
        if count > 1 and "(#%d)" % pr["number"] not in commits[sha]["subject"]:
            # Rebase merge: the pull request's commits landed one by one.
            cursor = sha
            for _ in range(count - 1):
                parents = commits[cursor]["parents"].split()
                if len(parents) != 1 or parents[0] not in commits or parents[0] in owner:
                    break
                cursor = parents[0]
                take([cursor], pr["id"])

    # Then by the commits each pull request lists. A commit listed by several
    # (stacked pull requests) belongs to the one with the shortest list: the
    # one it was written for.
    listed = collections.defaultdict(list)
    for row in db.execute("SELECT unit_id, sha FROM pr_commits WHERE sha IS NOT NULL AND date NOT IN ('merge')"
                          " AND date NOT LIKE 'count:%'"):
        if row["sha"] in commits:
            listed[row["unit_id"]].append(row["sha"])
    for unit_id in sorted(listed, key=lambda u: len(listed[u])):
        take(listed[unit_id], unit_id)

    # Then whatever a merge commit brought in that nobody has claimed yet.
    for unit_id, sha in merges:
        take(members(sha), unit_id)

    # Merges on the branch that no pull request explains.
    code, out, _ = run(["git", "rev-list", "--first-parent", "--merges", "--reverse", branch], cwd=repo)
    for sha in filter(None, out.split("\n")):
        if sha in owner or sha not in commits:
            continue
        if since and day(commits[sha]["date"]) < since:
            continue
        free = [s for s in members(sha) if s not in owner and len(commits[s]["parents"].split()) < 2]
        if not free:
            continue
        unit = other_unit("merge", sha, commits[sha]["subject"], commits[sha]["author_name"],
                          commits[sha]["date"], min(commits[s]["date"] for s in free))
        take(free + [sha], unit)

    # Whatever is left was pushed directly: group one author's consecutive work.
    loose = sorted((c for s, c in commits.items() if s not in owner and len(c["parents"].split()) < 2
                    and (since is None or day(c["date"]) >= since)),
                   key=lambda c: (c["author_email"], c["date"]))
    group = []

    def flush():
        if not group:
            return
        title = group[0]["subject"] + (" (and %d more commits)" % (len(group) - 1) if len(group) > 1 else "")
        unit = other_unit("direct", group[0]["sha"], title, group[0]["author_name"],
                          group[-1]["date"], group[0]["date"])
        take([c["sha"] for c in group], unit)

    for commit in loose:
        if group and (commit["author_email"] != group[-1]["author_email"]
                      or hours_between(group[-1]["date"], commit["date"]) > DIRECT_GAP_HOURS):
            flush()
            group = []
        group.append(commit)
    flush()

    for key, unit in existing.items():
        if unit not in used:
            db.execute("DELETE FROM unit_class WHERE unit_id=?", (unit,))
            db.execute("DELETE FROM units WHERE id=?", (unit,))
    db.executemany("UPDATE commits SET unit_id=? WHERE sha=?", [(u, s) for s, u in owner.items()])
    return not_landed


def hours_between(first, second):
    import datetime
    a = datetime.datetime.fromisoformat(first.replace("Z", "+00:00"))
    b = datetime.datetime.fromisoformat(second.replace("Z", "+00:00"))
    return abs((b - a).total_seconds()) / 3600.0


def roll_up(db):
    """Unit sizes, authors, agent traces and unit-to-unit edges from the commit data."""
    db.execute("DELETE FROM edges")
    db.execute(
        "INSERT INTO edges(src, dst, path, lines) SELECT s.unit_id, d.unit_id, r.path, SUM(r.lines)"
        " FROM replaced r JOIN commits s ON s.sha=r.src_sha JOIN commits d ON d.sha=r.dst_sha"
        " WHERE s.unit_id IS NOT NULL AND d.unit_id IS NOT NULL AND s.unit_id != d.unit_id"
        " GROUP BY 1, 2, 3")
    self_replaced = dict(db.execute(
        "SELECT s.unit_id, SUM(r.lines) FROM replaced r JOIN commits s ON s.sha=r.src_sha"
        " JOIN commits d ON d.sha=r.dst_sha WHERE s.unit_id = d.unit_id GROUP BY 1").fetchall())

    per_unit = collections.defaultdict(list)
    for commit in db.execute("SELECT * FROM commits WHERE unit_id IS NOT NULL"):
        per_unit[commit["unit_id"]].append(commit)

    # The name someone commits under and the account they open pull requests with
    # are one person when nearly all commits under that name sit in that account's
    # pull requests.
    # Accounts the user said are agents (identities.py agent) are treated as app accounts are.
    for account in get_meta(db, "agent_accounts", []):
        db.execute("UPDATE units SET author_is_bot=1 WHERE kind='pr' AND login=?", (account,))
        for table in ("reviews", "comments"):
            db.execute("UPDATE %s SET is_bot=1 WHERE author=?" % table, (account,))
    logins = {u["id"]: u["login"] for u in db.execute("SELECT id, login FROM units WHERE kind='pr' AND author_is_bot=0")}
    seen = collections.defaultdict(collections.Counter)
    for unit_id, commits in per_unit.items():
        if unit_id in logins:
            for commit in commits:
                seen[commit["author_name"]][logins[unit_id]] += 1
    name_to_login = {}
    for name, counts in seen.items():
        login, count = counts.most_common(1)[0]
        if count >= 3 and count / sum(counts.values()) >= 0.8:
            name_to_login[name] = login
    for unit in db.execute("SELECT * FROM units").fetchall():
        commits = [c for c in per_unit.get(unit["id"], []) if len(c["parents"].split()) < 2]
        files, agents, by_author = set(), collections.Counter(), collections.Counter()
        for commit in commits:
            files.update(json.loads(commit["files"] or "{}"))
            for agent in json.loads(commit["agents"] or "[]"):
                agents[agent] += 1
            if not is_service(commit["author_name"]):
                by_author[commit["author_name"]] += commit["added"] + 1
        author = unit["login"] if unit["kind"] == "pr" else unit["author"]
        if unit["kind"] == "pr" and unit["author_is_bot"]:
            # An app opened the pull request. That account is an explicit trace of an
            # agent, and it is not a person: who stands behind it is not known.
            if not is_service(unit["login"]):
                agents["account: " + unit["login"]] += 1
        elif unit["kind"] != "pr" and by_author:
            name = by_author.most_common(1)[0][0]
            author = name_to_login.get(name, name)
        db.execute(
            "UPDATE units SET landed=?, added=?, deleted=?, self_replaced=?, files=?, agents=?, author=?"
            " WHERE id=?",
            (1 if commits else 0, sum(c["added"] for c in commits), sum(c["deleted"] for c in commits),
             self_replaced.get(unit["id"], 0) or 0, len(files), json.dumps(dict(agents)), author, unit["id"]))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--data", required=True)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--branch", required=True)
    parser.add_argument("--jobs", type=int, default=min(16, (os.cpu_count() or 2)))
    parser.add_argument("--rescan", action="store_true", help="scan every commit again")
    parser.add_argument("--since", help="YYYY-MM-DD: only measure work from this day on (older history is still "
                                        "read, to know whose lines are replaced)")
    args = parser.parse_args(argv)

    db = open_db(args.data)
    if args.rescan:
        db.execute("UPDATE commits SET scanned=0")
        db.execute("DELETE FROM replaced")
    total = read_commits(db, args.repo, args.branch)
    db.commit()
    scanned, failed = scan(db, args.repo, args.jobs, args.since)
    not_landed = assign_units(db, args.repo, args.branch, args.since)
    roll_up(db)
    set_meta(db, "git", {"repo": os.path.abspath(args.repo), "branch": args.branch, "commits": total,
                         "prs_not_landed": not_landed, "scan_failed": failed, "since": args.since})
    db.commit()
    kinds = dict(db.execute("SELECT kind, COUNT(*) FROM units WHERE landed=1 GROUP BY 1").fetchall())
    print(json.dumps({
        "ok": True, "commits": total, "scanned_now": scanned,
        "scanned_in_an_earlier_run": total - scanned - db.execute(
            "SELECT COUNT(*) FROM commits WHERE parents LIKE '% %'").fetchone()[0],
        "scan_failed": failed,
        "units_landed": kinds, "pull_requests_not_landed": not_landed,
        "edges": db.execute("SELECT COUNT(*) FROM (SELECT 1 FROM edges GROUP BY src, dst)").fetchone()[0],
        "lines_replaced": db.execute("SELECT COALESCE(SUM(lines),0) FROM edges").fetchone()[0],
    }))
    return 0


if __name__ == "__main__":
    sys.exit(main())
