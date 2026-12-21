#!/usr/bin/env python3
"""Hand units and review comments to a model for classification, and take the answers back.

Usage:
  classify.py export --data DIR --out DIR [--units-per-file N] [--comments-per-file N]
  classify.py import --data DIR --source MODEL [--depth title|diff|audit] FILE [FILE ...]
  classify.py deep   --data DIR --repo PATH --out DIR [--audit N]
  classify.py status --data DIR

`export` first records what can be told without a model (reverts, dependency
bumps, documentation-only changes), then writes the rest as JSON files.
`deep` writes, with their diffs, the changes that decide the quality numbers:
everything that may be a fix, everything classified with low confidence, and a
sample of the rest. A stronger model reads those and also says which earlier
change each fix repairs. `import` checks every answer and refuses the ones
that do not fit the format.
"""

import argparse
import collections
import datetime
import glob
import json
import os
import random
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from common import (  # noqa: E402
    SEVERITIES, UNIT_TYPES, get_meta, is_excluded_path, is_service, open_db, run, set_meta,
)

SURE = 0.8   # a prior at or above this is not sent to a model

PREFIX_RE = re.compile(r"^(\w+)(\([^)]*\))?!?:\s")
DOC_RE = re.compile(r"(\.(md|mdx|rst|txt|adoc)$)|(^|/)docs?/", re.IGNORECASE)
PREFIX_PRIOR = {
    "feat": ("feature", 0.7), "feature": ("feature", 0.7),
    "fix": ("fix", 0.7), "bugfix": ("fix", 0.7), "hotfix": ("fix", 0.7),
    "refactor": ("evolutive_refactor", 0.3),
    "perf": ("evolutive_refactor", 0.5),
    "chore": ("chore", 0.85), "docs": ("chore", 0.9), "doc": ("chore", 0.9), "ci": ("chore", 0.9),
    "build": ("chore", 0.85), "style": ("chore", 0.9), "test": ("chore", 0.85), "tests": ("chore", 0.85),
    "release": ("chore", 0.9),
}


def prior(unit, paths):
    """What the title and the file list say on their own: (type, confidence) or None."""
    title = (unit["title"] or "").strip()
    if unit["added"] + unit["deleted"] == 0:
        return "chore", 1.0, "no countable lines"
    if re.match(r"^revert\b", title, re.IGNORECASE):
        return "revert", 0.95, "title says revert"
    if is_service(unit["author"]) or re.match(r"^(bump|update dependency|chore\(deps\))", title, re.IGNORECASE):
        return "chore", 0.95, "dependency update"
    if re.match(r"^(release|back-?merge)\b", title, re.IGNORECASE):
        return "chore", 0.9, "release bookkeeping"
    if paths and all(DOC_RE.search(p) for p in paths):
        return "chore", 0.9, "documentation only"
    match = PREFIX_RE.match(title)
    if match and match.group(1).lower() in PREFIX_PRIOR:
        kind, confidence = PREFIX_PRIOR[match.group(1).lower()]
        return kind, confidence, "title prefix '%s'" % match.group(1)
    return None


def days_between(first, second):
    a = datetime.datetime.fromisoformat(first.replace("Z", "+00:00"))
    b = datetime.datetime.fromisoformat(second.replace("Z", "+00:00"))
    return round((b - a).total_seconds() / 86400.0, 1)


def label(unit):
    return "#%d" % unit["number"] if unit["number"] else "unit %d" % unit["id"]


def set_aside(out, prefixes):
    """Clear the files of an earlier run out of the way. Answers nobody imported yet cost tokens
    to produce, so they are moved to `previous/`, not deleted."""
    os.makedirs(out, exist_ok=True)
    for prefix in prefixes:
        for old in glob.glob(os.path.join(out, prefix + "-*.json")):
            if old.endswith(".answers.json"):
                os.makedirs(os.path.join(out, "previous"), exist_ok=True)
                os.replace(old, os.path.join(out, "previous", os.path.basename(old)))
            else:
                os.remove(old)


