#!/usr/bin/env python3
"""Turn results.json into one self-contained HTML report.

Usage: report.py --data DIR [--out FILE] [--anonymize]

The file needs no server, no network and no library. Also prints the summary
the agent relays in chat: what was recognized and what could not be.

--anonymize writes a report that can be shown to others: every person becomes
"Contributor A", "B", ... by volume of changes, and the list of single changes
is left out. Numbers for the team do not change.
"""

import argparse
import datetime
import html
import json
import math
import os
import re
import sqlite3
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from common import is_agent, is_service, parse_day  # noqa: E402

W, H = 960, 200
LEFT, RIGHT, TOP, BOTTOM = 56, 96, 38, 26


def esc(value):
    return html.escape("" if value is None else str(value), quote=True)


def fmt(value, digits=2):
    if value is None:
        return "–"
    if isinstance(value, float):
        if abs(value) >= 10000:
            return compact(value)
        return ("%.*f" % (digits, value)).rstrip("0").rstrip(".") if digits else "%d" % round(value)
    return "{:,}".format(value) if isinstance(value, int) else str(value)


def compact(value):
    value = float(value)
    for limit, suffix in ((1e9, "B"), (1e6, "M"), (1e3, "K")):
        if abs(value) >= limit:
            return ("%.1f" % (value / limit)).rstrip("0").rstrip(".") + suffix
    return "%d" % round(value)


def share(value):
    return "–" if value is None else "%.1f%%" % (value * 100)


def times(value):
    return "–" if value is None else "×" + fmt(float(value), 2)


def nice_ticks(low, high, count=4):
    if high <= low:
        high = low + 1
    raw = (high - low) / count
    power = 10 ** math.floor(math.log10(raw))
    step = next(m * power for m in (1, 2, 2.5, 5, 10) if m * power >= raw)
    value = math.floor(low / step) * step
    ticks = []
    while value < high + step * 0.999:
        ticks.append(round(value, 10))
        value += step
    return ticks


class Timeline:
    """Shared horizontal scale: every chart uses the same dates at the same x."""

    def __init__(self, weeks):
        self.start = parse_day(weeks[0]["week"])
        self.end = parse_day(weeks[-1]["week"]) + datetime.timedelta(days=7)
        self.span = max((self.end - self.start).days, 1)
        self.weeks = weeks
        self.points = [self.x(parse_day(w["week"]) + datetime.timedelta(days=3)) for w in weeks]

    def x(self, date):
        if isinstance(date, str):
            date = parse_day(date)
        return LEFT + (W - LEFT - RIGHT) * (date - self.start).days / self.span

    def month_starts(self):
        cursor = self.start.replace(day=1)
        while cursor < self.end:
            if cursor >= self.start:
                yield cursor
            cursor = (cursor.replace(day=28) + datetime.timedelta(days=4)).replace(day=1)


def label_width(text):
    """Roughly how wide a bold 12px label is drawn, in chart units."""
    return 7.2 * len(text)


def stroke(cls, segment):
    """A run of weeks with a value: a line, or a point when the run is a single week."""
    if len(segment) > 1:
        return ['<polyline class="line %s" points="%s"/>' % (cls, " ".join(segment))]
    if segment:
        return ['<circle class="dot %s" cx="%s" cy="%s" r="3"/>' % ((cls,) + tuple(segment[0].split(",")))]
    return []


def chart(timeline, title, subtitle, series, events, unit_format=compact, top=None, note=None, about=None, empty=None):
    """One measure over time. `series` is a list of (label, css class, values, hollow flags)."""
    values = [v for _, _, data, _ in series for v in data if v is not None]
    low = min(0, min(values)) if values else 0
    ticks = nice_ticks(low, top if top is not None else (max(values) if values else 1))
    low, high = ticks[0], ticks[-1]
    plot_h = H - TOP - BOTTOM

    def y(value):
        return TOP + plot_h * (1 - (value - low) / (high - low))

    parts = ['<svg viewBox="0 0 %d %d" role="img" aria-label="%s" class="chart" data-chart>' % (W, H, esc(title))]
    for tick in ticks:
        parts.append('<line class="grid" x1="%d" x2="%d" y1="%.1f" y2="%.1f"/>' % (LEFT, W - RIGHT, y(tick), y(tick)))
        if values:
            parts.append('<text class="tick" x="%d" y="%.1f" text-anchor="end">%s</text>' % (LEFT - 8, y(tick) + 4, esc(unit_format(tick))))
    if not values:
        # A scale with nothing on it reads as a measured zero. Say that there is nothing yet.
        parts.append('<text class="empty" x="%.1f" y="%.1f" text-anchor="middle">%s</text>' % (
            (LEFT + W - RIGHT) / 2.0, TOP + plot_h / 2.0, esc(empty or "Nothing to show for this period.")))
    parts.append('<line class="axis" x1="%d" x2="%d" y1="%.1f" y2="%.1f"/>' % (LEFT, W - RIGHT, y(0), y(0)))
    months = list(timeline.month_starts())
    for month in months:
        # Over a long history, label quarters only, and say the year where it changes.
        if len(months) > 18 and month.month not in (1, 4, 7, 10):
            continue
        text = month.strftime("%b %Y") if month.month == 1 or month == months[0] else month.strftime("%b")
        parts.append('<text class="tick" x="%.1f" y="%d" text-anchor="middle">%s</text>' % (
            timeline.x(month), H - 8, esc(text)))

    previous_x, raised = None, False
    for event in events:
        ex = timeline.x(event["date"])
        if not LEFT <= ex <= W - RIGHT:
            continue  # an event from before the analyzed period has no place on this scale
        # Two events close together: lift every second number so they do not run into each other.
        raised = previous_x is not None and ex - previous_x < 16 and not raised
        previous_x = ex
        top_y = TOP - (18 if raised else 4)
        parts.append('<line class="event" x1="%.1f" x2="%.1f" y1="%d" y2="%.1f"/>' % (ex, ex, top_y, TOP + plot_h))
        parts.append('<text class="event-label" x="%.1f" y="%d" text-anchor="middle">%d</text>' % (ex, top_y - 4, event["n"]))
        # The number alone says nothing: hovering it names the event. Drawn above the plot, so it
        # does not take the pointer away from the weekly values.
        parts.append('<rect class="ev" x="%.1f" y="%d" width="16" height="16" data-event="%d"/>' % (ex - 8, top_y - 16, event["n"]))

    ends = []
    for label, cls, data, hollow in series:
        segment, last_point = [], None
        for index, value in enumerate(data):
            if value is None:
                parts.extend(stroke(cls, segment))
                segment = []
                continue
            px, py = timeline.points[index], y(value)
            segment.append("%.1f,%.1f" % (px, py))
            last_point = (px, py, value)
            if hollow and hollow[index]:
                parts.append('<circle class="dot %s hollow" cx="%.1f" cy="%.1f" r="4"/>' % (cls, px, py))
        parts.extend(stroke(cls, segment))
        if last_point:
            parts.append('<circle class="dot %s end" cx="%.1f" cy="%.1f" r="4"/>' % (cls, last_point[0], last_point[1]))
            ends.append([last_point[0] + 9, last_point[1] + 4, unit_format(last_point[2]), label,
                         last_point[0] >= timeline.points[-1] - 0.05])
    # The name goes beside the value only when there is room for it: every line runs to the last
    # week and every label fits before the edge. Otherwise the legend names the lines.
    named = len(series) > 1 and all(
        at_end and x + label_width("%s %s" % (text, label)) <= W for x, _, text, label, at_end in ends)
    ends = [[x, ey, "%s %s" % (text, label) if named else text] for x, ey, text, label, _ in ends]
    # End labels that would sit on top of each other are spread apart.
    ends.sort(key=lambda e: e[1])
    for index in range(1, len(ends)):
        for other in ends[:index]:
            overlap = ends[index][0] < other[0] + label_width(other[2]) and other[0] < ends[index][0] + label_width(ends[index][2])
            if overlap and ends[index][1] - other[1] < 13:
                ends[index][1] = other[1] + 13
    for ex, ey, text in ends:
        parts.append('<text class="end-label" x="%.1f" y="%.1f">%s</text>' % (ex, ey, esc(text)))
    parts.append('<line class="cross" x1="0" x2="0" y1="%d" y2="%.1f" visibility="hidden"/>' % (TOP, TOP + plot_h))
    parts.append('<rect class="hit" x="%d" y="%d" width="%d" height="%d"/>' % (LEFT, TOP, W - LEFT - RIGHT, plot_h))
    parts.append("</svg>")

    legend = ""
    if len(series) > 1:
        legend = '<div class="legend">%s</div>' % "".join(
            '<span><i class="key %s"></i>%s</span>' % (cls, esc(label)) for label, cls, _, _ in series)
    return '<figure><figcaption><b>%s</b>%s <span>%s</span></figcaption>%s%s%s</figure>' % (
        esc(title), info(about), esc(subtitle), legend, "".join(parts), '<p class="note">%s</p>' % esc(note) if note else "")


