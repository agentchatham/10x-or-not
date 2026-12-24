#!/usr/bin/env python3
"""Write docs/index.html: the list of example reports published from this repository.

Usage: pages.py [--pages DIR]   (default: docs/, which GitHub Pages publishes)

Reads every other .html file in the folder and lists it with its repository, the
analyzed period and the date it was generated. Refuses a report that was not
written with `report.py --anonymize`: a published report must not name people.
"""

import argparse
import html
import json
import os
import re
import sys

META = re.compile(r'<meta name="10x-or-not" content="([^"]*)">')

PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>10x or not: example reports</title>
<style>
:root{color-scheme:light dark;--page:#f9f9f7;--ink:#0b0b0b;--ink2:#52514e;--grid:#e1e0d9}
@media (prefers-color-scheme:dark){:root{--page:#0d0d0d;--ink:#f0efec;--ink2:#c3c2b7;--grid:#2c2c2a}}
body{margin:0;background:var(--page);color:var(--ink);font:15px/1.5 system-ui,-apple-system,"Segoe UI",sans-serif}
main{max-width:760px;margin:0 auto;padding:32px 20px 80px}h1{font-size:28px;margin:0 0 4px}
p{color:var(--ink2);margin:6px 0 20px}a{color:inherit}table{border-collapse:collapse;width:100%%}
th,td{text-align:left;padding:8px 10px;border-bottom:1px solid var(--grid)}th{color:var(--ink2);font-size:13px}
</style></head><body><main><h1>10x or not: example reports</h1>
<p>Each report was made by <a href="https://github.com/agentchatham/10x-or-not">10x-or-not</a> from the public git
history of the repository it names. People are not named: they appear as "Contributor A", "B" and so on. The numbers
are an approximation with stated limits; section 1 of each report says what they rest on.</p>
<table><thead><tr><th>Repository</th><th>Analyzed period</th><th>Generated</th></tr></thead><tbody>
%s</tbody></table></main></body></html>
"""


def describe(path):
    """What a report says about itself, or None when the file is not a report."""
    with open(path, encoding="utf-8") as handle:
        found = META.search(handle.read())
    return json.loads(html.unescape(found.group(1))) if found else None


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--pages", default=os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "docs"))
    args = parser.parse_args(argv)
    reports, named, unknown = [], [], []
    for name in sorted(os.listdir(args.pages)):
        if not name.endswith(".html") or name == "index.html":
            continue
        about = describe(os.path.join(args.pages, name))
        if about is None:
            unknown.append(name)
        elif not about.get("anonymized"):
            named.append(name)
        else:
            reports.append((name, about))
    if named or unknown:
        print(json.dumps({"ok": False, "error": "write these again with report.py --anonymize; a published report must "
                                                "not name people", "names_people": named, "not_a_report": unknown}))
        return 1
    reports.sort(key=lambda item: item[1]["repo"].lower())
    rows = "".join('<tr><td><a href="%s">%s</a></td><td>%s to %s</td><td>%s</td></tr>\n' % (
        html.escape(name, quote=True), html.escape(about["repo"]), html.escape(about["first"]),
        html.escape(about["last"]), html.escape(about["generated"])) for name, about in reports)
    with open(os.path.join(args.pages, "index.html"), "w", encoding="utf-8") as handle:
        handle.write(PAGE % rows)
    print(json.dumps({"ok": True, "index": os.path.join(args.pages, "index.html"), "reports": [name for name, _ in reports]}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