def export(args):
    db = open_db(args.data)
    set_aside(args.out, ("units", "comments"))

    units = {u["id"]: u for u in db.execute("SELECT * FROM units WHERE landed=1")}
    files = collections.defaultdict(collections.Counter)
    subjects = collections.defaultdict(list)
    for commit in db.execute("SELECT unit_id, subject, files, parents FROM commits WHERE unit_id IS NOT NULL ORDER BY date"):
        if len(commit["parents"].split()) > 1:
            continue
        subjects[commit["unit_id"]].append(commit["subject"])
        for path, (added, deleted) in json.loads(commit["files"] or "{}").items():
            files[commit["unit_id"]][path] += added + deleted

    for unit in units.values():
        guess = prior(unit, list(files[unit["id"]]))
        if guess:
            db.execute(
                "INSERT INTO unit_class(unit_id, parts, confidence, summary, source) VALUES (?,?,?,?,'prior')"
                " ON CONFLICT(unit_id) DO UPDATE SET parts=excluded.parts, confidence=excluded.confidence,"
                " summary=excluded.summary WHERE unit_class.source='prior'",
                (unit["id"], json.dumps({guess[0]: 1.0}), guess[1], guess[2]))
    db.commit()

    known = {r["unit_id"]: r for r in db.execute("SELECT * FROM unit_class")}
    replaces = collections.defaultdict(list)
    for edge in db.execute("SELECT src, dst, SUM(lines) AS lines FROM edges GROUP BY src, dst"):
        replaces[edge["src"]].append((edge["lines"], edge["dst"]))

    items = []
    for unit in sorted(units.values(), key=lambda u: u["merged_at"]):
        have = known.get(unit["id"])
        if have and (have["source"] != "prior" or have["confidence"] >= SURE):
            continue
        targets = []
        for lines, dst_id in sorted(replaces[unit["id"]], reverse=True)[:6]:
            dst = units.get(dst_id)
            if not dst:
                continue
            size = max(dst["added"] - dst["self_replaced"], 1)
            targets.append({
                "what": "%s %s" % (label(dst), (dst["title"] or "")[:90]),
                "lines_replaced": lines,
                "share_of_it": round(min(lines / size, 1.0), 2),
                "days_after_it_merged": days_between(dst["merged_at"], unit["merged_at"]),
                "same_author": dst["author"] == unit["author"],
            })
        item = {
            "id": unit["id"],
            "what": label(unit),
            "title": unit["title"],
            "description": (unit["body"] or "")[:1500],
            "commit_subjects": subjects[unit["id"]][:15],
            "files": ["%s (%d)" % (p, n) for p, n in files[unit["id"]].most_common(12)],
            "files_total": len(files[unit["id"]]),
            "lines_added": unit["added"],
            "lines_removed": unit["deleted"],
            "replaces_lines_of": targets,
        }
        if have:
            item["hint"] = "%s (%s)" % (list(json.loads(have["parts"]))[0], have["summary"])
        items.append(item)

    unit_files = write_batches(args.out, "units", items, args.units_per_file)

    titles = {u["id"]: (u["title"], u["author"]) for u in units.values()}
    done = {r[0] for r in db.execute("SELECT comment_id FROM comment_class")}
    comment_items = []
    commands = 0
    for comment in db.execute("SELECT * FROM comments ORDER BY unit_id, created_at").fetchall():
        # Only people's comments are scored. An AI reviewer is part of the tooling that produces
        # the change, not a judge of it: its arrival is an event, its comments are not a penalty.
        if (comment["id"] in done or comment["unit_id"] not in units or comment["is_bot"]
                or is_service(comment["author"])):
            continue
        if not (comment["followed_by_commit"] or comment["kind"] == "inline"):
            continue
        if COMMAND_RE.match(comment["body"] or ""):
            # A command to a bot ("/review", "recheck") or a CLA signature says nothing about the change.
            db.execute("INSERT OR REPLACE INTO comment_class(comment_id, severity, confidence, source)"
                       " VALUES (?, 'question', 1.0, 'rule')", (comment["id"],))
            commands += 1
            continue
        title, author = titles[comment["unit_id"]]
        comment_items.append({
            "id": comment["id"],
            "on": (title or "")[:90],
            "by_author_of_the_change": comment["author"] == author,
            "file": comment["path"],
            "text": comment["body"][:500],
        })
    db.commit()
    comment_files = write_batches(args.out, "comments", comment_items, args.comments_per_file)

    print(json.dumps({
        "ok": True,
        "units_total": len(units),
        "units_settled_without_a_model": len(units) - len(items),
        "units_to_classify": len(items), "unit_files": unit_files,
        "comments_settled_without_a_model": commands,
        "comments_to_classify": len(comment_items), "comment_files": comment_files,
        "cost": cost(unit_files + comment_files),
        "answer_format": {
            "units": {"results": [{"id": 1, "parts": {"feature": 0.7, "fix": 0.3},
                                   "confidence": 0.85}]},
            "comments": {"results": [{"id": 1, "severity": "bug", "confidence": 0.8}]},
            "unit_types": list(UNIT_TYPES), "severities": list(SEVERITIES),
        },
    }, indent=2))
    return 0


