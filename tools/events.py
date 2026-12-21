#!/usr/bin/env python3
"""Events: the moments after which the numbers are compared.

Usage:
  events.py detect --data DIR
  events.py list   --data DIR
  events.py add    --data DIR --date YYYY-MM-DD --type TYPE --title TEXT
                   [--certainty sure|unsure] [--importance major|minor]
                   [--evidence TEXT] [--source agent|user]
  events.py set    --data DIR ID [--certainty ...] [--importance ...] [--date ...] [--title ...]
  events.py remove --data DIR ID

`detect` finds what the repository itself shows and never touches events that
an agent or the user added or changed.
"""

import argparse
import collections
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from common import day, get_meta, is_agent, is_service, load_weights, open_db, parse_day, set_meta  # noqa: E402

FOUNDING_DAYS = 30
MIN_UNITS_FOR_PERSON_EVENT = 5
MAJOR_PERSON_UNITS = 20

PATH_EVENTS = (
    # (pattern, type, group that names the subject, title)
    (re.compile(r"^(CLAUDE\.md|AGENTS\.md|GEMINI\.md|\.cursorrules|\.github/copilot-instructions\.md)$"),
     "instructions", 1, "Agent instructions added: %s"),
    (re.compile(r"^(\.cursor/rules)/"), "instructions", 1, "Agent instructions added: %s"),
    (re.compile(r"^\.claude/(skills|commands|agents)/([^/]+)"), "skill", 2, "Agent skill added: %s"),
    (re.compile(r"^(\.mcp\.json|\.claude/settings\.json|\.cursor/mcp\.json)$"), "tool", 1, "Agent tool configuration added: %s"),
    (re.compile(r"^\.github/workflows/([^/]+)$"), "tool", 1, "CI workflow added: %s"),
    (re.compile(r"^(?:\.github/|docs/)?(CODEOWNERS)$"), "reviewers", 1, "CODEOWNERS added"),
)


def month(date):
    return date[:7]


