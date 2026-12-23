#!/usr/bin/env python3
"""Compute every score from the collected data and the weights. No model involved.

Usage: score.py --data DIR [--weights FILE]

Writes DIR/results.json. Run it again after changing the weights, after new
classifications are imported, or after events change.
"""

import argparse
import collections
import datetime
import json
import math
import os
import statistics
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from common import DEFAULT_WEIGHTS, day, get_meta, is_agent, is_service, load_weights, open_db, parse_day  # noqa: E402

FIXING = ("fix", "revert", "corrective_rewrite")
# diff: a model read the diff or, for a sure fix, the description and the candidates.
# settled: a sure fix that replaced no earlier change's lines, so there was nothing to decide.
READ = ("diff", "settled")


def days(first, second):
    return (parse_day(second) - parse_day(first)).days


def hours(first, second):
    """Hours between two timestamps as the provider gives them, or None when either is missing."""
    if not first or not second:
        return None
    stamps = [datetime.datetime.fromisoformat(t.replace("Z", "+00:00")) for t in (first, second)]
    if (stamps[0].tzinfo is None) != (stamps[1].tzinfo is None):
        stamps = [t.replace(tzinfo=None) for t in stamps]
    return max((stamps[1] - stamps[0]).total_seconds() / 3600.0, 0.0)


def add_days(date, count):
    return (parse_day(date) + datetime.timedelta(days=count)).isoformat()


def wavg(pairs):
    """Weighted average of (value, weight) pairs, or None when there is nothing to average."""
    total = sum(w for _, w in pairs)
    return sum(v * w for v, w in pairs) / total if total else None


def ratio(after, before):
    if after is None or before is None or before == 0:
        return None
    return after / before


def rnd(value, digits=3):
    return None if value is None else round(value, digits)