def sparkline(points):
    """Recovery after an event: each step relative to the level before it (1.0 = same)."""
    known = [p for p in points if p is not None]
    if not known:
        return ""
    width, height, pad = 150, 36, 4
    high = max(max(known), 1.2)
    step = (width - 2 * pad) / max(len(points) - 1, 1)

    def y(value):
        return pad + (height - 2 * pad) * (1 - value / high)

    coords = ["%.1f,%.1f" % (pad + i * step, y(p)) for i, p in enumerate(points) if p is not None]
    return ('<svg class="spark" viewBox="0 0 %d %d" role="img" aria-label="30-day steps after the event, relative to before">'
            '<line class="axis" x1="%d" x2="%d" y1="%.1f" y2="%.1f"/><polyline class="line s1" points="%s"/></svg>') % (
        width, height, pad, width - pad, y(1.0), y(1.0), " ".join(coords))


class Raw(str):
    """Markup that is already escaped."""


# How each number is calculated, shown in a bubble next to its label. One place, so that the
# same word means the same thing wherever it appears. Keep each in step with score.py.
GLOSSARY = {
    "change": "One merged pull request, or a commit that reached the branch without one. Commits inside a pull request "
              "are never counted on their own.",
    "feature": "A merged change that a model classified as at least half new behaviour or capability. It reads the title "
               "and description first, and the diff wherever a fix was possible or the first reading was unsure. Changes "
               "linked to the same issue count as one feature. Refactors, chores and changes of unclear type are neither "
               "features nor fixes. This need not match what the team calls a feature.",
    "fix": "A merged change that is at least half repair of code that was wrong: a bug fix, a revert, or a corrective "
           "rewrite. A cheaper model reads the title and description; a stronger model then reads the diff of everything "
           "that might be a fix and decides. The title does not decide: 'fix' on a diff that adds a capability is a "
           "feature, 'add' on a diff that makes existing behaviour stop failing is a fix.",
    "net": "Features minus fixes. It keeps a jump that is made of repairs from looking like output. Below zero, more "
           "repairs than new features were merged.",
    "fixes_per_feature": "Fixes merged divided by features merged, over the same period. It says nothing about which "
                         "feature each fix repairs.",
    "needed_fix": "A feature needed a fix when a later fix was judged, from its diff, to repair a fault that this feature "
                  "introduced, and that fix was merged within the stated number of days of the feature. Blame proposes "
                  "the candidates (whose lines the fix replaced); the model names the one at fault, or none. Only "
                  "features merged at least that many days ago are counted, so a recent feature is 'not known yet', "
                  "never clean. A fix whose origin could not be named counts against no feature, so the true share is "
                  "higher.",
    "traced": "Fixes for which the model could name the earlier change whose fault they repair. Only these count against "
              "a feature.",
    "closes_issue": "Fixes that are linked to an issue in the tracker. The others were found and repaired without a "
                    "report.",
    "throughput_team": "Features per month in the last 90 days of the analyzed period, divided by features per month in "
                       "its first 90 days. The number of people is ignored. When some 90 days in between ran clearly above "
                       "both, the box names that peak, measured against the same start.",
    "throughput_person": "Features per person per month at the end of the period, divided by the same at its start. "
                         "People are the identities with at least one merged change in that part of the period; app "
                         "accounts are left out. This is the main measure. When some 90 days in between ran clearly above "
                         "both the start and the end, the box names that peak.",
    "quality_box": "The share of features that had no fix traced to them within 90 days of their merge. The last 90 days "
                   "are left out, because those features have not been watched long enough, so 'the end' here is the 90 "
                   "days before that. See 'needed a fix' in section 2 for how a fix is traced to a feature.",
    "throughput_event": "Features per person per month in the days after the event, divided by the same in the days "
                        "before it. People are the identities with at least one merged change on that side.",
    "first_draft": "1.0 means merged without corrections. Every review comment by a person that was followed by a commit "
                   "takes points away, more for a bug or a design problem than for a nit (the weights are in section 9). "
                   "Averaged over pull requests, larger ones weighing more. Comments by bots are not scored.",
    "density": "Fixes traced to features, per 1000 lines of those features, per 30 days they have been watched. "
               "Counting against lines and time makes a large feature comparable with a small one, and a new one with "
               "an old one.",
    "median_size": "The median number of lines added plus removed per merged change.",
    "days_open": "The median time from the moment a pull request was opened to the moment it was merged. Time "
                 "spent as a draft counts. Changes that did not come through a pull request are left out. When code is "
                 "written faster but this does not move, writing was not what the team was waiting for.",
    "days_to_review": "The median time from the opening of a pull request to the first review by a person other than its "
                      "author. Reviews by bots do not count, and pull requests merged without such a review are "
                      "left out.",
    "agent_trace": "The share of these changes that carry an explicit trace of a coding agent: a co-author line, an agent "
                   "or app account, a mark in the pull request. Agents are never guessed from style, so help that left "
                   "no trace counts as human.",
    "to_date": "The share of the quarter's features that have had a fix traced to them so far, however late. A young "
               "quarter has had less time.",
    "late_first_fix": "The share of the quarter's features whose first traced fix arrived only after that many days. "
                      "These are the faults a shorter window does not see.",
    "origin_named": "Fixes of this quarter for which the model could name the earlier change at fault. The columns to "
                    "the right are counted over these only.",
    "repaired_age": "For fixes with a named origin: days between the merge of the change at fault and the merge of the "
                    "fix.",
    "repair_points": "Earned by repairing other changes: a share of the penalty each repair puts on what it repairs, less "
                     "if the repair itself was repaired later.",
    "review_points": "Earned by review comments that were followed by a commit, weighted by how serious the comment was, "
                     "with a cap per pull request.",
    "confirmed_later": "Review comments that were not followed at the time, on a file that a later repair then touched. "
                       "They earn extra review points.",
    "missed_review": "A share of the penalty of changes this identity approved and that were repaired later.",
    "replaced": "The share of the change's lines that later changes replaced, as found by blame.",
    "outcome": "1 minus the penalties from later changes that replaced this change's lines, each weighted by the share of "
               "lines replaced and by what replaced them (a revert costs more than a fix; a feature or a chore costs "
               "nothing). 1.0 means untouched by repairs.",
    "unclear_share": "Changes the model did not classify, or classified with low confidence. They count as neither "
                     "features nor fixes.",
    "comments_share": "Review comments by people for which a model gave a severity. First-draft quality rests on these.",
}

# Table headers that mean one of the above.
HEADER_INFO = {
    "Changes": "change", "Features": "feature", "Fixes": "fix", "Net": "net", "Net of fixes": "net",
    "Throughput": "throughput_event", "Features that needed a fix": "needed_fix",
    "Fixes per 1000 lines per month": "density", "First draft": "first_draft", "Median size": "median_size",
    "Open until merge": "days_open", "Until first review": "days_to_review",
    "With agent trace": "agent_trace", "To date": "to_date", "Origin named": "origin_named",
    "Median age of repaired code": "repaired_age", "Close a reported issue": "closes_issue",
    "Repair points": "repair_points", "Review points": "review_points", "Confirmed later": "confirmed_later",
    "Missed in review": "missed_review", "Replaced": "replaced", "Outcome": "outcome",
}


def info(key):
    """The (i) next to a label: hover, focus or tap shows how the number is calculated."""
    if key not in GLOSSARY:
        return ""
    # The text itself is written once, at the end of the page; a long table repeats only the key.
    return Raw(' <button type="button" class="i" aria-label="How this is calculated" data-info="%s">i</button>' % esc(key))


def header_info(header):
    if re.match(r"Fix within \d+ days$", header):
        return info("needed_fix")
    if re.match(r"First fix after day \d+$", header):
        return info("late_first_fix")
    return info(HEADER_INFO.get(header))