def detect(args):
    db = open_db(args.data)
    weights = load_weights(args.weights)
    found = []   # (date, type, title, subject, certainty, importance, evidence)

    commits = db.execute("SELECT sha, date, agents, files, author_name FROM commits ORDER BY date").fetchall()
    units = db.execute("SELECT * FROM units WHERE landed=1 ORDER BY merged_at").fetchall()
    if not commits or not units:
        print(json.dumps({"ok": False, "error": "no history collected yet"}))
        return 1
    # The analyzed period starts with the first measured change, which is later than the first
    # commit when the analysis is limited to a period.
    start, end = min(day(u["merged_at"]) for u in units), max(day(c["date"]) for c in commits)

    # AI appears, and the primary model changes.
    by_month = collections.defaultdict(collections.Counter)
    first_seen = {}
    for commit in commits:
        for agent in json.loads(commit["agents"] or "[]"):
            by_month[month(day(commit["date"]))][agent] += 1
            first_seen.setdefault((month(day(commit["date"])), agent), (day(commit["date"]), commit["sha"]))
    first_trace = next((c for c in commits if json.loads(c["agents"] or "[]")), None)
    account_units = [u for u in units if any(k.startswith("account: ") for k in json.loads(u["agents"] or "{}"))]
    if first_trace or account_units:
        candidates = []
        if first_trace:
            candidates.append((day(first_trace["date"]), "commit %s names %s" % (
                first_trace["sha"][:10], ", ".join(json.loads(first_trace["agents"])))))
        if account_units:
            unit = account_units[0]
            candidates.append((day(unit["merged_at"]), "pull request #%s was opened by the account %s" % (
                unit["number"], unit["login"])))
        date, evidence = min(candidates)
        found.append((date, "ai_appeared", "First explicit trace of an AI agent", None, "sure", "major", evidence))
    primary = None
    for key in sorted(by_month):
        counts = by_month[key]
        name, count = counts.most_common(1)[0]
        total = sum(counts.values())
        if count < 10 or count / total < 0.4:
            continue
        if primary and name != primary:
            date, sha = first_seen[(key, name)]
            found.append((date, "model_changed", "Primary model changed: %s → %s" % (primary, name), name,
                          "sure" if count / total >= 0.5 else "unsure", "major",
                          "%d of %d agent-traced commits in %s name %s (first: %s)" % (count, total, key, name, sha[:10])))
        primary = name

    # Instructions, skills, tools: the first commit that adds each.
    seen, first_of_type = set(), set()
    for commit in commits:
        for path in json.loads(commit["files"] or "{}"):
            for pattern, kind, group, title in PATH_EVENTS:
                match = pattern.match(path)
                if not match:
                    continue
                subject = match.group(group)
                if (kind, subject) in seen:
                    continue
                seen.add((kind, subject))
                importance = "minor"
                if kind in ("instructions", "skill") and kind not in first_of_type:
                    importance = "major"
                first_of_type.add(kind)
                found.append((day(commit["date"]), kind, title % subject if "%s" in title else title, subject,
                              "sure", importance, "commit %s touches %s" % (commit["sha"][:10], path)))

    # People joining and leaving.
    activity = collections.defaultdict(list)
    seen_accounts = set()
    for unit in units:
        author = unit["author"] or ""
        if unit["kind"] == "pr" and unit["author_is_bot"]:
            # An app account is not a person. The first time one opens a pull request is an event of its own.
            if not is_service(author) and author not in seen_accounts:
                seen_accounts.add(author)
                found.append((day(unit["merged_at"]), "agent_account",
                              "Pull requests opened by the app account %s begin" % author, author, "sure", "major",
                              "pull request #%s is the first one opened by %s" % (unit["number"], author)))
            continue
        if author and not is_service(author) and not is_agent(author) and not author.endswith("[bot]"):
            activity[author].append(day(unit["merged_at"]))
    last_seen = {}
    for row in db.execute("SELECT author, MAX(created_at) FROM comments WHERE is_bot=0 GROUP BY 1"):
        last_seen[row[0]] = day(row[1])
    for person, days in activity.items():
        if len(days) < MIN_UNITS_FOR_PERSON_EVENT:
            continue
        importance = "major" if len(days) >= MAJOR_PERSON_UNITS else "minor"
        first, last = min(days), max(max(days), last_seen.get(person, ""))
        if (parse_day(first) - parse_day(start)).days > FOUNDING_DAYS:
            found.append((first, "person_joined", "%s joined" % person, person, "sure", importance,
                          "first merged change on %s; %d changes in total" % (first, len(days))))
        if (parse_day(end) - parse_day(last)).days >= weights["left_after_days"]:
            found.append((last, "person_left", "%s left" % person, person, "sure", importance,
                          "no activity after %s (%d days before the end of the history)" % (
                              last, (parse_day(end) - parse_day(last)).days)))

    # An app account starts reviewing: an AI reviewer joins the tooling.
    reviewer_bots = collections.defaultdict(list)
    for row in db.execute("SELECT author, created_at FROM comments WHERE is_bot=1 AND kind IN ('inline', 'review')"):
        if not is_service(row["author"]):
            reviewer_bots[row["author"]].append(day(row["created_at"]))
    for account, days_seen in reviewer_bots.items():
        if len(days_seen) >= 20:
            found.append((min(days_seen), "ai_reviewer", "Reviews by the app account %s begin" % account, account,
                          "sure", "major", "%d review comments by %s, the first on %s" % (
                              len(days_seen), account, min(days_seen))))

    # More reviewers per pull request.
    reviewers = collections.defaultdict(lambda: collections.defaultdict(set))
    unit_month = {u["id"]: month(day(u["merged_at"])) for u in units if u["kind"] == "pr"}
    unit_login = {u["id"]: u["login"] for u in units}
    for review in db.execute("SELECT unit_id, author, is_bot FROM reviews"):
        if review["unit_id"] in unit_month and not review["is_bot"] and review["author"] != unit_login[review["unit_id"]]:
            reviewers[unit_month[review["unit_id"]]][review["unit_id"]].add(review["author"])
    per_month = collections.Counter(unit_month.values())
    averages = [(m, sum(len(v) for v in reviewers[m].values()) / per_month[m]) for m in sorted(per_month)]
    for index in range(3, len(averages)):
        base = sum(a for _, a in averages[index - 3:index]) / 3
        key, value = averages[index]
        if value >= base + 0.5 and per_month[key] >= 10:
            if index + 1 < len(averages) and averages[index + 1][1] < base + 0.25:
                continue
            found.append((key + "-01", "reviewers", "More reviewers per pull request (%.1f → %.1f)" % (base, value),
                          None, "unsure", "minor",
                          "average number of human reviewers per merged pull request in %s against the three months before" % key))
            break

    # Agent-written changes become the majority.
    share = collections.defaultdict(lambda: [0, 0])
    for unit in units:
        bucket = share[month(day(unit["merged_at"]))]
        bucket[1] += 1
        bucket[0] += 1 if json.loads(unit["agents"] or "{}") else 0
    previous = None
    for key in sorted(share):
        with_agent, total = share[key]
        ratio = with_agent / total
        if previous is not None and previous < 0.5 <= ratio and total >= 10:
            found.append((key + "-01", "agent_majority",
                          "Changes with an agent trace became the majority (%d%%)" % round(ratio * 100),
                          None, "sure", "major",
                          "%d of %d changes merged in %s carry an explicit agent trace" % (with_agent, total, key)))
            break
        previous = ratio

    db.execute("DELETE FROM events WHERE source='auto'")
    kept = {(r["type"], r["subject"], r["date"]) for r in db.execute("SELECT type, subject, date FROM events")}
    # What was removed, or moved to another date, is not found again at the old one.
    kept |= {tuple(key) for key in get_meta(db, "events_not_to_detect", [])}
    for date, kind, title, subject, certainty, importance, evidence in sorted(found):
        if (kind, subject, date) not in kept:
            db.execute("INSERT INTO events(date, type, title, subject, certainty, importance, evidence, source)"
                       " VALUES (?,?,?,?,?,?,?,'auto')", (date, kind, title, subject, certainty, importance, evidence))
    db.commit()
    return list_(args)