# Comments that are a command to a bot or a CLA signature, not a remark about the change.
COMMAND_RE = re.compile(r"\s*(/[a-z][\w-]*(\s|$)|recheck\s*$|I have read the CLA\b)", re.IGNORECASE)

TEST_RE = re.compile(r"(^|/)(tests?|spec|__tests__)/|(_test|_spec|\.test|\.spec)\.", re.IGNORECASE)
# Characters of diff shown per change, and per file within it. Measured on 90 changes: with half
# this much diff the answers differ from the full reading no more than two full readings differ.
DIFF_BUDGET = 4500
FILE_BUDGET = 1500
# A first pass this sure of a fix (share, confidence) was confirmed by the diff 98.7% of the time
# over 1,800 changes. Such a change is shown without its diff, only to say what it repairs; that
# answer, too, moved no more than between two full readings. With no candidates it is not shown at all.
SURE_FIX = (0.9, 0.85)
NO_DIFF = ("[not shown. The type of this change is already settled: it is a fix. Decide what it repairs "
           "from the description, the commit subjects and the candidates.]")


def diff_excerpt(repo, shas):
    """The change itself, cut to what a reader needs: code first, then tests, then documentation."""
    per_file = collections.OrderedDict()
    for sha in shas:
        code, out, _ = run(["git", "-c", "core.quotepath=off", "show", "--format=", "--no-color", "--no-ext-diff",
                            "-M", "-U2", sha], cwd=repo, timeout=300)
        if code != 0:
            continue
        path = None
        for line in out.split("\n"):
            if line.startswith("diff --git "):
                path = line.split(" b/", 1)[-1]
                continue
            if path is None or is_excluded_path(path) or line.startswith(("index ", "--- ", "+++ ", "new file", "deleted file", "similarity", "rename ")):
                continue
            per_file.setdefault(path, []).append(line)

    def rank(path):
        return 2 if DOC_RE.search(path) else 1 if TEST_RE.search(path) else 0

    chunks, used = [], 0
    for path in sorted(per_file, key=lambda p: (rank(p), -len(per_file[p]))):
        text = "\n".join(per_file[path])
        if len(text) > FILE_BUDGET:
            text = text[:FILE_BUDGET] + "\n[... %d more characters of this file not shown]" % (len(text) - FILE_BUDGET)
        if used + len(text) > DIFF_BUDGET:
            chunks.append("[%d more files not shown]" % (len(per_file) - len(chunks)))
            break
        chunks.append("=== %s\n%s" % (path, text))
        used += len(text)
    return "\n".join(chunks)


