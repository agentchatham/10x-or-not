#!/usr/bin/env python3
"""Fetch merged pull requests, reviews and comments from GitHub into the database.

Usage: collect_github.py --data DIR --owner OWNER --name NAME

Run before collect_git.py. Safe to run again: it replaces what it fetched.
"""

import argparse
import datetime
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from common import is_agent, is_service, open_db, set_meta  # noqa: E402
from preflight import github_graphql  # noqa: E402

PAGE = 25

QUERY = """
query($owner:String!,$name:String!%s){
 repository(owner:$owner,name:$name){
  pullRequests(states:MERGED, first:%d%s, orderBy:{field:CREATED_AT,direction:%s}){
   pageInfo{hasNextPage endCursor}
   nodes{
    number title body url createdAt mergedAt baseRefName
    author{login __typename}
    mergeCommit{oid}
    labels(first:20){nodes{name}}
    closingIssuesReferences(first:10){nodes{number}}
    commits(first:100){totalCount nodes{commit{oid committedDate}}}
    reviews(first:50){totalCount nodes{author{login __typename} state submittedAt body}}
    reviewThreads(first:50){totalCount nodes{path line originalLine
      comments(first:10){nodes{author{login __typename} createdAt body}}}}
    comments(first:30){totalCount nodes{author{login __typename} createdAt body}}
   }}}}
"""


def who(node):
    author = (node or {}).get("author") or {}
    login = author.get("login") or "ghost"
    bot = author.get("__typename") == "Bot" or login.endswith("[bot]") or is_service(login)
    return login, 1 if bot else 0


def fetch_page(owner, name, cursor, newest_first=False):
    query = QUERY % (",$cursor:String" if cursor else "", PAGE, ", after:$cursor" if cursor else "",
                     "DESC" if newest_first else "ASC")
    variables = {"owner": owner, "name": name}
    if cursor:
        variables["cursor"] = cursor
    for attempt in range(4):
        data, _, error = github_graphql(query, variables)
        if data and data.get("repository"):
            return data["repository"]["pullRequests"], None
        time.sleep(2 * (attempt + 1))
    return None, error or "no data"


def store(db, pr, truncated):
    author, author_bot = who(pr)
    cursor = db.execute(
        "INSERT INTO units(kind, number, title, body, url, login, author, author_is_bot, created_at,"
        " merged_at, base, issues, labels) VALUES ('pr',?,?,?,?,?,?,?,?,?,?,?,?)",
        (pr["number"], pr["title"], pr["body"] or "", pr["url"], author, author, author_bot,
         pr["createdAt"], pr["mergedAt"], pr["baseRefName"],
         json.dumps([n["number"] for n in pr["closingIssuesReferences"]["nodes"]]),
         json.dumps([n["name"] for n in pr["labels"]["nodes"]])),
    )
    unit = cursor.lastrowid
    merge_sha = (pr.get("mergeCommit") or {}).get("oid")
    db.execute("INSERT INTO pr_commits(unit_id, sha, date) VALUES (?,?,?)", (unit, merge_sha, "merge"))

    commit_dates = []
    for node in pr["commits"]["nodes"]:
        commit = node["commit"]
        commit_dates.append(commit["committedDate"])
        db.execute("INSERT INTO pr_commits(unit_id, sha, date) VALUES (?,?,?)",
                   (unit, commit["oid"], commit["committedDate"]))
    db.execute("INSERT INTO pr_commits(unit_id, sha, date) VALUES (?,?,?)",
               (unit, None, "count:%d" % pr["commits"]["totalCount"]))

    def followed(created_at):
        # A change was pushed after the comment and before the merge.
        return 1 if any(created_at < d <= pr["mergedAt"] for d in commit_dates) else 0

    def add_comment(node, kind, path=None, line=None):
        body = (node.get("body") or "").strip()
        if not body:
            return
        login, bot = who(node)
        created = node.get("createdAt") or node.get("submittedAt")
        if not created:
            return
        db.execute(
            "INSERT INTO comments(unit_id, author, is_bot, created_at, path, line, body, kind,"
            " followed_by_commit) VALUES (?,?,?,?,?,?,?,?,?)",
            (unit, login, bot, created, path, line, body, kind, followed(created)))

    for review in pr["reviews"]["nodes"]:
        login, bot = who(review)
        db.execute("INSERT INTO reviews(unit_id, author, is_bot, state, submitted_at) VALUES (?,?,?,?,?)",
                   (unit, login, bot, review["state"], review["submittedAt"]))
        add_comment(review, "review")
    for thread in pr["reviewThreads"]["nodes"]:
        for node in thread["comments"]["nodes"]:
            add_comment(node, "inline", thread["path"], thread["line"] or thread["originalLine"])
    for node in pr["comments"]["nodes"]:
        add_comment(node, "conversation")

    for key, limit in (("commits", 100), ("reviews", 50), ("reviewThreads", 50), ("comments", 30)):
        if pr[key]["totalCount"] > limit:
            truncated[key] = truncated.get(key, 0) + 1


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--data", required=True)
    parser.add_argument("--owner", required=True)
    parser.add_argument("--name", required=True)
    parser.add_argument("--since", help="YYYY-MM-DD: only pull requests merged on or after this day")
    args = parser.parse_args(argv)
    # A pull request merged in the period may have been opened well before it.
    opened_after = None
    if args.since:
        opened_after = (datetime.date.fromisoformat(args.since) - datetime.timedelta(days=180)).isoformat()

    db = open_db(args.data)
    # Pull requests get new ids below, so everything that was said about the old ones goes:
    # their types, what each fix was said to repair, the earlier readings and the samples.
    for table in ("reviews", "comments", "pr_commits", "comment_class", "repairs", "class_history"):
        db.execute("DELETE FROM %s" % table)
    db.execute("DELETE FROM meta WHERE key IN ('missed_fix_sample', 'cause_decided_without_diff')")
    db.execute("DELETE FROM unit_class WHERE unit_id IN (SELECT id FROM units WHERE kind='pr')")
    db.execute("DELETE FROM units WHERE kind='pr'")

    cursor, fetched, truncated = None, 0, {}
    while True:
        page, error = fetch_page(args.owner, args.name, cursor, newest_first=bool(args.since))
        if page is None:
            db.rollback()
            print(json.dumps({"ok": False, "error": "GitHub request failed: %s" % error, "fetched": fetched}))
            return 1
        for pr in page["nodes"]:
            if args.since and pr["mergedAt"][:10] < args.since:
                continue
            store(db, pr, truncated)
            fetched += 1
        print("fetched %d pull requests" % fetched, file=sys.stderr)
        if not page["pageInfo"]["hasNextPage"]:
            break
        if opened_after and page["nodes"] and all(pr["createdAt"][:10] < opened_after for pr in page["nodes"]):
            break
        cursor = page["pageInfo"]["endCursor"]

    set_meta(db, "provider", {"provider": "github", "owner": args.owner, "name": args.name,
                              "pull_requests": fetched, "truncated": truncated, "since": args.since})
    db.commit()
    print(json.dumps({"ok": True, "pull_requests": fetched, "truncated": truncated,
                      "comments": db.execute("SELECT COUNT(*) FROM comments").fetchone()[0],
                      "reviews": db.execute("SELECT COUNT(*) FROM reviews").fetchone()[0]}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