def list_(args):
    db = open_db(args.data)
    rows = [dict(r) for r in db.execute("SELECT * FROM events ORDER BY date, id")]
    print(json.dumps({"ok": True, "events": rows}, indent=1, ensure_ascii=False))
    return 0


def forget(db, event):
    """Remember that a detected event was removed or moved, so that `detect` does not bring it back."""
    if event["source"] == "auto":
        keys = get_meta(db, "events_not_to_detect", [])
        keys.append([event["type"], event["subject"], event["date"]])
        set_meta(db, "events_not_to_detect", keys)


def valid_day(text):
    try:
        parse_day(text)
        return True
    except (ValueError, TypeError):
        return False


def add(args):
    db = open_db(args.data)
    if not valid_day(args.date):
        print(json.dumps({"ok": False, "error": "%s is not a date; use YYYY-MM-DD" % args.date}))
        return 1
    cursor = db.execute(
        "INSERT INTO events(date, type, title, subject, certainty, importance, evidence, source) VALUES (?,?,?,?,?,?,?,?)",
        (args.date, args.type, args.title, args.subject, args.certainty, args.importance, args.evidence, args.source))
    db.commit()
    print(json.dumps({"ok": True, "id": cursor.lastrowid}))
    return 0


def set_(args):
    db = open_db(args.data)
    event = db.execute("SELECT * FROM events WHERE id=?", (args.id,)).fetchone()
    if not event:
        print(json.dumps({"ok": False, "error": "no event with id %d" % args.id}))
        return 1
    if args.date is not None:
        if not valid_day(args.date):
            print(json.dumps({"ok": False, "error": "%s is not a date; use YYYY-MM-DD" % args.date}))
            return 1
        if args.date != event["date"]:
            forget(db, event)
    for column in ("certainty", "importance", "date", "title"):
        value = getattr(args, column)
        if value is not None:
            db.execute("UPDATE events SET %s=? WHERE id=?" % column, (value, args.id))
    # A changed event is no longer purely detected; keep it across `detect`.
    db.execute("UPDATE events SET source='agent' WHERE id=? AND source='auto'", (args.id,))
    db.commit()
    print(json.dumps({"ok": True}))
    return 0


def remove(args):
    db = open_db(args.data)
    event = db.execute("SELECT * FROM events WHERE id=?", (args.id,)).fetchone()
    if not event:
        print(json.dumps({"ok": False, "error": "no event with id %d" % args.id}))
        return 1
    forget(db, event)
    db.execute("DELETE FROM events WHERE id=?", (args.id,))
    db.commit()
    print(json.dumps({"ok": True}))
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("detect", "list"):
        p = sub.add_parser(name)
        p.add_argument("--data", required=True)
        p.add_argument("--weights")
    p = sub.add_parser("add")
    p.add_argument("--data", required=True)
    p.add_argument("--date", required=True)
    p.add_argument("--type", required=True)
    p.add_argument("--title", required=True)
    p.add_argument("--subject")
    p.add_argument("--certainty", choices=("sure", "unsure"), default="sure")
    p.add_argument("--importance", choices=("major", "minor"), default="major")
    p.add_argument("--evidence")
    p.add_argument("--source", choices=("agent", "user"), default="user")
    p = sub.add_parser("set")
    p.add_argument("--data", required=True)
    p.add_argument("id", type=int)
    p.add_argument("--certainty", choices=("sure", "unsure"))
    p.add_argument("--importance", choices=("major", "minor"))
    p.add_argument("--date")
    p.add_argument("--title")
    p = sub.add_parser("remove")
    p.add_argument("--data", required=True)
    p.add_argument("id", type=int)
    args = parser.parse_args(argv)
    return {"detect": detect, "list": list_, "add": add, "set": set_, "remove": remove}[args.command](args)


if __name__ == "__main__":
    sys.exit(main())