def table(headers, rows, numeric_from=1):
    head = "".join("<th%s>%s%s</th>" % (' class="num"' if i >= numeric_from else "", esc(h), header_info(h))
                   for i, h in enumerate(headers))
    body = "".join(
        "<tr>%s</tr>" % "".join(
            "<td%s>%s</td>" % (' class="num"' if i >= numeric_from else "", cell if isinstance(cell, Raw) else esc(cell))
            for i, cell in enumerate(row))
        for row in rows)
    return '<div class="scroll"><table><thead><tr>%s</tr></thead><tbody>%s</tbody></table></div>' % (head, body)


def pct(value):
    return "not known yet" if value is None else "%d%%" % round(value * 100)


def rate_pair(before, after, window):
    key = str(window)
    return "%s → %s" % (pct(before["fix_rate"][key]["rate"]), pct(after["fix_rate"][key]["rate"]))


def duration(value):
    """A wait given in days, said in hours while it is short."""
    if value is None:
        return "–"
    if value < 2:
        return "%s h" % fmt(float(value) * 24, 1)
    return "%s days" % fmt(float(value), 1)


def side(summary):
    text = "%s changes: %s features, %s fixes; %s people; median size %s lines" % (
        fmt(summary["units"]), fmt(summary["features"]), fmt(summary["fixes"]), fmt(summary["people"]),
        fmt(summary["median_size"], 0))
    if summary.get("days_open") is not None:
        text += "; a pull request was open for %s (median)" % duration(summary["days_open"])
        if summary.get("days_to_review") is not None:
            text += ", %s to its first review" % duration(summary["days_to_review"])
    return text


def event_title(event):
    members = event.get("members") or []
    if len(members) <= 1:
        return esc(event["title"])
    return "%d events close together" % len(members)


def event_card(event, windows):
    comparison = event["comparison"]
    members = event.get("members") or []
    listing = ""
    if len(members) > 1:
        listing = '<ul class="members">%s</ul>' % "".join(
            "<li><b>%s</b> %s</li>" % (esc(m["date"]), esc(m["title"])) for m in members)
    head = '<header><span class="badge">%d</span><div><h3>%s</h3><p class="meta">from %s%s</p></div></header>%s' % (
        event["n"], event_title(event), esc(event["date"]),
        "" if len(members) > 1 else " · " + esc(event["type"].replace("_", " ")), listing)
    before, after = comparison["before"], comparison["after"]
    window = comparison["fix_window"]
    others = [w for w in windows if w != window]
    if window:
        big = rate_pair(before, after, window)
        label = "Features that needed a fix within %d days" % window
    else:
        big, label = "not known yet", "Features that needed a fix"
    tiles = (
        '<div class="tiles">'
        '<div class="tile"><span class="label">Throughput%s</span><span class="value">%s</span>'
        '<span class="sub">features per person per month: %s → %s</span>'
        '<span class="sub">net of fixes (features minus fixes, whole team): %s · features, whole team: %s</span>%s</div>'
        '<div class="tile"><span class="label">%s%s</span><span class="value">%s</span>'
        '<span class="sub">%s</span>'
        '<span class="sub">fixes per feature: %s → %s · first draft%s: %s → %s</span></div>'
        '</div>') % (
        info("throughput_event"), times(comparison["throughput_x"]), fmt(before["features_per_person_month"], 1), fmt(after["features_per_person_month"], 1),
        times(comparison.get("net_x")), times(comparison.get("features_x")),
        '<span class="sub">a pull request was open for (median)%s: %s → %s</span>' % (
            info("days_open"), duration(before["days_open"]), duration(after["days_open"]))
        if before.get("days_open") is not None and after.get("days_open") is not None else "",
        esc(label), info("needed_fix"), esc(big),
        esc(" · ".join("within %d days: %s" % (w, rate_pair(before, after, w)) for w in others)),
        fmt(before["fixes_per_feature"]), fmt(after["fixes_per_feature"]), info("first_draft"),
        fmt(before["draft"], 2), fmt(after["draft"], 2))
    notes = "".join('<li>%s</li>' % esc(n) for n in comparison["notes"])
    if event.get("overlaps"):
        notes += "<li>Within %s of: %s. The effects cannot be told apart.</li>" % (
            "half a comparison window", esc("; ".join(event["overlaps"])))
    details = ['<p class="meta">Before (%d days): %s.<br>After (%d days): %s.</p>' % (
        comparison["before_days"], esc(side(before)), comparison["after_days"], esc(side(after)))]
    curve = (event.get("recovery") or {}).get("throughput")
    if curve:
        details.append('<h4>After the event, in 30-day steps</h4><div class="recovery"><span>Throughput: %s%s</span>%s</div>' % (
            esc(curve["status"]),
            " (lowest %s of the earlier level%s)" % (
                times(curve["lowest"]),
                ", back after %d months" % curve["months_to_recover"] if curve.get("months_to_recover") else "")
            if curve.get("lowest") is not None else "",
            sparkline(curve["points"])))
    steps = event.get("fix_rate_steps")
    if steps and steps["points"]:
        details.append('<div class="recovery"><span>Features that needed a fix within %d days, step by step: %s</span></div>' % (
            steps["window"], esc(", ".join(pct(p) for p in steps["points"]))))
    if event.get("people"):
        details.append("<h4>People with enough changes on both sides</h4>" + table(
            ["Person", "Before", "After", "Throughput", "First draft"],
            [[p["person"], p["units_before"], p["units_after"], times(p["throughput_x"]), times(p["draft_x"])]
             for p in event["people"]]))
    evidence = "".join('<p class="meta">Evidence: %s</p>' % esc(m["evidence"]) for m in members if m.get("evidence"))
    return ('<article class="card">%s<p class="sentence">%s</p>%s%s<details><summary>Details</summary>%s%s</details></article>' % (
        head, esc(comparison["sentence"]), tiles, '<ul class="notes">%s</ul>' % notes if notes else "",
        "".join(details), evidence))


def label(index):
    """0 -> Contributor A, 25 -> Z, 26 -> AA."""
    letters = ""
    index += 1
    while index:
        index, rest = divmod(index - 1, 26)
        letters = chr(65 + rest) + letters
    return "Contributor " + letters


def known_identities(results, data=None):
    """Every way a person is written, in the results and in the collected data.

    Returns (groups, volume): groups maps each name, login and email to one key per person, volume
    is that person's number of changes. App and agent accounts are not people and are left out.
    """
    parent, volume, not_people = {}, {}, set()

    def find(name):
        parent.setdefault(name, name)
        while parent[name] != name:
            parent[name] = parent[parent[name]]
            name = parent[name]
        return name

    def same(*names):
        names = [n for n in names if n]
        for name in names:
            parent[find(name)] = find(names[0])

    for person in results.get("people", []):
        if person.get("is_person", True):
            same(person["person"])
            volume[person["person"]] = person.get("units", 0)
        else:
            not_people.add(person["person"])
    for event in results.get("events", []):
        # Only who joined or left is a person; the subject of other events is a file or a tool.
        if event.get("type") in ("person_joined", "person_left"):
            same(event.get("subject"))
        same((event.get("onboarded_by") or {}).get("person"))
        for person in event.get("people") or []:
            same(person["person"])
    for change in results.get("worst", []):
        same(change.get("author"))

    path = os.path.join(data, "10x.db") if data else None
    if path and os.path.exists(path):
        db = sqlite3.connect(path)
        try:
            for login, author, bot, count in db.execute(
                    "SELECT login, author, MAX(author_is_bot), SUM(landed) FROM units GROUP BY 1, 2"):
                if bot:
                    not_people.update(n for n in (login, author) if n)
                    continue
                same(author, login)
                if author:
                    volume[author] = volume.get(author, 0) + (count or 0)
            for name, email in db.execute("SELECT DISTINCT author_name, author_email FROM commits"):
                same(name, email)
            for table in ("reviews", "comments"):
                for author, bot in db.execute("SELECT author, MAX(is_bot) FROM %s GROUP BY 1" % table):
                    if bot:
                        not_people.add(author)
                    else:
                        same(author)
            row = db.execute("SELECT value FROM meta WHERE key='aliases'").fetchone()
            for other, keep in (json.loads(row[0]) if row else {}).items():
                same(keep, other)
        finally:
            db.close()

    def is_account(name):
        return name in not_people or is_service(name) or is_agent(name) or name.endswith("[bot]")

    groups = {}
    for name in parent:
        members = groups.setdefault(find(name), [])
        members.append(name)
    out, totals = {}, {}
    for key, members in groups.items():
        # A person who shares a name or an address with an app account is still a person; the account is not.
        people = [m for m in members if not is_account(m)]
        for member in people:
            out[member] = key
        if people:
            totals[key] = max(volume.get(m, 0) for m in members)
    return out, totals