def deep(args):
    """Write the changes that decide the quality numbers, with their diffs, for a stronger model."""
    db = open_db(args.data)
    # Without the repository every diff comes out empty, and the pass silently reads titles again.
    if run(["git", "rev-parse", "--git-dir"], cwd=args.repo if os.path.isdir(args.repo) else None)[0] != 0 \
            or not os.path.isdir(args.repo):
        print(json.dumps({"ok": False, "problem": "%s is not a git repository; pass the `path` that preflight.py printed" % args.repo}))
        return 1
    prefix = "audit" if args.audit else "repeat" if args.repeat else "deep"
    set_aside(args.out, (prefix,))
    units = {u["id"]: u for u in db.execute("SELECT * FROM units WHERE landed=1 AND added + deleted > 0")}
    known = {r["unit_id"]: r for r in db.execute("SELECT * FROM unit_class")}
    rng = random.Random(args.seed)

    def fixing(row):
        parts = json.loads(row["parts"])
        return sum(parts.get(t, 0) for t in ("fix", "revert", "corrective_rewrite"))

    lean = set(get_meta(db, "cause_decided_without_diff", []))
    if args.audit or args.repeat:
        # A second opinion always reads the diff, so it also checks the changes shown without one.
        # A repeat shows exactly what was shown the first time, and measures the model against itself.
        pool = sorted(i for i, r in known.items() if i in units and r["depth"] == "diff")
        chosen = rng.sample(pool, min(args.audit or args.repeat, len(pool)))
        reasons = {i: prefix for i in chosen}
        if args.audit:
            lean = set()
    else:
        reasons = {}
        rest = []
        for unit_id in sorted(units):
            row = known.get(unit_id)
            if row is not None and row["depth"] in ("diff", "settled") and not args.redo:
                continue
            if row is None:
                reasons[unit_id] = "never classified"
            elif fixing(row) > 0:
                reasons[unit_id] = "may be a fix"
            elif row["confidence"] < args.below:
                reasons[unit_id] = "low confidence"
            elif args.all:
                reasons[unit_id] = "all"
            else:
                rest.append(unit_id)
        # A sample of what the first pass was sure is not a fix, to measure how many fixes it missed.
        # Running again keeps the sample: what was drawn before and is still unread is written
        # again, and only what is missing from the sample is drawn.
        previous = set(get_meta(db, "missed_fix_sample", []))
        waiting = [i for i in rest if i in previous and known[i]["depth"] == "title"]
        fresh = [i for i in rest if i not in previous]
        sample = waiting + rng.sample(fresh, min(max(args.sample - len(previous), 0), len(fresh)))
        for unit_id in sample:
            reasons[unit_id] = "sample"
        set_meta(db, "missed_fix_sample", sorted(previous | set(sample)))
        db.commit()

    commits = collections.defaultdict(list)
    for commit in db.execute("SELECT unit_id, sha, subject, parents FROM commits WHERE unit_id IS NOT NULL ORDER BY date"):
        if len(commit["parents"].split()) < 2:
            commits[commit["unit_id"]].append(commit)
    edges = collections.defaultdict(lambda: collections.defaultdict(dict))
    for edge in db.execute("SELECT src, dst, path, lines FROM edges"):
        edges[edge["src"]][edge["dst"]][edge["path"]] = edge["lines"]
    every = {u["id"]: u for u in db.execute("SELECT * FROM units WHERE landed=1")}

    def sure_fix(unit_id):
        row = known.get(unit_id)
        return (row is not None and row["depth"] == "title" and not args.full
                and fixing(row) >= SURE_FIX[0] and row["confidence"] >= SURE_FIX[1])

    if args.full:
        lean = set()
    items, settled = [], 0
    for unit_id in sorted(reasons, key=lambda i: units[i]["merged_at"]):
        unit = units[unit_id]
        if prefix == "deep" and sure_fix(unit_id):
            if not any(dst in every for dst in edges[unit_id]):
                # A sure fix that replaced no earlier change's lines: there is nothing left to decide.
                db.execute("UPDATE unit_class SET depth='settled' WHERE unit_id=?", (unit_id,))
                reasons[unit_id] = "sure fix with no candidates, settled without a model"
                settled += 1
                continue
            lean.add(unit_id)
            reasons[unit_id] = "sure fix, shown without its diff"
        candidates = []
        ranked = sorted(edges[unit_id].items(), key=lambda kv: -sum(kv[1].values()))
        for dst_id, paths in ranked[:8]:
            dst = every.get(dst_id)
            if not dst:
                continue
            lines = sum(paths.values())
            size = max(dst["added"] - dst["self_replaced"], 1)
            candidates.append({
                "id": dst_id,
                "what": "%s %s" % (label(dst), (dst["title"] or "")[:100]),
                "lines_of_it_replaced_here": lines,
                "share_of_it": round(min(lines / size, 1.0), 3),
                "in_files": ["%s (%d)" % (p, n) for p, n in sorted(paths.items(), key=lambda kv: -kv[1])[:4]],
                "merged_days_before": days_between(dst["merged_at"], unit["merged_at"]),
                "same_author": dst["author"] == unit["author"],
            })
        items.append({
            "id": unit_id,
            "what": label(unit),
            "title": unit["title"],
            "description": (unit["body"] or "")[:2000],
            "commit_subjects": [c["subject"] for c in commits[unit_id]][:15],
            "lines_added": unit["added"], "lines_removed": unit["deleted"],
            "diff": NO_DIFF if unit_id in lean else diff_excerpt(args.repo, [c["sha"] for c in commits[unit_id]][:25]),
            "candidates": candidates,
        })
    if prefix == "deep":
        set_meta(db, "cause_decided_without_diff", sorted(lean))
        db.commit()
    files = write_batches(args.out, prefix, items, args.per_file)
    print(json.dumps({"ok": True, "changes": len(items), "settled_without_a_model": settled, "files": files,
                      "why": dict(collections.Counter(reasons.values())),
                      "cost": cost(files),
                      "answer_format": {"results": [{
                          "id": 1, "parts": {"fix": 1.0}, "confidence": 0.9,
                          "repairs": [{"id": 7, "confidence": 0.8}]}]}}, indent=1))
    return 0


