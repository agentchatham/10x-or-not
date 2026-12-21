#!/usr/bin/env python3
"""Say that several accounts are one person.

Usage:
  identities.py list  --data DIR
  identities.py merge --data DIR KEEP OTHER [OTHER ...]
  identities.py clear --data DIR

Run score.py again afterwards. Nothing is rewritten in the collected data; the
mapping is applied when scores are computed.
"""

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from common import get_meta, open_db, set_meta  # noqa: E402


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("list", "clear"):
        sub.add_parser(name).add_argument("--data", required=True)
    p = sub.add_parser("merge")
    p.add_argument("--data", required=True)
    p.add_argument("keep")
    p.add_argument("others", nargs="+")
    args = parser.parse_args(argv)

    db = open_db(args.data)
    aliases = get_meta(db, "aliases", {})
    if args.command == "merge":
        known = {r[0] for r in db.execute(
            "SELECT author FROM units UNION SELECT login FROM units UNION SELECT author FROM comments"
            " UNION SELECT author FROM reviews")}
        unknown = [n for n in [args.keep] + args.others if n not in known]
        if unknown:
            print(json.dumps({"ok": False, "error": "no such identity: %s" % ", ".join(unknown)}))
            return 1
        # Changing which of two merged names is kept: the kept one stands for itself again.
        if aliases.get(args.keep) in args.others:
            del aliases[args.keep]
        for other in args.others:
            if other != args.keep:
                aliases[other] = args.keep
        # Follow chains, so merging A into B after B into C lands on C.
        for name in list(aliases):
            target, seen = aliases[name], {name}
            while target in aliases and target not in seen:
                seen.add(target)
                target = aliases[target]
            aliases[name] = target
        set_meta(db, "aliases", aliases)
    elif args.command == "clear":
        aliases = {}
        set_meta(db, "aliases", aliases)
    db.commit()
    people = [r[0] for r in db.execute(
        "SELECT author FROM units WHERE landed=1 AND author IS NOT NULL GROUP BY 1 ORDER BY COUNT(*) DESC")]
    print(json.dumps({"ok": True, "merged": aliases, "identities": people}, indent=1, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