def own_words():
    """The words this tool writes itself, taken from its own source."""
    words = set()
    folder = os.path.dirname(os.path.abspath(__file__))
    for name in os.listdir(folder):
        if name.endswith(".py"):
            with open(os.path.join(folder, name), encoding="utf-8") as handle:
                words.update(re.findall(r"[a-z0-9]+", handle.read().lower()))
    return words


def replacer(names):
    """A function that replaces every one of `names` in a text, whole words only."""
    if not names:
        return lambda text: text
    lookup = {name.lower(): text for name, text in names.items()}
    # Longest first, so that an address is replaced whole and not by the login inside it.
    pattern = re.compile(r"(?<![\w-])(%s)(?![\w-])" % "|".join(
        re.escape(name) for name in sorted(names, key=len, reverse=True)), re.IGNORECASE)
    return lambda text: pattern.sub(lambda found: lookup[found.group(1).lower()], text)


def anonymize(results, data=None):
    """The same results with every person replaced by a stable label, the busiest first.

    Where the results hold a name as a name (a row of the people table, who joined), it is always
    replaced. Everywhere else the text is searched for every known name, login and email, except
    names that are also words this tool writes itself ("commit", "is"): replacing those would
    garble its own sentences. The changes listed one by one are dropped: a pull request number
    names its author as surely as a login does.
    """
    groups, totals = known_identities(results, data)
    order = sorted(totals, key=lambda key: (-totals[key], key))
    labels = {key: label(index) for index, key in enumerate(order)}
    names = {name: labels[key] for name, key in groups.items()}
    provider = results.get("provider") or {}
    # The repository's own name is not a person, even when an account is called the same.
    own = own_words() | {(provider.get(key) or "").lower() for key in ("owner", "name", "provider")}
    in_text = replacer({name: text for name, text in names.items() if name.lower() not in own})

    def scrub(value):
        if isinstance(value, str):
            return in_text(value)
        if isinstance(value, list):
            return [scrub(item) for item in value]
        if isinstance(value, dict):
            return {key: scrub(item) for key, item in value.items()}
        return value

    def person(entry):
        return dict(entry, person=names.get(entry["person"], entry["person"]))

    out = dict(results)
    out["people"] = [dict(scrub(p), **person(p)) for p in results.get("people", [])]
    # "ana joined": the title is written from the subject, so the subject is replaced in it whatever it is.
    joined = {e["subject"] for e in results.get("events", [])
              if e.get("type") in ("person_joined", "person_left") and e.get("subject") in names}
    subjects = replacer({name: names[name] for name in joined})

    def titled(entry):
        entry = dict(entry)
        for key in ("title", "reason"):
            if isinstance(entry.get(key), str):
                entry[key] = subjects(entry[key])
        if entry.get("overlaps"):
            entry["overlaps"] = [subjects(title) for title in entry["overlaps"]]
        return entry

    events = []
    for event in results.get("events", []):
        entry = titled(event)
        if event.get("members"):
            entry["members"] = [titled(member) for member in event["members"]]
        entry = scrub(entry)
        if event.get("subject") in joined:
            entry["subject"] = names[event["subject"]]
        if event.get("people"):
            entry["people"] = [dict(scrub(p), **person(p)) for p in event["people"]]
        if event.get("onboarded_by"):
            entry["onboarded_by"] = dict(scrub(event["onboarded_by"]), **person(event["onboarded_by"]))
        events.append(entry)
    out["events"] = events
    for key, value in results.items():
        if key not in ("provider", "weights", "repo", "people", "events", "worst"):
            out[key] = scrub(value)
    out["repo"] = dict(results.get("repo") or {}, repo=os.path.basename((results.get("repo") or {}).get("repo") or ""))
    out["worst"] = []
    out["anonymized"] = True
    return out


CSS = """
:root{color-scheme:light;--page:#f9f9f7;--surface:#fcfcfb;--ink:#0b0b0b;--ink2:#52514e;--muted:#898781;
--grid:#e1e0d9;--axis:#c3c2b7;--border:rgba(11,11,11,.10);--s1:#2a78d6;--s2:#eb6834;--s3:#1baf7a;--s4:#eda100}
@media (prefers-color-scheme:dark){:root{color-scheme:dark;--page:#0d0d0d;--surface:#1a1a19;--ink:#f0efec;
--ink2:#c3c2b7;--muted:#898781;--grid:#2c2c2a;--axis:#383835;--border:rgba(255,255,255,.10);--s1:#3987e5;--s2:#d95926;--s3:#199e70;--s4:#c98500}}
*{box-sizing:border-box}
body{margin:0;background:var(--page);color:var(--ink);font:15px/1.5 system-ui,-apple-system,"Segoe UI",sans-serif}
main{max-width:1040px;margin:0 auto;padding:32px 20px 80px}
h1{font-size:28px;margin:0 0 4px}h2{font-size:20px;margin:48px 0 12px}h3{font-size:16px;margin:0}
h4{font-size:14px;margin:18px 0 6px}main>h3{margin:28px 0 6px}
p{margin:6px 0}.meta,.note,figcaption span{color:var(--ink2);font-size:13px}
.lead{color:var(--ink2);margin:0 0 24px}
.cols{display:grid;grid-template-columns:repeat(auto-fit,minmax(300px,1fr));gap:16px}
.panel,.card,figure{background:var(--surface);border:1px solid var(--border);border-radius:10px;padding:16px 18px;margin:0 0 16px}
.panel ul{margin:6px 0;padding-left:20px}.panel li{margin:4px 0}
figure{padding:14px 14px 8px}figcaption{margin:0 4px 4px}
.chart{width:100%;height:auto;display:block;overflow:visible}
.grid{stroke:var(--grid);stroke-width:1}.axis{stroke:var(--axis);stroke-width:1}
.tick{fill:var(--muted);font-size:11px;font-variant-numeric:tabular-nums}
.line{fill:none;stroke-width:2;stroke-linejoin:round;stroke-linecap:round}
.line.s1{stroke:var(--s1)}.line.s2{stroke:var(--s2)}
.dot{stroke:var(--surface);stroke-width:2}.dot.s1{fill:var(--s1)}.dot.s2{fill:var(--s2)}
.dot.hollow{fill:var(--surface);stroke-width:2}.dot.s1.hollow{stroke:var(--s1)}.dot.s2.hollow{stroke:var(--s2)}
.end-label{fill:var(--ink);font-size:12px;font-weight:600;paint-order:stroke;stroke:var(--surface);stroke-width:3px;stroke-linejoin:round}
.empty{fill:var(--ink2);font-size:13px;paint-order:stroke;stroke:var(--surface);stroke-width:6px;stroke-linejoin:round}
.event{stroke:var(--ink2);stroke-width:1;opacity:.55}.event.unsure{opacity:.25}
.event-label{fill:var(--ink2);font-size:10px;font-weight:600}
.cross{stroke:var(--ink);stroke-width:1;opacity:.5}.hit{fill:transparent}
.legend{display:flex;gap:16px;font-size:13px;color:var(--ink2);margin:0 4px 2px}
.key{display:inline-block;width:14px;height:2px;vertical-align:middle;margin-right:6px}
.key.s1{background:var(--s1)}.key.s2{background:var(--s2)}
.tip{position:fixed;pointer-events:none;background:var(--surface);border:1px solid var(--border);border-radius:8px;
padding:8px 10px;font-size:12px;box-shadow:0 4px 16px rgba(0,0,0,.12);display:none;z-index:5;min-width:190px}
.tip b{display:block;margin-bottom:4px}.tip div{display:flex;justify-content:space-between;gap:16px}
.tip div span:first-child{color:var(--ink2)}.tip div span:last-child{font-weight:600;font-variant-numeric:tabular-nums}
.card header{display:flex;gap:12px;align-items:flex-start;margin-bottom:10px}
.badge{flex:none;width:26px;height:26px;border-radius:50%;border:1px solid var(--axis);color:var(--ink2);
font-size:12px;font-weight:600;display:flex;align-items:center;justify-content:center}
.tiles{display:grid;grid-template-columns:1fr 1fr;gap:12px}
.tile{border:1px solid var(--border);border-radius:8px;padding:10px 14px;display:flex;flex-direction:column}
.tile .label{color:var(--ink2);font-size:13px}.tile .value{font-size:32px;font-weight:600;line-height:1.2}
.tile .sub{color:var(--ink2);font-size:12px}
.tiles.three{grid-template-columns:repeat(3,1fr);margin:0 0 6px}.tile .peak{color:var(--ink);font-weight:600;margin-top:4px}.tiles.three .value{font-size:44px}
@media (max-width:760px){.tiles.three{grid-template-columns:1fr}}
.none{color:var(--ink2)}.sentence{font-size:16px;margin:0 0 12px}.members{margin:0 0 10px 38px;padding-left:16px;font-size:13px;color:var(--ink2)}.key.s3{background:var(--s3)}.key.s4{background:var(--s4)}.line.s4{stroke:var(--s4)}.dot.s4{fill:var(--s4)}.dot.s4.hollow{stroke:var(--s4)}.line.s3{stroke:var(--s3)}.dot.s3{fill:var(--s3)}.dot.s3.hollow{stroke:var(--s3)}.hero{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px;margin:0 0 8px}.hero .tile .value{font-size:30px}.notes{color:var(--ink2);font-size:13px;margin:10px 0 0;padding-left:18px}
details{margin-top:10px}summary{cursor:pointer;color:var(--ink2);font-size:13px}
.recovery{display:flex;align-items:center;justify-content:space-between;gap:12px;font-size:13px;margin:4px 0}
.spark{width:150px;height:36px;flex:none}
.scroll{overflow-x:auto}table{border-collapse:collapse;width:100%;font-size:13px}
th,td{text-align:left;padding:6px 10px;border-bottom:1px solid var(--grid);white-space:nowrap}
th{color:var(--ink2);font-weight:600}td.num,th.num{text-align:right;font-variant-numeric:tabular-nums}
td:first-child{white-space:normal}
ol.events{columns:2;column-gap:32px;font-size:13px;padding-left:22px;margin:8px 0}
ol.events li{break-inside:avoid;margin:2px 0}ol.events .meta{font-size:12px}
.reliability{display:flex;gap:24px;flex-wrap:wrap;margin:10px 0 0}
.reliability div{display:flex;flex-direction:column}.reliability b{font-size:22px}
.reliability span{color:var(--ink2);font-size:12px}
@media (max-width:640px){.tiles{grid-template-columns:1fr}ol.events{columns:1}}
.i{all:unset;box-sizing:border-box;display:inline-flex;align-items:center;justify-content:center;width:15px;height:15px;
margin-left:3px;border:1px solid var(--axis);border-radius:50%;color:var(--ink2);font:italic 600 10px/1 Georgia,serif;
cursor:help;vertical-align:1px;flex:none}
.i:hover,.i:focus-visible,.i.on{background:var(--ink);border-color:var(--ink);color:var(--surface)}
.ev{fill:transparent;cursor:help;pointer-events:all}
.bubble{position:fixed;display:none;z-index:6;max-width:340px;background:var(--surface);color:var(--ink);
border:1px solid var(--border);border-radius:8px;padding:10px 12px;font-size:13px;line-height:1.45;
box-shadow:0 4px 16px rgba(0,0,0,.14);white-space:pre-line}
@media print{.i,.bubble{display:none}}
"""