WORK = """## How to work

You are given a list of files. Keep the number of steps small, because every step re-reads everything
you have read so far:

1. Read all your files in one step.
2. Judge every item yourself, from its content. Do not write a script that classifies by keyword.
3. Write all the answers files in one step: for each file, `<same name>.answers.json` beside it.
4. Reply with one line: the number of answers files written. No explanations, no summary of the items.
"""


def brief(args):
    """Print the instructions for one kind of file, complete, to paste into a sub-agent's prompt."""
    path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "CLASSIFY.md")
    with open(path, encoding="utf-8") as handle:
        sections = re.split(r"(?m)^(?=## )", handle.read())
    wanted = {"units": ("units-",), "comments": ("comments-",), "deep": ("units-", "deep-")}[args.kind]
    keep = [sections[0]]
    keep += [s for s in sections[1:] if s.startswith(tuple("## `" + w for w in wanted))]
    keep += [s for s in sections[1:] if s.startswith("## Before you finish")]
    print("".join(keep).rstrip() + "\n\n" + WORK)
    return 0


FILE_BYTES = 36000      # a file larger than this is cut short by some agents' read tool, and read twice
TOKENS_PER_BYTE = 0.45  # measured on these files, as an agent's read tool returns them
# Measured over two large runs: a sub-agent re-reads what it holds on every step and thinks before
# it answers, so a file costs about this many times its own tokens, counted at the input price.
OVERHEAD = 2.2


def write_batches(out, name, items, size):
    """Files of at most `size` items and about FILE_BYTES, so that each is read whole in one step."""
    groups, current, weight = [], [], 0
    for item in items:
        item_bytes = len(json.dumps(item, indent=1, ensure_ascii=False).encode("utf-8"))
        if current and (len(current) >= size or weight + item_bytes > FILE_BYTES):
            groups.append(current)
            current, weight = [], 0
        current.append(item)
        weight += item_bytes
    if current:
        groups.append(current)
    paths = []
    for index, group in enumerate(groups):
        path = os.path.join(out, "%s-%03d.json" % (name, index + 1))
        with open(path, "w", encoding="utf-8") as handle:
            json.dump({"items": group}, handle, indent=1, ensure_ascii=False)
        paths.append(path)
    return paths


def cost(paths):
    """What reading these files will cost, so that the user hears it before the model runs."""
    size = sum(os.path.getsize(p) for p in paths)
    tokens = int(size * TOKENS_PER_BYTE)
    return {"files": len(paths), "tokens_in_the_files": tokens,
            "expect_about_this_many_tokens_at_the_input_price": int(tokens * OVERHEAD),
            "why_more": "every step of a sub-agent re-reads what it already holds, and its answer costs more per token"}


def check_unit(result, valid_ids):
    if not isinstance(result, dict) or not isinstance(result.get("id"), int) or result["id"] not in valid_ids:
        return "unknown id"
    parts = result.get("parts")
    if not isinstance(parts, dict) or not parts:
        return "parts must be an object of type: share"
    for key, share in parts.items():
        if key not in UNIT_TYPES:
            return "unknown type '%s'" % key
        if not isinstance(share, (int, float)) or share < 0:
            return "share must be a non-negative number"
    total = sum(parts.values())
    if abs(total - 1.0) > 0.05:
        return "shares must sum to 1, got %.2f" % total
    confidence = result.get("confidence")
    if not isinstance(confidence, (int, float)) or not 0 <= confidence <= 1:
        return "confidence must be between 0 and 1"
    return None