class Model:
    """Everything loaded from the database, with per-unit scores worked out once."""

    def __init__(self, db, weights):
        self.w = weights
        self.units = {}
        aliases = get_meta(db, "aliases", {})

        def alias(name):
            return aliases.get(name, name)

        for row in db.execute("SELECT * FROM units WHERE landed=1"):
            unit = dict(row)
            unit["author"], unit["login"] = alias(unit["author"]), alias(unit["login"])
            unit["date"] = day(unit["merged_at"])
            unit["size"] = max(unit["added"] - unit["self_replaced"], 0)
            # Lines changed as the finished unit shows them, without what it rewrote of itself on the way.
            unit["changed"] = max(unit["added"] + unit["deleted"] - 2 * unit["self_replaced"], 0)
            unit["agents"] = json.loads(unit["agents"] or "{}")
            unit["issues"] = json.loads(unit["issues"] or "[]")
            # How long a pull request was open. Units without one have no opening to count from.
            unit["hours_open"] = hours(unit["created_at"], unit["merged_at"]) if unit["kind"] == "pr" else None
            unit["hours_to_review"] = None
            # Scores are kept for every identity; only people count as people.
            unit["service"] = bool(is_service(unit["author"] or "") or is_agent(unit["author"] or "")
                                   or (unit["kind"] == "pr" and unit["author_is_bot"])
                                   or (unit["author"] or "").endswith("[bot]"))
            self.units[unit["id"]] = unit
        self.first = min(u["date"] for u in self.units.values())
        self.last = max(u["date"] for u in self.units.values())

        self.classified = {}
        for row in db.execute("SELECT * FROM unit_class"):
            self.classified[row["unit_id"]] = row
        for unit in self.units.values():
            row = self.classified.get(unit["id"])
            if row is None or row["confidence"] < weights["min_confidence"]:
                unit["parts"] = {"unclear": 1.0}
                unit["class_source"] = "none" if row is None else "low confidence"
            else:
                unit["parts"] = json.loads(row["parts"])
                unit["class_source"] = "title or files" if row["source"] == "prior" else "model"
            unit["fixing"] = sum(unit["parts"].get(t, 0) for t in FIXING)
            unit["feature"] = unit["parts"].get("feature", 0) >= 0.5
            unit["is_fix"] = unit["fixing"] >= 0.5
            unit["fix_delays"] = []   # days after the merge at which a repair of this unit arrived

        # What each fix repairs, as judged from its diff. A fix counts against a change only
        # when that change is named here; touching its lines is not enough.
        self.repairs = collections.defaultdict(set)
        for row in db.execute("SELECT src, dst, confidence FROM repairs"):
            if row["confidence"] >= weights["min_confidence"]:
                self.repairs[row["src"]].add(row["dst"])
        for unit in self.units.values():
            row = self.classified.get(unit["id"])
            unit["depth"] = row["depth"] if row is not None else None

        self.edges = collections.defaultdict(dict)      # src -> dst -> lines
        self.edge_paths = collections.defaultdict(dict)  # (src, dst) -> path -> lines
        for row in db.execute("SELECT src, dst, path, lines FROM edges"):
            if row["src"] in self.units and row["dst"] in self.units:
                self.edges[row["src"]][row["dst"]] = self.edges[row["src"]].get(row["dst"], 0) + row["lines"]
                self.edge_paths[(row["src"], row["dst"])][row["path"]] = row["lines"]

        self.comments = collections.defaultdict(list)
        severity = {r["comment_id"]: r for r in db.execute("SELECT * FROM comment_class")}
        self.comment_counts = collections.Counter()
        for row in db.execute("SELECT * FROM comments"):
            # Comments by app accounts are not scored: an AI reviewer is part of the tooling.
            if row["unit_id"] not in self.units or row["is_bot"] or is_service(row["author"] or ""):
                continue
            comment = dict(row)
            comment["author"] = alias(comment["author"])
            cls = severity.get(row["id"])
            relevant = row["followed_by_commit"] or row["kind"] == "inline"
            if relevant:
                self.comment_counts["relevant"] += 1
            if cls is not None and cls["confidence"] >= weights["min_confidence"]:
                comment["points"] = weights["comment_severity"][cls["severity"]]
                comment["severity"] = cls["severity"]
                if relevant:
                    self.comment_counts["classified"] += 1
            else:
                comment["points"] = 0.0
                comment["severity"] = None
            self.comments[row["unit_id"]].append(comment)

        self.approvers = collections.defaultdict(set)
        self.reviewers = collections.defaultdict(set)
        for row in db.execute("SELECT * FROM reviews"):
            unit = self.units.get(row["unit_id"])
            reviewer = alias(row["author"])
            if not unit or row["is_bot"] or is_service(reviewer or "") or reviewer == unit["login"]:
                continue
            self.reviewers[row["unit_id"]].add(reviewer)
            # The first word from a person other than the author, while the pull request was still open.
            wait = hours(unit["created_at"], row["submitted_at"]) if unit["kind"] == "pr" else None
            if wait is not None and unit["hours_open"] is not None and wait <= unit["hours_open"]:
                unit["hours_to_review"] = wait if unit["hours_to_review"] is None else min(unit["hours_to_review"], wait)
            if row["state"] == "APPROVED":
                self.approvers[row["unit_id"]].add(reviewer)

        self.net_lines = collections.Counter()
        for row in db.execute("SELECT unit_id, SUM(added) - SUM(deleted) FROM commits WHERE unit_id IS NOT NULL"
                              " AND parents NOT LIKE '% %' GROUP BY 1"):
            self.net_lines[row[0]] = row[1] or 0

        self._score_outcomes()
        self._score_drafts()

    # -- outcome quality -------------------------------------------------------

    def edge_weight(self, src, dst, delay):
        """What one unit replacing lines of another costs, per unit of share replaced."""
        w = self.w["change_type"]
        named = dst["id"] in self.repairs.get(src["id"], ())
        total = 0.0
        for kind, share in src["parts"].items():
            weight = w.get(kind, 0.0)
            if kind in FIXING and not named:
                weight = 0.0   # a repair of something else that passed through these lines
            if kind == "fix" and named:
                if delay <= self.w["hotfix_days"]:
                    weight = w["hotfix"]
                elif dst["fixing"] >= 0.5:
                    weight = max(weight, self.w["fix_on_fix"])
            total += share * weight
        return total

    def _score_outcomes(self):
        for unit in self.units.values():
            unit["hits"] = []        # (delay in days, penalty to the unit, penalty to the author, src id)
            unit["repair"] = 0.0     # points earned by repairing others' work
            unit["missed"] = 0.0
            unit["replaced_lines"] = 0
            unit["unclear_lines"] = 0
        direct = {}
        for src_id, targets in self.edges.items():
            src = self.units[src_id]
            for dst_id, lines in targets.items():
                dst = self.units[dst_id]
                if not dst["size"]:
                    continue
                share = min(lines / dst["size"], 1.0)
                delay = max(days(dst["date"], src["date"]), 0)
                penalty = self.edge_weight(src, dst, delay) * share
                dst["replaced_lines"] += lines
                dst["unclear_lines"] += lines * src["parts"].get("unclear", 0)
                direct[(src_id, dst_id)] = (share, penalty, delay)
                # A feature with a fix on the side repairs what it names just as a pure fix does.
                if any(src["parts"].get(t, 0) > 0 for t in FIXING) and dst_id in self.repairs.get(src_id, ()):
                    dst["fix_delays"].append(delay)
                if penalty:
                    dst["hits"].append((delay, penalty, penalty, src_id))

        # How much of each repair was itself repaired later.
        broken = collections.Counter()
        for (src_id, dst_id), (share, _, _) in direct.items():
            broken[dst_id] += share * self.units[src_id]["fixing"]

        for (src_id, dst_id), (share, penalty, delay) in direct.items():
            src, dst = self.units[src_id], self.units[dst_id]
            if penalty:
                src["repair"] += self.w["repair_share"] * penalty * (1 - min(broken[src_id], 1.0))
            # A fix of a fix also counts against what the first fix was repairing,
            # at a reduced rate, and not against that unit's author.
            if src["fixing"] and dst["fixing"] >= 0.5:
                for root_id in self.edges.get(dst_id, {}):
                    root_share, root_penalty, _ = direct.get((dst_id, root_id), (0, 0, 0))
                    if not root_penalty:
                        continue
                    root = self.units[root_id]
                    extra = self.w["chain_decay"] * share * src["fixing"] * root_penalty
                    root["hits"].append((max(days(root["date"], src["date"]), 0), extra, 0.0, src_id))

        # A reviewer warned about a file, was not followed, and a later repair touched it.
        for unit in self.units.values():
            unit["warned"] = collections.defaultdict(list)   # path -> comments not followed
            for comment in self.comments[unit["id"]]:
                if (comment["kind"] == "inline" and not comment["followed_by_commit"] and comment["points"]
                        and comment["author"] != unit["login"] and comment["path"]):
                    unit["warned"][comment["path"]].append(comment)
        self.review_points = collections.Counter()
        self.review_confirmed = collections.Counter()
        for (src_id, dst_id), (share, penalty, delay) in direct.items():
            src, dst = self.units[src_id], self.units[dst_id]
            if not penalty or not src["fixing"] or not dst["warned"]:
                continue
            paths = self.edge_paths[(src_id, dst_id)]
            lines = sum(paths.values()) or 1
            warned_lines = 0
            for path, count in paths.items():
                for comment in dst["warned"].get(path, []):
                    if not comment.get("confirmed"):
                        comment["confirmed"] = True
                        points = comment["points"] * self.w["confirmed_later_factor"]
                        self.review_points[comment["author"]] += points
                        self.review_confirmed[comment["author"]] += 1
                if path in dst["warned"]:
                    warned_lines += count
            if warned_lines:
                extra = self.w["author_extra_when_warned"] * penalty * warned_lines / lines
                dst["hits"].append((delay, 0.0, extra, src_id))

        # Whoever approved a unit that later needed repair loses a little.
        self.review_missed = collections.Counter()
        for unit in self.units.values():
            approvers = self.approvers.get(unit["id"])
            if approvers:
                cost = self.w["approver_share_of_penalty"] * sum(h[2] for h in unit["hits"]) / len(approvers)
                for approver in approvers:
                    self.review_missed[approver] += cost

    def outcome(self, unit, window=None, author=False):
        """1 minus the penalties that arrived within `window` days of the merge."""
        if not unit["size"]:
            return None
        index = 2 if author else 1
        return max(0.0, 1.0 - sum(h[index] for h in unit["hits"] if window is None or h[0] <= window))

    # -- first-draft quality ---------------------------------------------------

    def _score_drafts(self):
        cap = self.w["reviewer_cap_per_unit"]
        # With no comment classified there is nothing to score: say so instead of showing a perfect 1.0.
        scored = self.comment_counts["classified"] > 0
        for unit in self.units.values():
            unit["draft"] = unit["draft_author"] = None
            if unit["kind"] != "pr" or not scored:
                continue
            everyone = others = 0.0
            per_reviewer = collections.Counter()
            for comment in self.comments[unit["id"]]:
                if not comment["followed_by_commit"] or not comment["points"]:
                    continue
                everyone += comment["points"]
                if comment["author"] != unit["login"]:
                    others += comment["points"]
                    per_reviewer[comment["author"]] += comment["points"]
            for reviewer, points in per_reviewer.items():
                self.review_points[reviewer] += min(points, cap)
            unit["draft"] = max(0.0, 1.0 - everyone)
            if unit["agents"]:
                unit["draft_author"] = max(0.0, 1.0 - self.w["author_factor_when_others_comment"] * others)
            else:
                unit["draft_author"] = unit["draft"]

    # -- aggregation -----------------------------------------------------------

    @staticmethod
    def weight(unit):
        return math.log2(unit["size"] + 1)

    def quality(self, units, window=None, author=False):
        return wavg([(self.outcome(u, window, author), self.weight(u)) for u in units if u["size"]])

    def draft(self, units, key="draft"):
        return wavg([(u[key], math.log2(u["changed"] + 2)) for u in units if u[key] is not None])

    def waiting(self, units, key="hours_open"):
        """Median days from the opening of a pull request to its merge (or to its first review)."""
        known = [u[key] for u in units if u.get(key) is not None]
        if len(known) < self.w["min_features_for_rate"]:
            return None
        return statistics.median(known) / 24.0

    def features(self, units):
        """Feature units, with those linked to the same issue counted once."""
        groups = set()
        for unit in units:
            if unit["feature"]:
                groups.add(("issue", unit["issues"][0]) if unit["issues"] else ("unit", unit["id"]))
        return len(groups)

    def fix_rate(self, units, window):
        """Share of features that needed a fix within `window` days of their merge.

        Only features old enough to have been watched for the whole window count:
        a feature merged last week is not known to be clean, it is not known yet.
        Returns (rate or None, number of features it rests on).
        """
        watched = [u for u in units if u["feature"] and days(u["date"], self.last) >= window]
        if len(watched) < self.w["min_features_for_rate"]:
            return None, len(watched)
        fixed = sum(1 for u in watched if any(d <= window for d in u["fix_delays"]))
        return fixed / len(watched), len(watched)

    def density(self, units, window):
        """Fixes per 1000 lines of feature per 30 days, over each feature's first `window` days.

        Counting against lines and time makes a large feature comparable with a small one and a
        new one with an old one: each is charged only for the days it has actually been watched.
        Returns (density or None, number of features it rests on).
        """
        features = [u for u in units if u["feature"] and u["size"]]
        if len(features) < self.w["min_features_for_rate"]:
            return None, len(features)
        fixes = exposure = 0.0
        for unit in features:
            watched = min(window, max(days(unit["date"], self.last), 0))
            exposure += unit["size"] / 1000.0 * watched / 30.0
            fixes += sum(1 for d in unit["fix_delays"] if d <= window)
        return (fixes / exposure if exposure > 0 else None), len(features)

    def densities(self, units):
        out = {}
        for window in self.w["fix_windows_days"]:
            value, count = self.density(units, window)
            out[str(window)] = {"value": rnd(value, 2), "features": count}
        return out

    def delay_curve(self):
        """Of the fixes that arrive, how many arrive by when. Rests on features old enough to have
        been watched for the longest window, so that late fixes are not missing from the count."""
        horizon = max(self.w["delay_curve_days"])
        for horizon in sorted(self.w["delay_curve_days"], reverse=True):
            delays = [d for u in self.units.values() if u["feature"] and days(u["date"], self.last) >= horizon
                      for d in u["fix_delays"] if d <= horizon]
            if len(delays) >= 20:
                break
        else:
            return None
        delays.sort()
        return {
            "horizon_days": horizon, "fixes": len(delays),
            "median_days": delays[len(delays) // 2],
            "by_day": [{"days": d, "share": rnd(sum(1 for x in delays if x <= d) / len(delays))}
                       for d in self.w["delay_curve_days"] if d <= horizon],
        }

    def fix_rates(self, units):
        out = {}
        for window in self.w["fix_windows_days"]:
            rate, count = self.fix_rate(units, window)
            out[str(window)] = {"rate": rnd(rate), "features": count}
        return out

    def people(self, units):
        return {u["author"] for u in units if u["author"] and not u["service"]}

    def between(self, start, end, exclude=None, only=None):
        return [u for u in self.units.values()
                if start <= u["date"] < end and u["author"] != exclude and (only is None or u["author"] == only)]

    def size_class(self, unit):
        classes = self.w["size_classes"]
        for name in ("S", "M", "L"):
            if unit["changed"] <= classes[name]:
                return name
        return "XL"


def summarize(model, units, window, span_days):
    """The numbers shown for one group of units over one span of time."""
    people = model.people(units)
    features = model.features(units)
    months = span_days / 30.0 if span_days else None
    fixes = sum(1 for u in units if u["is_fix"])
    return {
        "units": len(units),
        "features": features,
        "fixes": fixes,
        "net": features - fixes,
        "net_per_month": rnd((features - fixes) / months) if months else None,
        "fixes_per_feature": rnd(fixes / features, 2) if features else None,
        "fix_rate": model.fix_rates(units),
        "density": model.densities(units),
        "people": len(people),
        "features_per_person_month": rnd(features / len(people) / months) if people and months else None,
        "features_per_month": rnd(features / months) if months else None,
        "units_per_month": rnd(len(units) / months) if months else None,
        "net_lines_per_month": rnd(sum(model.net_lines[u["id"]] for u in units) / months, 0) if months else None,
        "outcome": rnd(model.quality(units, window)),
        "rework": rnd(1 - model.quality(units, window), 4) if model.quality(units, window) is not None else None,
        "outcome_all_time": rnd(model.quality(units)),
        "draft": rnd(model.draft(units)),
        "median_size": statistics.median([u["changed"] for u in units]) if units else None,
        "days_open": rnd(model.waiting(units), 2),
        "days_to_review": rnd(model.waiting(units, "hours_to_review"), 2),
        "reviewed_share": rnd(sum(1 for u in units if u.get("hours_to_review") is not None)
                              / sum(1 for u in units if u.get("hours_open") is not None), 3)
        if any(u.get("hours_open") is not None for u in units) else None,
        "agent_share": rnd(sum(1 for u in units if u["agents"]) / len(units)) if units else None,
    }


def headline(model, weights):
    """Three numbers for the top of the report: the end of the analyzed period against its start.

    Throughput compares the last stretch of the period with the first one, for the team and per
    person, and names the best stretch in between when it ran clearly above both. Quality compares the first features with the latest ones that have been watched for a
    whole fix window, so that new features are not taken for clean ones.
    """
    span = days(model.first, model.last) + 1
    stretch = min(weights.get("headline_days", 90), span // 3)
    least = weights["min_features_for_rate"]
    out = {"stretch_days": stretch, "throughput": None, "per_person": None, "quality": None}
    if stretch < 30:
        out["reason"] = "the analyzed period is shorter than 90 days, too short to compare its end with its start"
        return out
    end_exclusive = add_days(model.last, 1)
    spans = {"start": (model.first, add_days(model.first, stretch)),
             "end": (add_days(end_exclusive, -stretch), end_exclusive)}

    def side(start, end):
        units = model.between(start, end)
        features, people = model.features(units), len(model.people(units))
        return {"from": start, "to": add_days(end, -1), "features": features, "people": people,
                "features_per_month": rnd(features / (stretch / 30.0), 2),
                "features_per_person_month": rnd(features / people / (stretch / 30.0), 2) if people else None}

    sides = {name: side(start, end) for name, (start, end) in spans.items()}

    # Two end points hide what happened between them. The same stretch is moved through the period
    # in 30-day steps; where the best of them ran clearly above the end, the box says so.
    between, cursor = [], add_days(model.first, 30)
    while add_days(cursor, stretch) < end_exclusive:
        between.append(side(cursor, add_days(cursor, stretch)))
        cursor = add_days(cursor, 30)

    def peak(key):
        known = [s for s in between if s[key] is not None]
        if not known or not sides["start"][key]:
            return None
        best = max(known, key=lambda s: s[key])
        margin = 1 + weights.get("visible_change", {}).get("throughput", 0.25)
        if best[key] < margin * max(sides["end"][key] or 0, sides["start"][key]):
            return None
        return dict(best, x=rnd(ratio(best[key], sides["start"][key]), 2))

    if sides["start"]["features"] >= least:
        out["throughput"] = {
            "x": rnd(ratio(sides["end"]["features_per_month"], sides["start"]["features_per_month"]), 2),
            "start": sides["start"], "end": sides["end"], "peak": peak("features_per_month")}
        out["per_person"] = {
            "x": rnd(ratio(sides["end"]["features_per_person_month"], sides["start"]["features_per_person_month"]), 2),
            "start": sides["start"], "end": sides["end"], "peak": peak("features_per_person_month")}
    else:
        out["reason"] = "only %d features in the first %d days, too few to compare with" % (sides["start"]["features"], stretch)

    # The latest features that have been watched for the whole window end `window` days before the end.
    for window in sorted(weights["fix_windows_days"], reverse=True):
        if window > 90 or span < window + 2 * stretch:
            continue
        late_end = add_days(end_exclusive, -window)
        cohorts = {"start": spans["start"], "end": (add_days(late_end, -stretch), late_end)}
        quality = {"window_days": window}
        for name, (start, end) in cohorts.items():
            features = [u for u in model.between(start, end) if u["feature"]]
            fixed = sum(1 for u in features if any(d <= window for d in u["fix_delays"]))
            quality[name] = {"from": start, "to": add_days(end, -1), "features": len(features),
                             "needed_a_fix": fixed,
                             "no_fix_share": rnd(1 - fixed / len(features)) if len(features) >= least else None}
        if quality["start"]["no_fix_share"] is not None and quality["end"]["no_fix_share"] is not None:
            out["quality"] = quality
            break
    return out


def monthly(model, window):
    rows = []
    cursor = parse_day(model.first).replace(day=1)
    end = parse_day(model.last)
    size = 0
    while cursor <= end:
        nxt = (cursor.replace(day=28) + datetime.timedelta(days=4)).replace(day=1)
        units = model.between(cursor.isoformat(), nxt.isoformat())
        size += sum(model.net_lines[u["id"]] for u in units)
        span = (min(nxt, end + datetime.timedelta(days=1)) - max(cursor, parse_day(model.first))).days
        row = summarize(model, units, window, max(span, 1))
        row.update({
            "month": cursor.strftime("%Y-%m"),
            "partial": span < (nxt - cursor).days,
            "project_lines": size,
            "net_lines": sum(model.net_lines[u["id"]] for u in units),
            "provisional": days(nxt.isoformat(), add_days(model.last, 1)) < window,
            "scored_units": sum(1 for u in units if u["size"]),
        })
        rows.append(row)
        cursor = nxt
    return rows


def weekly(model, weights):
    """Per week: what was merged. Rates use the four weeks ending with that week, to have enough to count."""
    rows = []
    start = parse_day(model.first)
    start -= datetime.timedelta(days=start.weekday())
    end = parse_day(model.last)
    size = 0
    cursor = start
    while cursor <= end:
        nxt = cursor + datetime.timedelta(days=7)
        units = model.between(cursor.isoformat(), nxt.isoformat())
        rolling = model.between((cursor - datetime.timedelta(days=21)).isoformat(), nxt.isoformat())
        size += sum(model.net_lines[u["id"]] for u in units)
        features = model.features(units)
        fixes = sum(1 for u in units if u["is_fix"])
        rows.append({
            "week": cursor.isoformat(),
            "partial": cursor < parse_day(model.first) or nxt > end + datetime.timedelta(days=1),
            "units": len(units), "features": features, "fixes": fixes, "net": features - fixes,
            "project_lines": size,
            # A week's rate is shown only once that week has been watched for the whole window.
            "fix_rate": {k: (v["rate"] if days(nxt.isoformat(), add_days(model.last, 1)) >= int(k) else None)
                         for k, v in model.fix_rates(rolling).items()},
            "density": {k: (v["value"] if days(nxt.isoformat(), add_days(model.last, 1)) >= int(k) else None)
                        for k, v in model.densities(rolling).items()},
            "draft": rnd(model.draft(rolling)) if len(rolling) >= weights["min_features_for_rate"] else None,
            "median_size": statistics.median([u["changed"] for u in rolling]) if len(rolling) >= weights["min_features_for_rate"] else None,
            "days_open": rnd(model.waiting(rolling), 2),
            "days_to_review": rnd(model.waiting(rolling, "hours_to_review"), 2),
            "agent_share": rnd(sum(1 for u in rolling if u["agents"]) / len(rolling)) if rolling else None,
        })
        cursor = nxt
    return rows


def fix_rate_steps(model, event_date, window, exclude=None):
    """Share of features needing a fix within `window` days, for each 30 days after an event."""
    points = []
    for step in range(12):
        start, end = add_days(event_date, 30 * step), add_days(event_date, 30 * (step + 1))
        if end > add_days(model.last, 1):
            break
        points.append(rnd(model.fix_rate(model.between(start, end, exclude=exclude), window)[0]))
    return points


def recovery(model, event_date, before_value, metric, window, exclude=None):
    """Follow a metric in 30-day steps after an event, relative to its level before."""
    if not before_value:
        return None
    points = []
    for step in range(12):
        start, end = add_days(event_date, 30 * step), add_days(event_date, 30 * (step + 1))
        if end > add_days(model.last, 1):
            break
        units = model.between(start, end, exclude=exclude)
        if metric == "throughput":
            people = model.people(units)
            value = model.features(units) / len(people) if people else None
        else:
            value = model.quality(units, window)
        points.append(rnd(value / before_value) if value is not None else None)
    known = [p for p in points if p is not None]
    if len(known) < 3:
        return {"points": points, "status": "too early to say", "lowest": rnd(min(known)) if known else None}
    lowest = min(known)
    tail = statistics.mean(known[-2:])
    dipped = lowest < 0.95
    if not dipped:
        status = "no dip, higher" if tail > 1.05 else "no dip, unchanged"
    elif tail > 1.05:
        status = "dipped, then recovered above the earlier level"
    elif tail >= 0.95:
        status = "dipped, then recovered to the earlier level"
    else:
        status = "has not recovered"
    back = next((i + 1 for i, p in enumerate(points)
                 if p is not None and p >= 1.0 and any(q is not None and q < 0.95 for q in points[:i])), None)
    return {"points": points, "status": status, "lowest": rnd(lowest), "months_to_recover": back}


def compare(model, event, window, weights, exclude=None, only=None, minimum=None):
    date = event["date"]
    minimum = minimum if minimum is not None else weights["min_units_team"]
    before_start, after_end = add_days(date, -window), add_days(date, window)
    history_end = add_days(model.last, 1)
    before_units = model.between(max(before_start, model.first), date, exclude, only)
    after_units = model.between(date, min(after_end, history_end), exclude, only)
    before_span = days(max(before_start, model.first), date)
    after_span = days(date, min(after_end, history_end))
    before = summarize(model, before_units, window, before_span)
    after = summarize(model, after_units, window, after_span)
    result = {"before": before, "after": after, "before_days": before_span, "after_days": after_span,
              "notes": [], "throughput_x": None, "quality_x": None, "draft_x": None, "lines_x": None,
              "rework_x": rnd(ratio(after["rework"], before["rework"]), 2),
              "units_x": None, "features_x": None, "net_x": None, "fix_window": None, "visible": False,
              "sentence": None}
    if len(before_units) < minimum or len(after_units) < minimum:
        result["reason"] = "not enough changes to compare (%d before, %d after; at least %d needed on each side)" % (
            len(before_units), len(after_units), minimum)
        return result
    if only is None:
        result["throughput_x"] = rnd(ratio(after["features_per_person_month"], before["features_per_person_month"]), 2)
    else:
        result["throughput_x"] = rnd(ratio(after["features"] / (after_span / 30.0) if after_span else None,
                                           before["features"] / (before_span / 30.0) if before_span else None), 2)
    result["units_x"] = rnd(ratio(after["units_per_month"], before["units_per_month"]), 2)
    result["features_x"] = rnd(ratio(after["features_per_month"], before["features_per_month"]), 2)
    result["lines_x"] = rnd(ratio(after["net_lines_per_month"], before["net_lines_per_month"]), 2)
    result["quality_x"] = rnd(ratio(after["outcome"], before["outcome"]), 2)
    result["draft_x"] = rnd(ratio(after["draft"], before["draft"]), 2)
    if before["net_per_month"] and before["net_per_month"] > 0:
        result["net_x"] = rnd(after["net_per_month"] / before["net_per_month"], 2)
    # The headline fix rate is the longest window that is known on both sides.
    for fix_window in sorted(weights["fix_windows_days"], reverse=True):
        key = str(fix_window)
        if before["fix_rate"][key]["rate"] is not None and after["fix_rate"][key]["rate"] is not None:
            result["fix_window"] = fix_window
            break
    limits = weights["visible_change"]
    moved = []
    if result["throughput_x"] is not None and abs(result["throughput_x"] - 1) >= limits["throughput"]:
        moved.append("throughput")
    if result["net_x"] is not None and abs(result["net_x"] - 1) >= limits["throughput"]:
        moved.append("net throughput")
    if result["fix_window"]:
        key = str(result["fix_window"])
        change = after["fix_rate"][key]["rate"] - before["fix_rate"][key]["rate"]
        result["fix_rate_change"] = rnd(change)
        if abs(change) >= limits["fix_rate_points"]:
            moved.append("fix rate")
    result["visible"] = bool(moved)
    result["moved"] = moved
    parts = []
    if result["throughput_x"] is not None:
        per = "features per person per month" if only is None else "features per month"
        parts.append("%s went from %.1f to %.1f (×%s)" % (
            per, before["features_per_person_month"] if only is None else before["features"] / (before_span / 30.0),
            after["features_per_person_month"] if only is None else after["features"] / (after_span / 30.0),
            result["throughput_x"]))
    if result["fix_window"]:
        key = str(result["fix_window"])
        parts.append("the share of features that needed a fix within %d days went from %d%% to %d%%" % (
            result["fix_window"], round(before["fix_rate"][key]["rate"] * 100), round(after["fix_rate"][key]["rate"] * 100)))
    else:
        parts.append("the share of features needing a fix cannot be compared yet: too few features have been "
                     "watched long enough on one side")
    result["sentence"] = ("After this, " + "; ".join(parts) + ".") if parts else None
    if before_span < window:
        result["notes"].append("only %d days of history before the event" % before_span)
    if after_span < window:
        result["notes"].append("only %d days of history after the event" % after_span)
    longest = max(weights["fix_windows_days"])
    if result["fix_window"] and result["fix_window"] < longest:
        result["notes"].append(
            "the features merged after this have not been watched for %d days yet, so the comparison uses %d days; "
            "the share that needs a fix will be higher over the longer window" % (longest, result["fix_window"]))
    if result["throughput_x"] is None:
        result["notes"].append("no features before the event, so there is no throughput ratio")
    return result


def event_results(model, events, window, weights):
    out = []
    majors = [e for e in events if e["importance"] == "major" and e["certainty"] == "sure"]
    # Events that fall close together cannot be told apart, so they are compared once, as a group,
    # from the date of the first.
    groups = []
    for event in majors:
        if groups and days(groups[-1][-1]["date"], event["date"]) <= weights["group_events_within_days"]:
            groups[-1].append(event)
        else:
            groups.append([event])
    group_of = {e["id"]: (number, members) for number, members in enumerate(groups, 1) for e in members}
    leads = [members[0] for members in groups]
    for event in events:
        entry = dict(event)
        if event["id"] in group_of:
            number, members = group_of[event["id"]]
            entry["group"] = number
            if members[0]["id"] != event["id"]:
                entry["comparison"] = None
                entry["reason"] = "compared together with the events around it, from %s" % members[0]["date"]
                out.append(entry)
                continue
            entry["members"] = [{"date": m["date"], "title": m["title"], "type": m["type"],
                                 "evidence": m["evidence"]} for m in members]
        if event["certainty"] != "sure":
            entry["comparison"] = None
            entry["reason"] = "uncertain event: shown on the timeline, counted as neutral, not compared"
            out.append(entry)
            continue
        if event["importance"] != "major":
            entry["comparison"] = None
            entry["reason"] = "minor event: shown on the timeline only"
            out.append(entry)
            continue
        comparison = compare(model, event, window, weights)
        entry["comparison"] = comparison
        entry["overlaps"] = [o["title"] for o in leads
                             if o["id"] != event["id"] and abs(days(o["date"], event["date"])) <= window // 2]
        if comparison.get("reason") is None:
            entry["fix_rate_steps"] = {"window": weights["fix_windows_days"][0],
                                       "points": fix_rate_steps(model, event["date"], weights["fix_windows_days"][0])}
            entry["recovery"] = {
                "throughput": recovery(model, event["date"],
                                       comparison["before"]["features"] / comparison["before"]["people"]
                                       / (comparison["before_days"] / 30.0)
                                       if comparison["before"]["people"] and comparison["before_days"] else None,
                                       "throughput", window),
                "quality": recovery(model, event["date"], comparison["before"]["outcome"], "quality", window),
            }
            people = []
            for person in sorted(model.people(model.units.values())):
                mine = compare(model, event, window, weights, only=person, minimum=weights["min_units_person"])
                if mine.get("reason") is None:
                    people.append({"person": person, "throughput_x": mine["throughput_x"],
                                   "quality_x": mine["quality_x"], "draft_x": mine["draft_x"],
                                   "units_before": mine["before"]["units"], "units_after": mine["after"]["units"]})
            entry["people"] = people
        if event["type"] in ("person_joined", "person_left") and event.get("subject"):
            others = compare(model, event, window, weights, exclude=event["subject"])
            entry["others"] = others
            if event["type"] == "person_joined":
                first_month = model.between(event["date"], add_days(event["date"], 30), only=event["subject"])
                helpers = collections.Counter()
                for unit in first_month:
                    for reviewer in model.reviewers.get(unit["id"], ()):
                        helpers[reviewer] += 1
                    for comment in model.comments[unit["id"]]:
                        if comment["author"] != unit["login"]:
                            helpers[comment["author"]] += 1
                if helpers:
                    helper, count = helpers.most_common(1)[0]
                    entry["onboarded_by"] = {"person": helper, "reviews_and_comments": count,
                                             "on_changes": len(first_month)}
                    theirs = compare(model, event, 30, weights, only=helper, minimum=3)
                    entry["onboarded_by"]["units_x_first_30_days"] = theirs["units_x"]
        out.append(entry)
    return out


def people_table(model, window, weights):
    rows = []
    by_person = collections.defaultdict(list)
    not_a_person = set()
    for unit in model.units.values():
        if unit["author"] and not is_service(unit["author"]):
            by_person[unit["author"]].append(unit)
            if unit["service"]:
                not_a_person.add(unit["author"])
    names = set(by_person) | set(model.review_points) | set(model.review_missed)
    for person in names:
        units = by_person.get(person, [])
        review = model.review_points.get(person, 0.0)
        if len(units) < weights["min_units_person"] and review < 1.0:
            continue
        rows.append({
            "person": person,
            "is_person": person not in not_a_person,
            "units": len(units),
            "features": model.features(units),
            "lines_added": sum(u["added"] for u in units),
            "first": min((u["date"] for u in units), default=None),
            "last": max((u["date"] for u in units), default=None),
            "outcome": rnd(model.quality(units, window, author=True)),
            "outcome_all_time": rnd(model.quality(units, author=True)),
            "draft": rnd(model.draft(units, "draft_author")),
            "repair_points": rnd(sum(u["repair"] for u in units), 2),
            "review_points": rnd(review, 2),
            "fix_rate": model.fix_rates(units), "density": model.densities(units),
            "fixes": sum(1 for u in units if u["is_fix"]),
            "review_confirmed_later": model.review_confirmed.get(person, 0),
            "review_missed": rnd(model.review_missed.get(person, 0.0), 2),
            "agent_share": rnd(sum(1 for u in units if u["agents"]) / len(units)) if units else None,
            "enough": len(units) >= weights["min_units_person"],
        })
    rows.sort(key=lambda r: -r["units"])
    return rows


def group_table(model, window, key, minimum):
    groups = collections.defaultdict(list)
    for unit in model.units.values():
        label = key(unit)
        if label is not None:
            groups[label].append(unit)
    rows = []
    for label, units in groups.items():
        scored = [u for u in units if u["size"]]
        rows.append({
            "group": label, "units": len(units), "features": model.features(units),
            "fix_rate": model.fix_rates(units), "density": model.densities(units),
            "outcome": rnd(model.quality(units, window)) if len(scored) >= minimum else None,
            "outcome_all_time": rnd(model.quality(units)) if len(scored) >= minimum else None,
            "draft": rnd(model.draft(units)) if len(units) >= minimum else None,
            "median_size": statistics.median([u["changed"] for u in units]),
            "enough": len(scored) >= minimum,
        })
    return rows


def quarter(date):
    return "%s Q%d" % (date[:4], (int(date[5:7]) - 1) // 3 + 1)


def cohorts(model):
    """Features by the quarter they were merged in: how many needed a fix, and how late.

    A window says nothing about what arrives after it. Following each generation to today
    shows the late fixes too.
    """
    groups = collections.defaultdict(list)
    for unit in model.units.values():
        if unit["feature"]:
            groups[quarter(unit["date"])].append(unit)
    rows = []
    for key in sorted(groups):
        units = groups[key]
        row = {
            "quarter": key, "features": len(units),
            "agent_share": rnd(sum(1 for u in units if u["agents"]) / len(units)),
            "fix_rate": model.fix_rates(units),
            "to_date": rnd(sum(1 for u in units if u["fix_delays"]) / len(units)),
            "age_days": days(max(u["date"] for u in units), model.last),
        }
        windows = sorted(model.w["fix_windows_days"])
        # Of this generation's features, how many got their first fix in each stretch of their life.
        first = [min(u["fix_delays"]) for u in units if u["fix_delays"]]
        row["first_fix"] = []
        low = -1
        for window in windows:
            row["first_fix"].append({"until_day": window, "share": rnd(sum(1 for d in first if low < d <= window) / len(units))})
            low = window
        row["first_fix"].append({"until_day": None, "share": rnd(sum(1 for d in first if d > low) / len(units))})
        rows.append(row)
    return rows


def fix_targets(model):
    """For the fixes merged in each quarter: who wrote them, and whose code they repair."""
    groups = collections.defaultdict(list)
    for unit in model.units.values():
        if unit["is_fix"]:
            groups[quarter(unit["date"])].append(unit)
    rows = []
    for key in sorted(groups):
        fixes = groups[key]
        ages, by_agent, same = [], 0, 0
        for fix in fixes:
            for target_id in model.repairs.get(fix["id"], ()):
                target = model.units.get(target_id)
                if not target:
                    continue
                ages.append(max(days(target["date"], fix["date"]), 0))
                by_agent += 1 if target["agents"] else 0
                same += 1 if quarter(target["date"]) == key else 0
        rows.append({
            "quarter": key, "fixes": len(fixes),
            "written_with_agent": sum(1 for u in fixes if u["agents"]),
            "close_a_reported_issue": sum(1 for u in fixes if u["issues"]),
            "with_a_named_target": sum(1 for u in fixes if model.repairs.get(u["id"])),
            "targets": len(ages),
            "target_median_age_days": statistics.median(ages) if ages else None,
            "targets_from_the_same_quarter": same,
            "targets_older_than_180_days": sum(1 for a in ages if a > 180),
            "targets_written_with_agent": by_agent,
        })
    return rows


def reliability(model, db):
    """How far the passes agree with each other. Nobody here is the truth; disagreement is the measure."""
    def is_fix(parts):
        return sum(parts.get(t, 0) for t in FIXING) >= 0.5

    def main_type(parts):
        return max(parts.items(), key=lambda kv: kv[1])[0]

    passes = collections.defaultdict(dict)
    sources = collections.defaultdict(collections.Counter)
    for row in db.execute("SELECT rowid, * FROM class_history ORDER BY rowid"):
        if row["unit_id"] in model.units:
            passes[row["depth"]][row["unit_id"]] = (json.loads(row["parts"]), set(json.loads(row["repairs"] or "[]")))
            sources[row["depth"]][row["source"]] += 1
    title, diff, audit, repeat = passes["title"], passes["diff"], passes["audit"], passes["repeat"]
    out = {"sources": {depth: counts.most_common(1)[0][0] for depth, counts in sources.items() if counts}}

    fixes = [u for u in model.units.values() if u["is_fix"]]
    out["fixes"] = len(fixes)
    lean = set(get_meta(db, "cause_decided_without_diff", []))
    out["fixes_read_with_diff"] = sum(1 for u in fixes if u["depth"] == "diff" and u["id"] not in lean)
    out["fixes_shown_without_diff"] = sum(1 for u in fixes if u["id"] in lean)
    out["fixes_settled_without_a_model"] = sum(1 for u in fixes if u["depth"] == "settled")
    out["fixes_with_a_named_target"] = sum(1 for u in fixes if model.repairs.get(u["id"]))
    out["fixes_of_older_or_unknown_code"] = sum(1 for u in fixes if u["depth"] in READ and not model.repairs.get(u["id"]))

    both = [u for u in diff if u in title]
    if both:
        said_fix = [u for u in both if is_fix(title[u][0])]
        sample = set(get_meta(db, "missed_fix_sample", [])) & set(both)
        out["first_pass_against_diff"] = {
            "changes": len(both),
            "same_type": rnd(sum(main_type(title[u][0]) == main_type(diff[u][0]) for u in both) / len(both)),
            "called_fix": len(said_fix),
            "still_fix_after_diff": sum(is_fix(diff[u][0]) for u in said_fix),
            "sample_of_sure_non_fixes": len(sample),
            "of_those_were_fixes": sum(is_fix(diff[u][0]) for u in sample),
        }
    for name, other in (("second_opinion", audit), ("same_model_again", repeat)):
        again = [u for u in other if u in diff]
        if not again:
            continue
        audit = other
        fix_either = [u for u in again if is_fix(diff[u][0]) or is_fix(audit[u][0])]
        fix_both = [u for u in again if is_fix(diff[u][0]) and is_fix(audit[u][0])]
        out[name] = {
            "changes": len(again),
            "same_type": rnd(sum(main_type(audit[u][0]) == main_type(diff[u][0]) for u in again) / len(again)),
            "same_fix_or_not": rnd(sum(is_fix(audit[u][0]) == is_fix(diff[u][0]) for u in again) / len(again)),
            "fixes_both_agree_on": len(fix_both),
            "of_those_same_target": sum(audit[u][1] == diff[u][1] for u in fix_both),
            "fix_for_one_only": len(fix_either) - len(fix_both),
        }
    return out


def main_model(unit):
    names = {k: v for k, v in unit["agents"].items() if not k.startswith("account: ")}
    if names:
        return max(names.items(), key=lambda kv: kv[1])[0]
    return "agent account, model not named" if unit["agents"] else None


def findings(model, db, results, weights):
    """What was recognized and what could not be, in plain sentences."""
    git = get_meta(db, "git", {})
    provider = get_meta(db, "provider")
    units = list(model.units.values())
    found, missing = [], []
    kinds = collections.Counter(u["kind"] for u in units)
    if git.get("since"):
        found.append("%d commits on %s in its whole history; the changes analyzed were merged from %s to %s."
                     % (git.get("commits", 0), git.get("branch", "?"), model.first, model.last))
    else:
        found.append("%d commits on %s, from %s to %s." % (git.get("commits", 0), git.get("branch", "?"), model.first, model.last))
    if provider:
        found.append("%d merged pull requests from %s; %d of them are in the analyzed history with their own commits."
                     % (provider["pull_requests"], provider["provider"], kinds["pr"]))
    if kinds["merge"] or kinds["direct"]:
        found.append("%d changes that did not come through a pull request (%d merges, %d groups of direct commits)."
                     % (kinds["merge"] + kinds["direct"], kinds["merge"], kinds["direct"]))
    with_agent = sum(1 for u in units if u["agents"])
    if with_agent:
        found.append("Explicit agent traces on %d of %d changes (%d%%)." % (with_agent, len(units), round(100 * with_agent / len(units))))
    events = results["events"]
    found.append("%d events: %d major, %d minor, %d uncertain." % (
        len(events), sum(1 for e in events if e["importance"] == "major" and e["certainty"] == "sure"),
        sum(1 for e in events if e["importance"] != "major" and e["certainty"] == "sure"),
        sum(1 for e in events if e["certainty"] != "sure")))
    found.append("%d people with at least one change." % len(model.people(units)))
    accounts = sorted({u["author"] for u in units
                       if u["service"] and u["agents"] and u["author"] and not is_service(u["author"])})
    if accounts:
        found.append("%d app or agent accounts that open pull requests (%s). They are not counted as people."
                     % (len(accounts), ", ".join(accounts[:5])))

    if git.get("since"):
        found.append("The analysis is limited to work merged from %s on. Older history is read only to know whose "
                     "lines later changes replaced." % git["since"])
        missing.append("Fixes of code written before %s count as fixes merged, but what they repair lies outside the "
                       "analyzed period." % git["since"])
    if not provider:
        missing.append("No pull request data. The analysis is less reliable: first-draft quality and reviewer "
                       "scores are not computed, and a unit of work is a merge or a group of direct commits.")
    if not with_agent:
        missing.append("No explicit traces of AI agents. The repository is treated as having no agents; work "
                       "done by an agent that leaves no trace is attributed to the person.")
    elif with_agent < len(units):
        missing.append("%d changes carry no agent trace. They are treated as written without an agent, which "
                       "cannot be verified." % (len(units) - with_agent))
    unclear = [u for u in units if "unclear" in u["parts"] and u["parts"]["unclear"] >= 0.5]
    if unclear:
        none = sum(1 for u in unclear if u["class_source"] == "none")
        low = sum(1 for u in unclear if u["class_source"] == "low confidence")
        missing.append("%d of %d changes (%d%%) count as neutral because their type is unclear: %d were never "
                       "classified, %d were classified with too little confidence, %d were judged unclear. Quality is "
                       "optimistic by as much as those changes were in fact repairs."
                       % (len(unclear), len(units), round(100 * len(unclear) / len(units)), none, low,
                          len(unclear) - none - low))
    fixes = [u for u in units if u["is_fix"]]
    unread = sum(1 for u in fixes if u["depth"] not in READ)
    if unread:
        missing.append("%d of %d fixes were classified without reading their diff. What they repair is not determined, "
                       "so they count against no earlier change." % (unread, len(fixes)))
    lean = set(get_meta(db, "cause_decided_without_diff", []))
    shown_without = sum(1 for u in fixes if u["id"] in lean)
    settled = sum(1 for u in fixes if u["depth"] == "settled")
    if shown_without or settled:
        missing.append("To save cost, %d of %d fixes that the first pass was sure of were not read with their diff: for "
                       "%d the second model decided what they repair from the description and the blame candidates, and "
                       "%d replaced no earlier change's lines, so there was nothing to decide. Their type is the first "
                       "pass's." % (shown_without + settled, len(fixes), shown_without, settled))
    no_target = sum(1 for u in fixes if u["depth"] in READ and not model.repairs.get(u["id"]))
    if no_target:
        missing.append("%d of %d fixes repair code older than the changes they touch, or it could not be told which "
                       "change introduced the fault. They count as fixes merged, and against no earlier change."
                       % (no_target, len(fixes)))
    relevant, classified = model.comment_counts["relevant"], model.comment_counts["classified"]
    if provider and relevant and not classified:
        missing.append("Review comments were not classified, so first-draft quality and review points are not computed.")
    elif provider and relevant and classified < relevant:
        missing.append("%d of %d review comments count as neutral: never classified, or classified with too little "
                       "confidence." % (relevant - classified, relevant))
    first_agent = min((u["date"] for u in units if u["agents"]), default=None)
    if first_agent and days(model.first, first_agent) < weights["min_units_team"]:
        missing.append("Agent traces are present from the start of the %s (%s). There is no period without "
                       "agents to compare with, so the arrival of AI itself cannot be measured here.%s" % (
                           "analyzed period" if git.get("since") else "history", first_agent,
                           " Agents may have been in use before the period; a longer period would show."
                           if git.get("since") else ""))
    if git.get("prs_not_landed"):
        missing.append("%d merged pull requests are not in the analyzed history (merged into a branch that never "
                       "reached %s, or squashed away) and are left out." % (git["prs_not_landed"], git.get("branch", "the branch")))
    if provider and provider.get("truncated"):
        missing.append("Very long pull requests were read only in part (first 100 commits, 50 reviews, 50 review "
                       "threads, 30 conversation comments): %s." % ", ".join(
                           "%d with more %s" % (v, k) for k, v in provider["truncated"].items()))
    bots = sum(1 for u in units if u["kind"] == "pr" and u["author_is_bot"])
    if bots:
        missing.append("%d pull requests were opened by an app account. The person behind them is not known, so "
                       "they are attributed to the account and to no person. Throughput per person counts this work "
                       "but not a person for it." % bots)
    if days(model.last, model.first) > -2 * weights["window_days"]:
        missing.append("The history is shorter than two comparison windows, so most comparisons are incomplete.")
    missing.append("Redistribution of work after someone joins (who moved to which part of the code) is not computed yet.")
    missing.append("Comments that were deferred to a later pull request are not followed up; they count as not followed.")
    replaced = sum(u["replaced_lines"] for u in units)
    unclear_lines = sum(u["unclear_lines"] for u in units)
    return {
        "found": found, "missing": missing,
        "unclear_units_share": rnd(len(unclear) / len(units)),
        "unclear_replaced_lines_share": rnd(unclear_lines / replaced) if replaced else None,
        "comments_classified_share": rnd(classified / relevant) if relevant else None,
        "mode": "full" if provider else "reduced",
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--data", required=True)
    parser.add_argument("--weights", default=DEFAULT_WEIGHTS)
    args = parser.parse_args(argv)

    db = open_db(args.data)
    weights = load_weights(args.weights)
    if not db.execute("SELECT 1 FROM units WHERE landed=1 LIMIT 1").fetchone():
        print(json.dumps({"ok": False, "error": "nothing collected yet; run collect_git.py first"}))
        return 1
    model = Model(db, weights)
    window = weights["window_days"]
    events = [dict(r) for r in db.execute("SELECT * FROM events ORDER BY date, id")]
    units = list(model.units.values())

    results = {
        "repo": get_meta(db, "git", {}),
        "provider": get_meta(db, "provider"),
        "generated": datetime.date.today().isoformat(),
        "first": model.first, "last": model.last, "window_days": window,
        "weights": weights,
        "totals": summarize(model, units, window, max(days(model.first, model.last), 1)),
        "headline": headline(model, weights),
        "monthly": monthly(model, window),
        "weekly": weekly(model, weights),
        "delay_curve": model.delay_curve(),
        "cohorts": cohorts(model),
        "fix_targets": fix_targets(model),
        "fixes_closing_an_issue": sum(1 for u in units if u["is_fix"] and u["issues"]),
        "reliability": reliability(model, db),
        "events": event_results(model, events, window, weights),
        "people": people_table(model, window, weights),
        "by_size": sorted(group_table(model, window, model.size_class, weights["min_units_team"]),
                          key=lambda r: "SMLX".index(r["group"][0])),
        "by_agent": group_table(model, window, lambda u: "with agent trace" if u["agents"] else "no agent trace",
                                weights["min_units_team"]),
        "by_model": sorted(group_table(model, window, main_model, weights["min_units_team"]),
                           key=lambda r: -r["units"]),
        "by_type": dict(collections.Counter(
            max(u["parts"].items(), key=lambda kv: kv[1])[0] for u in units)),
        "worst": [
            {"what": ("#%d " % u["number"] if u["number"] else "") + (u["title"] or "")[:90], "url": u["url"],
             "author": u["author"], "date": u["date"], "size": u["size"],
             "outcome": rnd(model.outcome(u)), "replaced_share": rnd(min(u["replaced_lines"] / u["size"], 1.0))}
            for u in sorted((u for u in units if u["size"] >= 50 and u["hits"]),
                            key=lambda u: model.outcome(u))[:15]
        ],
    }
    results["findings"] = findings(model, db, results, weights)
    path = os.path.join(args.data, "results.json")
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(results, handle, indent=1, ensure_ascii=False)
    print(json.dumps({"ok": True, "results": path, "findings": results["findings"],
                      "totals": results["totals"]}, indent=1, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