JS = """
const months = JSON.parse(document.getElementById('months').textContent);
const tip = document.querySelector('.tip');
const charts = [...document.querySelectorAll('[data-chart]')];
function show(index, x, clientX, clientY) {
  charts.forEach(c => { const l = c.querySelector('.cross'); l.setAttribute('x1', x); l.setAttribute('x2', x); l.setAttribute('visibility', 'visible'); });
  const m = months[index];
  tip.replaceChildren();
  const head = document.createElement('b'); head.textContent = 'week of ' + m.week; tip.append(head);
  for (const [label, value] of m.rows) {
    const row = document.createElement('div'), a = document.createElement('span'), b = document.createElement('span');
    a.textContent = label; b.textContent = value; row.append(a, b); tip.append(row);
  }
  tip.style.display = 'block';
  const width = tip.offsetWidth, left = clientX + 16 + width > innerWidth ? clientX - 16 - width : clientX + 16;
  tip.style.left = left + 'px'; tip.style.top = Math.max(8, clientY - 20) + 'px';
}
function hide() { tip.style.display = 'none'; charts.forEach(c => c.querySelector('.cross').setAttribute('visibility', 'hidden')); }
charts.forEach(chart => {
  const hit = chart.querySelector('.hit');
  hit.addEventListener('pointermove', e => {
    const box = chart.getBoundingClientRect(), x = (e.clientX - box.left) * %d / box.width;
    let best = 0; months.forEach((m, i) => { if (Math.abs(m.x - x) < Math.abs(months[best].x - x)) best = i; });
    show(best, months[best].x, e.clientX, e.clientY);
  });
  hit.addEventListener('pointerleave', hide);
});
""" % W

INFO_JS = """
const glossary = JSON.parse(document.getElementById('glossary').textContent);
const eventNames = JSON.parse(document.getElementById('events').textContent);
const bubble = document.querySelector('.bubble');
let pinned = null;
function openInfo(el) {
  bubble.textContent = el.dataset.event ? eventNames[el.dataset.event] : glossary[el.dataset.info]; bubble.style.display = 'block';
  const r = el.getBoundingClientRect(), w = bubble.offsetWidth, h = bubble.offsetHeight;
  const left = Math.min(Math.max(8, r.left + r.width / 2 - w / 2), innerWidth - w - 8);
  const top = r.bottom + 8 + h > innerHeight && r.top - 8 - h > 0 ? r.top - 8 - h : r.bottom + 8;
  bubble.style.left = left + 'px'; bubble.style.top = top + 'px';
}
function closeInfo() {
  bubble.style.display = 'none';
  if (pinned) { pinned.classList.remove('on'); pinned = null; }
}
document.querySelectorAll('.i,.ev').forEach(el => {
  el.addEventListener('pointerenter', () => { if (!pinned) openInfo(el); });
  el.addEventListener('pointerleave', () => { if (!pinned) bubble.style.display = 'none'; });
  el.addEventListener('focus', () => { if (!pinned) openInfo(el); });
  el.addEventListener('blur', () => { if (!pinned) bubble.style.display = 'none'; });
  el.addEventListener('click', e => {
    e.stopPropagation();
    const again = pinned === el;
    closeInfo();
    if (!again) { pinned = el; el.classList.add('on'); openInfo(el); }
  });
});
document.addEventListener('click', closeInfo);
document.addEventListener('keydown', e => { if (e.key === 'Escape') closeInfo(); });
addEventListener('scroll', closeInfo, true);
"""


def headline_boxes(head):
    """Three boxes at the top: the end of the analyzed period against its start."""
    if not head:
        return ""

    def box(label, about, value, sub, peak=None):
        return ('<div class="tile"><span class="label">%s%s</span><span class="value%s">%s</span>'
                '<span class="sub">%s</span>%s</div>' % (
                    esc(label), info(about), "" if value else " none", esc(value or "not known"), esc(sub),
                    '<span class="sub peak">%s</span>' % esc(peak) if peak else ""))

    def peak(part, key, unit):
        top = part.get("peak")
        if not top:
            return None
        return "Peak in between: %s, in the %d days from %s (%s %s)" % (
            times(top["x"]), head["stretch_days"], top["from"], fmt(top[key], 1), unit)

    def times(x):
        return None if x is None else "×%s" % (("%.1f" % x) if x < 10 else "%.0f" % x)

    def span(side):
        return "%s to %s" % (side["from"], side["to"])

    reason = head.get("reason") or "not enough history"
    team, person, quality = head.get("throughput"), head.get("per_person"), head.get("quality")
    boxes = []
    if team:
        boxes.append(box("Throughput, whole team", "throughput_team", times(team["x"]),
                         "%s features a month at the end, %s at the start"
                         % (fmt(team["end"]["features_per_month"], 1), fmt(team["start"]["features_per_month"], 1)),
                         peak(team, "features_per_month", "features a month")))
    else:
        boxes.append(box("Throughput, whole team", "throughput_team", None, reason))
    if person and person["x"] is not None:
        boxes.append(box("Throughput per person", "throughput_person", times(person["x"]),
                         "%s features a person a month at the end (%d people), %s at the start (%d)"
                         % (fmt(person["end"]["features_per_person_month"], 1), person["end"]["people"],
                            fmt(person["start"]["features_per_person_month"], 1), person["start"]["people"]),
                         peak(person, "features_per_person_month", "features a person a month")))
    else:
        boxes.append(box("Throughput per person", "throughput_person", None, reason))
    if quality:
        boxes.append(box("Quality: features that needed no fix", "quality_box", "%d%%" % round(quality["end"]["no_fix_share"] * 100),
                         "within %d days, for features merged %s; it was %d%% at the start"
                         % (quality["window_days"], span(quality["end"]), round(quality["start"]["no_fix_share"] * 100))))
    else:
        boxes.append(box("Quality: features that needed no fix", "quality_box", None,
                         "too few features have been watched long enough at both ends of the period"))
    note = ""
    if team:
        note = ("The end is %s, the start is %s. Quality is a lower bound on trouble: a fix counts against a feature "
                "only when it could be traced to it. Section 1 says what these numbers rest on. The (i) next to a label "
                "says how that number is calculated."
                % (span(team["end"]), span(team["start"])))
    return '<div class="tiles three">%s</div><p class="meta">%s</p>' % ("".join(boxes), esc(note))