def check_comment(result, valid_ids):
    if not isinstance(result, dict) or not isinstance(result.get("id"), int) or result["id"] not in valid_ids:
        return "unknown id"
    if result.get("severity") not in SEVERITIES:
        return "unknown severity '%s'" % result.get("severity")
    confidence = result.get("confidence")
    if not isinstance(confidence, (int, float)) or not 0 <= confidence <= 1:
        return "confidence must be between 0 and 1"
    return None


def check_repairs(result, candidates):
    repairs = result.get("repairs", [])
    if not isinstance(repairs, list):
        return "repairs must be a list"
    allowed = candidates.get(result["id"], set())
    for entry in repairs:
        if not isinstance(entry, dict) or entry.get("id") not in allowed:
            return "repairs names %r, which is not one of this item's candidates" % (
                entry.get("id") if isinstance(entry, dict) else entry)
        confidence = entry.get("confidence")
        if not isinstance(confidence, (int, float)) or not 0 <= confidence <= 1:
            return "each repair needs a confidence between 0 and 1"
    return None


def import_(args):
    db = open_db(args.data)
    unit_ids = {r[0] for r in db.execute("SELECT id FROM units")}
    comment_ids = {r[0] for r in db.execute("SELECT id FROM comments")}
    candidates = collections.defaultdict(set)
    for row in db.execute("SELECT DISTINCT src, dst FROM edges"):
        candidates[row[0]].add(row[1])
    stored = {"units": 0, "comments": 0, "repairs": 0}
    rejected = []
    for path in args.files:
        try:
            with open(path, encoding="utf-8") as handle:
                results = json.load(handle)["results"]
            assert isinstance(results, list)
        except (OSError, ValueError, KeyError, AssertionError, TypeError) as exc:
            rejected.append({"file": path, "why": "not readable as {\"results\": [...]}: %s" % exc})
            continue
        for result in results:
            if isinstance(result, dict) and "severity" in result:
                problem = check_comment(result, comment_ids)
                if not problem:
                    db.execute("INSERT OR REPLACE INTO comment_class(comment_id, severity, confidence, source)"
                               " VALUES (?,?,?,?)",
                               (result["id"], result["severity"], result["confidence"], args.source))
                    stored["comments"] += 1
            else:
                problem = check_unit(result, unit_ids)
                if not problem and args.depth != "title":
                    problem = check_repairs(result, candidates)
                if not problem:
                    total = sum(result["parts"].values())
                    parts = {k: round(v / total, 4) for k, v in result["parts"].items() if v > 0}
                    repairs = result.get("repairs", []) if args.depth != "title" else []
                    db.execute("INSERT INTO class_history(unit_id, parts, confidence, source, depth, repairs)"
                               " VALUES (?,?,?,?,?,?)",
                               (result["id"], json.dumps(parts), result["confidence"], args.source, args.depth,
                                json.dumps(sorted(r["id"] for r in repairs if r["confidence"] >= 0.5))))
                    if args.depth not in ("audit", "repeat"):   # these are only compared, they replace nothing
                        db.execute("INSERT OR REPLACE INTO unit_class(unit_id, parts, confidence, summary, source, depth)"
                                   " VALUES (?,?,?,?,?,?)",
                                   (result["id"], json.dumps(parts), result["confidence"],
                                    str(result.get("summary") or "")[:300], args.source, args.depth))
                        if args.depth == "diff":
                            db.execute("DELETE FROM repairs WHERE src=?", (result["id"],))
                            for entry in repairs:
                                db.execute("INSERT OR REPLACE INTO repairs(src, dst, confidence, source) VALUES (?,?,?,?)",
                                           (result["id"], entry["id"], entry["confidence"], args.source))
                                stored["repairs"] += 1
                    stored["units"] += 1
            if problem:
                rejected.append({"file": path, "id": result.get("id") if isinstance(result, dict) else None,
                                 "why": problem})
    db.commit()
    print(json.dumps({"ok": not rejected, "stored": stored, "rejected": rejected[:50],
                      "rejected_total": len(rejected)}, indent=2))
    return 0 if not rejected else 1