def build(results):
    weeks = results["weekly"]
    timeline = Timeline(weeks)
    findings = results["findings"]
    repo = results["repo"]
    weights = results["weights"]
    windows = weights["fix_windows_days"]
    totals = results["totals"]
    provider = results.get("provider") or {}
    name = "%s/%s" % (provider["owner"], provider["name"]) if provider else os.path.basename(repo.get("repo", "repository"))

    # One numbered marker per group of events; events close together share a number.
    leads = [e for e in results["events"] if e.get("members")]
    for number, event in enumerate(leads, 1):
        event["n"] = number
    numbered = {e["group"]: e["n"] for e in leads}
    with_numbers = [e for e in leads if e.get("comparison") and not e["comparison"].get("reason")]
    visible = [e for e in with_numbers if e["comparison"]["visible"]]
    quiet = [e for e in leads if e not in visible]
    other = [e for e in results["events"] if not e.get("group")]

    partial = [w["partial"] for w in weeks]

    def percent(values):
        return [None if v is None else v * 100 for v in values]

    # Waiting is drawn in hours where pull requests are merged within days, in days otherwise.
    waits = [w["days_open"] for w in weeks if w.get("days_open") is not None]
    wait_unit, wait_scale = ("hours", 24.0) if waits and max(waits) < 3 else ("days", 1.0)

    def scaled(value):
        return None if value is None else value * wait_scale

    # Weeks with too few features for a percentage, between weeks that have one.
    shortest = [w["fix_rate"][str(windows[0])] for w in weeks]
    known = [i for i, v in enumerate(shortest) if v is not None]
    broken = bool(known) and any(v is None for v in shortest[known[0]:known[-1] + 1])

    charts = [
        chart(timeline, "Features and fixes", "merged per week", [
            ("features", "s1", [w["features"] for w in weeks], partial),
            ("fixes", "s2", [w["fixes"] for w in weeks], partial)], leads,
            note="A feature is a merged change classified as mostly a feature; changes linked to the same issue count once. "
                 "A fix is a change that is mostly a fix, a revert or a corrective rewrite. This is an approximation and need "
                 "not match what the company calls a feature. Hollow points are weeks the history covers only in part.",
            about="feature"),
        chart(timeline, "Net throughput", "features minus fixes, per week", [
            ("net", "s1", [w["net"] for w in weeks], partial)], leads,
            note="Below zero, the team merged more repairs than new features that week.", about="net"),
        chart(timeline, "Features that needed a fix", "percent of features merged in the four weeks up to each point", [
            ("within %d days" % window, "s%d" % (index + 1), percent([w["fix_rate"][str(window)] for w in weeks]), None)
            for index, window in enumerate(windows[:4])], leads, unit_format=lambda v: "%d%%" % round(v),
            note="A feature needed a fix when a later fix was judged, from its diff, to repair a fault that feature "
                 "introduced. A fix that only passes through a feature's lines does not count. Each line stops where the "
                 "features are too recent to have been watched for that long: they are not known to be clean, they are "
                 "not known yet." + (
                     " A line is broken where fewer than %d features were merged in those four weeks: too few "
                     "for a percentage." % weights["min_features_for_rate"] if broken else ""),
            about="needed_fix",
            empty="Not known yet: no four weeks here have at least %d features that were watched for %d days." % (
                weights["min_features_for_rate"], windows[0])),
    ] + ([] if not any(w["draft"] is not None for w in weeks) else [
        chart(timeline, "First-draft quality", "1.0 = merged without corrections; four weeks up to each point", [
            ("first draft", "s1", [w["draft"] for w in weeks], None)], leads, unit_format=lambda v: "%.2f" % v, top=1.0,
            note="From review comments that were followed by a change, weighted by how serious they were.",
            about="first_draft"),
    ]) + [
        chart(timeline, "Project size" if not repo.get("since") else "Growth since %s" % repo["since"],
              "lines of code, cumulative net of additions and removals", [
            ("lines", "s1", [w["project_lines"] for w in weeks], None)], leads),
        chart(timeline, "Change size", "median lines changed per merged change; four weeks up to each point", [
            ("lines", "s1", [w["median_size"] for w in weeks], None)], leads, about="median_size"),
    ] + ([] if not waits else [
        chart(timeline, "How long a pull request is open",
              "median %s, pull requests merged in the four weeks up to each point" % wait_unit, [
            ("to merge", "s1", [scaled(w.get("days_open")) for w in weeks], None),
            ("to first review", "s2", [scaled(w.get("days_to_review")) for w in weeks], None)], leads,
            unit_format=lambda v: ("%.1f" % v).rstrip("0").rstrip("."),
            note="From opening to merge, and from opening to the first review by a person other than the author. If "
                 "throughput does not rise when code gets cheaper to write, look here: the time may be going to "
                 "waiting, not writing.", about="days_open"),
    ])
    week_data = [{
        "week": w["week"], "x": round(timeline.points[i], 1),
        "rows": [["Features", fmt(w["features"])], ["Fixes", fmt(w["fixes"])], ["Net", fmt(w["net"])],
                 ["Changes", fmt(w["units"])]]
                + [["Needed a fix within %d days" % window, pct(w["fix_rate"][str(window)])] for window in windows]
                + [["First draft", fmt(w["draft"], 2)], ["Project lines", fmt(w["project_lines"])],
                   ["Median change size", fmt(w["median_size"], 0)],
                   ["Open until merge", duration(w.get("days_open"))], ["Until first review", duration(w.get("days_to_review"))]],
    } for i, w in enumerate(weeks)]

    def members_list(event):
        return "".join("<div><b>%s</b> %s</div>" % (esc(m["date"]), esc(m["title"])) for m in event["members"])

    event_names = {str(e["n"]): "\n".join("%s  %s" % (m["date"], m["title"]) for m in e["members"]) for e in leads}
    event_list = "".join('<li value="%d">%s</li>' % (e["n"], members_list(e)) for e in leads)
    other_list = table(["Date", "Event", "Why it has no comparison"],
                       [[e["date"], e["title"], e.get("reason") or ""] for e in other], 3) if other else ""

    rel = results.get("reliability") or {}
    curve = results.get("delay_curve")
    hero = '<div class="hero">%s</div>' % "".join(
        '<div class="tile"><span class="label">%s%s</span><span class="value">%s</span><span class="sub">%s</span></div>' % (
            esc(label), info(about), esc(value), esc(sub)) for label, about, value, sub in [
            ("Features merged", "feature", fmt(totals["features"]), "%s changes in all" % fmt(totals["units"])),
            ("Fixes merged", "fix", fmt(totals["fixes"]), "%s for every feature" % fmt(totals["fixes_per_feature"])),
            ("Fixes traced to the change they repair", "traced", fmt(rel.get("fixes_with_a_named_target", 0)),
             "%s repair older code, or the origin could not be told" % fmt(rel.get("fixes_of_older_or_unknown_code", 0))),
            ("Fixes that close a reported issue", "closes_issue", fmt(results.get("fixes_closing_an_issue", 0)),
             "the ones that reached someone who reported them"),
        ] + [("Features that needed a fix within %d days" % window, "needed_fix", pct(totals["fix_rate"][str(window)]["rate"]),
              "of %s features watched that long" % fmt(totals["fix_rate"][str(window)]["features"])) for window in windows])

    def share_or_dash(value):
        return "–" if value is None else "%d%%" % round(value * 100)

    reliability = (
        '<div class="reliability">'
        '<div><b>%s</b><span>analysis mode</span></div>'
        '<div><b>%s</b><span>of changes have no clear type (neutral)%s</span></div>'
        '<div><b>%s</b><span>of review comments have a severity%s</span></div>'
        '</div>') % (esc(findings["mode"]), share_or_dash(findings["unclear_units_share"]), info("unclear_share"),
                     share_or_dash(findings["comments_classified_share"]), info("comments_share"))

    def rates(row):
        density = row["density"][str(windows[min(1, len(windows) - 1)])]["value"]  # the 90-day one
        return [pct(row["fix_rate"][str(window)]["rate"]) if row["fix_rate"][str(window)]["rate"] is not None
                else "too few" for window in windows] + [fmt(density) if density is not None else "too few"]

    density_window = windows[min(1, len(windows) - 1)]
    rate_headers = ["Fix within %d days" % window for window in windows] + ["Fixes per 1000 lines per month"]

    def of(part, whole):
        return "%s of %s" % (fmt(part), fmt(whole)) + (" (%d%%)" % round(100 * part / whole) if whole else "")

    reliability_rows = []
    first = rel.get("first_pass_against_diff")
    if first:
        reliability_rows += [
            ["Changes read twice: first from the title and description (%s), then with the diff (%s)" % (
                rel["sources"].get("title", "first pass"), rel["sources"].get("diff", "second pass")), fmt(first["changes"])],
            ["Same type both times", "%d%%" % round(first["same_type"] * 100)],
            ["Called a fix from the title, still a fix after reading the diff", of(first["still_fix_after_diff"], first["called_fix"])],
            ["Sample the first pass was sure were not fixes, that turned out to be fixes", of(first["of_those_were_fixes"], first["sample_of_sure_non_fixes"])],
        ]
    second = rel.get("second_opinion")
    if second:
        reliability_rows += [
            ["Changes given to a second model with the same diff (%s)" % rel["sources"].get("audit", "second opinion"), fmt(second["changes"])],
            ["Same answer on fix or not a fix", "%d%%" % round(second["same_fix_or_not"] * 100)],
            ["Same type", "%d%%" % round(second["same_type"] * 100)],
            ["Fixes both called a fix, and named the same change as what it repairs", of(second["of_those_same_target"], second["fixes_both_agree_on"])],
        ]
    again = rel.get("same_model_again")
    if again:
        reliability_rows += [
            ["Changes given to the same model again, with exactly the same input", fmt(again["changes"])],
            ["Same answer on fix or not a fix, both times", "%d%%" % round(again["same_fix_or_not"] * 100)],
            ["Fixes it called a fix both times, and named the same change as what it repairs", of(again["of_those_same_target"], again["fixes_both_agree_on"])],
        ]
    reliability_panel = ('<div class="panel"><h3>How far the classification can be trusted</h3>%s<p class="meta">Nobody here is the '
                         'truth: these are rates of agreement between models. Where two readings of the same diff disagree, the '
                         'numbers built on them are uncertain by about that much.</p></div>' % table(["Check", "Result"], reliability_rows)
                         ) if reliability_rows else ""
    delay_panel = ""
    if curve:
        delay_panel = ('<div class="panel"><h3>How long a fix takes to arrive</h3><p>Half of the fixes arrived within %d days of the '
                       'feature they repair. %s</p>%s<p class="meta">Counted over features merged at least %d days ago, so that late '
                       'fixes are not missing; %d fixes. Read the fix-rate window that matches how this software ships: the '
                       'faster problems surface, the shorter the window that already tells the story.</p></div>') % (
            curve["median_days"],
            esc("; ".join("%d%% within %d days" % (round(p["share"] * 100), p["days"]) for p in curve["by_day"]) + "."),
            "", curve["horizon_days"], curve["fixes"])
    people_rows = [[p["person"] + ("" if p.get("is_person", True) else " (app account)"), p["units"], p["features"],
                    p["fixes"]] + rates(p) + [fmt(p["draft"], 2), fmt(p["repair_points"]), fmt(p["review_points"]),
                                              p["review_confirmed_later"], fmt(p["review_missed"])]
                   for p in results["people"]]

    def group_rows(rows):
        return [[r["group"], r["units"], r["features"]] + rates(r)
                + [fmt(r["draft"], 2) if r["draft"] is not None else "too few", fmt(r["median_size"], 0)] for r in rows]

    group_headers = ["Group", "Changes", "Features"] + rate_headers + ["First draft", "Median size"]

    def quiet_row(event):
        comparison = event.get("comparison") or {}
        label = "; ".join("%s %s" % (m["date"], m["title"]) for m in event["members"])
        if comparison.get("reason") or not comparison:
            return [Raw("%d. %s" % (event["n"], esc(label))), "–", "–", comparison.get("reason") or event.get("reason") or ""]
        window = comparison["fix_window"]
        return [Raw("%d. %s" % (event["n"], esc(label))), times(comparison["throughput_x"]), times(comparison.get("net_x")),
                "%s within %d days" % (rate_pair(comparison["before"], comparison["after"], window), window) if window
                else "not known yet"]

    questions = [
        "Is the number of people right? %d people have at least one change. Two accounts of one person are counted as two people; say which ones to merge." % totals["people"],
        "Are agents used in ways that leave no trace in commits or pull requests? If so, since when?",
        "Are there events the repository does not show: a process change, a new way of working, a tool that is configured elsewhere? Give a date and a name.",
        "How long does it take for a problem to surface here: how often do you release, and do users install on their own schedule? That decides which of the %s-day windows to read first." % "/".join(str(w) for w in windows),
    ]
    if any(e["certainty"] != "sure" for e in results["events"]):
        questions.append("Some events are marked uncertain. Confirm or reject them to get a comparison for them.")

    body = [
        "<h1>10x or not: %s</h1>" % esc(name),
        '<p class="lead">%s to %s · branch %s · generated %s</p>' % (
            esc(results["first"]), esc(results["last"]), esc(repo.get("branch")), esc(results["generated"])),
        '<p class="meta">People are not named in this report: each is shown as "Contributor A", "B" and so on, the one '
        'with the most changes first. App and agent accounts keep their names.</p>' if results.get("anonymized") else "",
        headline_boxes(results.get("headline")),
        "<h2>1. What was recognized, and what was not</h2>",
        '<div class="cols"><div class="panel"><h3>Recognized</h3><ul>%s</ul></div>'
        '<div class="panel"><h3>Not recognized or missing</h3><ul>%s</ul></div></div>' % (
            "".join("<li>%s</li>" % esc(x) for x in findings["found"]),
            "".join("<li>%s</li>" % esc(x) for x in findings["missing"])),
        '<div class="panel"><h3>How far to trust the numbers below</h3>%s'
        '<p class="meta">Everything unclear counts as neutral: it is neither a feature nor a fix. The numbers are therefore '
        'optimistic by as much as the unclear part hides repairs. Classification by a model is not exactly repeatable; a '
        'second run can move the numbers slightly.</p></div>' % reliability,
        reliability_panel,
        "<h2>2. The whole history in short</h2>", hero,
        '<p class="meta">The longer a feature is watched, the more often it turns out to have needed a fix. Problems found in '
        'production, after a release or after users install, arrive late; read the window that matches how this software ships.</p>',
        delay_panel,
        "<h2>3. Over time</h2>",
        '<p class="meta">Numbered lines are events; events within %d days of each other share a number, because their effects '
        'cannot be told apart. Hover a number for the event behind it; the list is below the charts. Hover a chart for the week\'s values.</p>' % weights["group_events_within_days"],
        "".join(charts),
        '<div class="panel"><h3>Events on the charts</h3><ol class="events">%s</ol>%s</div>' % (
            event_list, "<details><summary>%d other events</summary>%s</details>" % (len(other), other_list) if other else ""),
        "<details><summary>Weekly values as a table</summary>%s</details>" % table(
            ["Week of", "Changes", "Features", "Fixes", "Net"] + rate_headers + ["First draft", "Project lines", "Median size", "Open until merge", "Until first review"],
            [[w["week"] + (" *" if w["partial"] else ""), w["units"], w["features"], w["fixes"], w["net"]]
             + [pct(w["fix_rate"][str(window)]) for window in windows]
             + [fmt(w["draft"], 2), fmt(w["project_lines"]), fmt(w["median_size"], 0),
                duration(w.get("days_open")), duration(w.get("days_to_review"))] for w in weeks]),
        "<h2>4. Events after which something changed</h2>",
        '<p class="meta">Each compares the %d days after with the %d days before. A card is shown when throughput moved by at '
        'least %d%% or the share of features needing a fix moved by at least %d points. Throughput and quality are two '
        'numbers and stay two: whether the quality is worth the throughput is for the reader to decide.</p>' % (
            results["window_days"], results["window_days"], round(weights["visible_change"]["throughput"] * 100),
            round(weights["visible_change"]["fix_rate_points"] * 100)),
        "".join(event_card(e, windows) for e in visible) or '<p class="none">No event was followed by a visible change.</p>',
        ("<h3>Events with no visible change, or nothing to compare</h3>" + table(
            ["Event", "Throughput", "Net of fixes", "Features that needed a fix"], [quiet_row(e) for e in quiet]))
        if quiet else "",
        "<h2>5. Generations: what happened to each quarter's features</h2>",
        '<p class="meta">A window cannot show what arrives after it. Here every quarter\'s features are followed to today. '
        'The first columns are the share that needed a fix within that many days, counted over features watched that long. '
        '"To date" counts every fix so far, however late; a young quarter has simply had less time.</p>',
        table(["Merged in", "Features", "With agent trace"] + ["Fix within %d days" % w for w in windows] + ["To date", "First fix after day %d" % windows[-2]],
              [[c["quarter"], c["features"], share_or_dash(c["agent_share"])]
               + [pct(c["fix_rate"][str(w)]["rate"]) for w in windows]
               + [share_or_dash(c["to_date"]),
                  share_or_dash(sum(f["share"] for f in c["first_fix"] if f["until_day"] is None or f["until_day"] > windows[-2]))]
               for c in results.get("cohorts", [])]),
        "<h3>What the fixes of each quarter repair</h3>",
        '<p class="meta">For the fixes merged in each quarter: how many an agent wrote, how many close a reported issue, and, '
        'where the origin of the fault could be named, how old that code was and whether an agent had written it. A quarter '
        'full of fixes can be the cost of what was just built, or a team clearing old faults; the age of what is repaired '
        'tells the two apart.</p>',
        table(["Merged in", "Fixes", "Written with an agent", "Close a reported issue", "Origin named",
               "Median age of repaired code", "Repaired code older than 180 days", "Repaired code written with an agent"],
              [[t["quarter"], t["fixes"], of(t["written_with_agent"], t["fixes"]), of(t["close_a_reported_issue"], t["fixes"]),
                of(t["with_a_named_target"], t["fixes"]),
                "–" if t["target_median_age_days"] is None else "%d days" % round(t["target_median_age_days"]),
                of(t["targets_older_than_180_days"], t["targets"]) if t["targets"] else "–",
                of(t["targets_written_with_agent"], t["targets"]) if t["targets"] else "–"]
               for t in results.get("fix_targets", [])]),
        "<h2>6. What goes with needing a fix</h2>",
        '<p class="meta">Two ways to count, which pull in opposite directions. The share of features that needed a fix is '
        'higher for large changes, because there is more in them that can be wrong. Fixes per 1000 lines per month (over each '
        'feature\'s first %d days) is higher for small changes, because one fix weighs more against few lines. Neither alone '
        'says which size is better.</p>' % density_window,
        "<h3>Change size</h3>",
        '<p class="meta">S up to %d changed lines, M up to %d, L up to %d, XL above.</p>' % (
            weights["size_classes"]["S"], weights["size_classes"]["M"], weights["size_classes"]["L"]),
        table(group_headers, group_rows(results["by_size"])),
        "<h3>Agent trace</h3>", table(group_headers, group_rows(results["by_agent"])),
        "<h3>Model named in the trace</h3>", table(group_headers, group_rows(results["by_model"])),
        "<h2>7. People</h2>",
        '<p class="meta">Not a ranking. Each row is one identity over the whole history. Only identities with at least %d '
        'changes, or with review points, are listed. Repair points: earned by fixing others\' work. Review points: earned by '
        'comments that led to a change. Missed in review: approved something that later needed repair.</p>'
        % weights["min_units_person"],
        table(["Identity", "Changes", "Features", "Fixes"] + rate_headers
              + ["First draft", "Repair points", "Review points", "Confirmed later", "Missed in review"],
              people_rows) if people_rows else '<p class="none">Nobody has enough changes.</p>',
    ] + ([] if results.get("anonymized") else [
        "<h3>Changes that lost the most lines to repairs</h3>",
        '<p class="meta">For checking by hand: the changes with the lowest line-weighted outcome score.</p>',
        table(["Change", "By", "Merged", "Lines", "Replaced", "Outcome"],
              [[Raw('<a href="%s">%s</a>' % (esc(u["url"]), esc(u["what"]))) if u.get("url") else u["what"], u["author"],
                u["date"], u["size"], share_or_dash(u["replaced_share"]), fmt(u["outcome"], 3)] for u in results["worst"]], 3),
    ]) + [
        "<h2>8. Questions for you</h2>",
        '<div class="panel"><ul>%s</ul><p class="meta">Answer in the chat; the agent applies the answers and '
        'computes the report again.</p></div>' % "".join("<li>%s</li>" % esc(q) for q in questions),
        "<h2>9. Values used</h2>",
        '<p class="meta">Starting values, not measured ones. Change them in the weights file and run the scoring again.</p>',
        '<details><summary>Weights</summary><pre>%s</pre></details>' % esc(json.dumps(weights, indent=2)),
    ]
    return ('<!doctype html><html lang="en"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1"><title>10x or not: %s</title>'
            '<meta name="10x-or-not" content="%s"><style>%s</style></head><body><main>%s</main><div class="tip"></div><div class="bubble" role="tooltip"></div>'
            '<script type="application/json" id="months">%s</script>'
            '<script type="application/json" id="glossary">%s</script>'
            '<script type="application/json" id="events">%s</script><script>%s</script></body></html>') % (
        esc(name), esc(json.dumps({"repo": name, "first": results["first"], "last": results["last"],
                                   "generated": results["generated"], "anonymized": bool(results.get("anonymized"))})),
        CSS, "".join(body), json.dumps(week_data).replace("</", "<\\/"),
        json.dumps(GLOSSARY).replace("</", "<\\/"), json.dumps(event_names).replace("<", "\\u003c"), JS + INFO_JS)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--data", required=True)
    parser.add_argument("--out")
    parser.add_argument("--anonymize", action="store_true",
                        help="replace every person with a label; use this for any report that is shown to others")
    args = parser.parse_args(argv)
    path = os.path.join(args.data, "results.json")
    if not os.path.exists(path):
        print(json.dumps({"ok": False, "error": "no results.json; run score.py first"}))
        return 1
    with open(path, encoding="utf-8") as handle:
        results = json.load(handle)
    if args.anonymize:
        results = anonymize(results, args.data)
    out = args.out or os.path.join(args.data, "report.html")
    with open(out, "w", encoding="utf-8") as handle:
        handle.write(build(results))
    headline = []
    for event in results["events"]:
        comparison = event.get("comparison")
        if comparison and not comparison.get("reason"):
            headline.append({"from": event["date"], "events": [m["title"] for m in event.get("members", [])],
                             "visible_change": comparison["visible"], "in_one_sentence": comparison["sentence"],
                             "throughput_x": comparison["throughput_x"], "net_of_fixes_x": comparison.get("net_x"),
                             "notes": comparison["notes"]})
    totals = results["totals"]
    print(json.dumps({"ok": True, "report": out, "anonymized": bool(results.get("anonymized")), "headline": results.get("headline"),
                      "recognized": results["findings"]["found"],
                      "not_recognized_or_missing": results["findings"]["missing"],
                      "whole_history": {"features": totals["features"], "fixes": totals["fixes"],
                                        "features_that_needed_a_fix_within_days": totals["fix_rate"]},
                      "events_with_numbers": headline},
                     indent=1, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