def status(args):
    db = open_db(args.data)
    total = db.execute("SELECT COUNT(*) FROM units WHERE landed=1").fetchone()[0]
    by_source = dict(db.execute(
        "SELECT CASE WHEN source='prior' THEN 'prior' ELSE 'model' END, COUNT(*) FROM unit_class"
        " JOIN units ON units.id=unit_id WHERE landed=1 GROUP BY 1").fetchall())
    # The ones worth a second look: unsure, and large enough or replacing enough to move the scores.
    unsure = db.execute(
        "SELECT c.unit_id AS id, u.number AS pull_request, u.title, c.parts, c.confidence, c.summary,"
        " u.added AS lines_added,"
        " (SELECT COALESCE(SUM(lines),0) FROM edges WHERE src=u.id) AS lines_it_replaced_in_other_changes,"
        " (SELECT sha FROM commits WHERE unit_id=u.id AND parents NOT LIKE '% %' ORDER BY date LIMIT 1) AS first_commit"
        " FROM unit_class c JOIN units u ON u.id=c.unit_id"
        " WHERE c.source!='prior' AND c.confidence<0.6 AND u.landed=1"
        " ORDER BY lines_it_replaced_in_other_changes DESC, u.added DESC LIMIT 30").fetchall()
    print(json.dumps({
        "units": total,
        "classified_by_model": by_source.get("model", 0),
        "settled_by_title_or_files": by_source.get("prior", 0),
        "comments_classified": db.execute("SELECT COUNT(*) FROM comment_class").fetchone()[0],
        "reviewed_with_the_diff": db.execute(
            "SELECT COUNT(*) FROM unit_class c JOIN units u ON u.id=c.unit_id WHERE u.landed=1 AND c.depth='diff'").fetchone()[0],
        "fixes_not_yet_reviewed_with_the_diff": db.execute(
            "SELECT COUNT(*) FROM unit_class c JOIN units u ON u.id=c.unit_id WHERE u.landed=1 AND c.depth!='diff'"
            " AND (c.parts LIKE '%fix%' OR c.parts LIKE '%revert%' OR c.parts LIKE '%corrective%')").fetchone()[0],
        "low_confidence_most_significant_first": [dict(r) for r in unsure],
        "low_confidence_total": db.execute(
            "SELECT COUNT(*) FROM unit_class WHERE source!='prior' AND confidence<0.6").fetchone()[0],
    }, indent=2))
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("export")
    p.add_argument("--data", required=True)
    p.add_argument("--out", required=True)
    p.add_argument("--units-per-file", type=int, default=40)
    p.add_argument("--comments-per-file", type=int, default=120)
    p = sub.add_parser("import")
    p.add_argument("--data", required=True)
    p.add_argument("--source", required=True, help="name of the model that produced the answers")
    p.add_argument("--depth", choices=("title", "diff", "audit", "repeat"), default="title",
                   help="title: first pass; diff: the pass that read the diff; audit: a second opinion, compared only; "
                        "repeat: the same model on the same input again, compared only")
    p.add_argument("files", nargs="+")
    p = sub.add_parser("status")
    p.add_argument("--data", required=True)
    p = sub.add_parser("deep")
    p.add_argument("--data", required=True)
    p.add_argument("--repo", required=True)
    p.add_argument("--out", required=True)
    p.add_argument("--per-file", type=int, default=8)
    p.add_argument("--below", type=float, default=0.75, help="also review changes classified with less confidence than this")
    p.add_argument("--sample", type=int, default=50, help="how many of the remaining changes to review as a check")
    p.add_argument("--all", action="store_true", help="review every change with its diff")
    p.add_argument("--redo", action="store_true", help="include changes already reviewed with their diff")
    p.add_argument("--audit", type=int, default=0, help="instead: write this many reviewed changes for a second opinion")
    p.add_argument("--repeat", type=int, default=0,
                   help="instead: write this many reviewed changes again, exactly as first shown, for the same model")
    p.add_argument("--full", action="store_true", help="show the diff even where the first pass is sure of a fix")
    p.add_argument("--seed", type=int, default=1)
    p = sub.add_parser("brief")
    p.add_argument("kind", choices=("units", "comments", "deep"))
    args = parser.parse_args(argv)
    return {"export": export, "import": import_, "status": status, "deep": deep, "brief": brief}[args.command](args)


if __name__ == "__main__":
    sys.exit(main())
