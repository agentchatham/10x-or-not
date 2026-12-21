"""Shared helpers: running commands, the working database, paths, configuration.

Standard library only.
"""

import json
import os
import re
import sqlite3
import subprocess

TOOL_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_WORKDIR = os.path.join(os.path.expanduser("~"), ".10x-or-not")
DEFAULT_WEIGHTS = os.path.join(TOOL_DIR, "config", "weights.json")

# Explicit traces only: a co-author trailer or account naming a known agent.
# Names that are also people's names (Devin, Jules, Amp) only count in the form the
# agent itself signs with.
AGENT_NAMES = (
    r"claude", r"copilot", r"cursor ?agent", r"cursoragent", r"codex", r"devin[- ]ai", r"aider",
    r"gemini", r"openhands", r"windsurf", r"ampcode", r"google-labs-jules", r"sweep ?ai", r"cline",
    r"chatgpt", r"opencode",
)
AGENT_RE = re.compile(r"\b(" + "|".join(AGENT_NAMES) + r")\b", re.IGNORECASE)

# Automation that is neither a person nor a coding agent.
SERVICE_RE = re.compile(
    r"dependabot|renovate|github-actions|greenkeeper|snyk|mergify|semantic-release|pre-commit-ci"
    r"|cloudflare-workers|cloudflare-pages|codspeed|netlify|vercel|codecov|sonarcloud|sonarqube|coveralls|linear\b|socket-security|changeset-bot"
    r"|(^|[-_ ])(ro)?bot$|ci-bot",
    re.IGNORECASE,
)

# Files whose lines say nothing about anyone's work.
EXCLUDED_PATH_RE = re.compile(
    r"(^|/)(node_modules|vendor|dist|build|third_party|\.yarn|__snapshots__)/"
    r"|(^|/)(priv/static|static/assets|public/assets|public/build)/"
    r"|(^|/)(package-lock\.json|yarn\.lock|pnpm-lock\.yaml|Cargo\.lock|mix\.lock|go\.sum"
    r"|poetry\.lock|uv\.lock|Gemfile\.lock|composer\.lock|Pipfile\.lock|flake\.lock)$"
    r"|\.(min\.js|min\.css|map|snap|lock|pb\.go|svg|png|jpe?g|gif|ico|pdf|woff2?|ttf|eot|zip|gz)$"
    r"|_pb2\.py$",
    re.IGNORECASE,
)


def run(args, cwd=None, timeout=600):
    """Run a command. Returns (exit code, stdout, stderr); never raises."""
    try:
        proc = subprocess.run(
            args, cwd=cwd, capture_output=True, text=True, timeout=timeout,
            encoding="utf-8", errors="replace",
        )
        return proc.returncode, proc.stdout.strip("\n"), proc.stderr.strip()
    except FileNotFoundError:
        return 127, "", "%s: not found" % args[0]
    except subprocess.TimeoutExpired:
        return 124, "", "%s: timed out after %ss" % (args[0], timeout)


def is_agent(name):
    return bool(AGENT_RE.search(name or ""))


def is_service(name):
    return bool(SERVICE_RE.search(name or ""))


def is_excluded_path(path):
    return bool(EXCLUDED_PATH_RE.search(path or ""))


def model_name(trailer):
    """'Claude Opus 4.6 (1M context) <x@y>' -> 'Claude Opus 4.6'."""
    name = re.sub(r"\s*<[^>]*>\s*$", "", trailer or "").strip()
    name = re.sub(r"\s*\([^)]*\)\s*$", "", name).strip()
    # One agent signs in more than one way; keep one name for it.
    if re.search(r"devin[- ]ai", name, re.IGNORECASE):
        return "Devin"
    return re.sub(r"\[bot\]$", "", name)


SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);

-- One unit of work: a pull request, or what stands in for one when there is none.
CREATE TABLE IF NOT EXISTS units (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL,              -- pr | merge | direct
    number INTEGER,                  -- pull request number
    title TEXT, body TEXT, url TEXT,
    login TEXT,                      -- account that opened the pull request
    author TEXT,                     -- identity the scores are attributed to
    author_is_bot INTEGER DEFAULT 0,
    created_at TEXT, merged_at TEXT,
    base TEXT,
    issues TEXT,                     -- JSON list of linked issue numbers
    labels TEXT,                     -- JSON list
    landed INTEGER DEFAULT 0,        -- 1 when its commits are in the analyzed history
    added INTEGER DEFAULT 0,         -- lines added by its commits
    deleted INTEGER DEFAULT 0,
    self_replaced INTEGER DEFAULT 0, -- of its own lines, replaced before it was done
    files INTEGER DEFAULT 0,
    agents TEXT,                     -- JSON {model name: commits}; empty when no explicit trace
    key TEXT                         -- for units without a pull request: their first commit
);
CREATE UNIQUE INDEX IF NOT EXISTS units_number ON units(number) WHERE number IS NOT NULL;

CREATE TABLE IF NOT EXISTS commits (
    sha TEXT PRIMARY KEY,
    parents TEXT, author_name TEXT, author_email TEXT, date TEXT,
    subject TEXT, agents TEXT,       -- JSON list of agent names traced on this commit
    unit_id INTEGER,
    added INTEGER DEFAULT 0, deleted INTEGER DEFAULT 0,
    files TEXT,                      -- JSON {path: [added, deleted]}
    scanned INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS commits_unit ON commits(unit_id);

-- Lines of one commit that replaced or removed lines introduced by another commit.
CREATE TABLE IF NOT EXISTS replaced (
    src_sha TEXT NOT NULL, dst_sha TEXT NOT NULL, path TEXT NOT NULL, lines INTEGER NOT NULL,
    PRIMARY KEY (src_sha, dst_sha, path)
);

-- The same, rolled up to units. src replaced lines of dst.
CREATE TABLE IF NOT EXISTS edges (
    src INTEGER NOT NULL, dst INTEGER NOT NULL, path TEXT NOT NULL, lines INTEGER NOT NULL,
    PRIMARY KEY (src, dst, path)
);

CREATE TABLE IF NOT EXISTS reviews (
    unit_id INTEGER NOT NULL, author TEXT, is_bot INTEGER DEFAULT 0, state TEXT, submitted_at TEXT
);
CREATE TABLE IF NOT EXISTS comments (
    id INTEGER PRIMARY KEY,
    unit_id INTEGER NOT NULL, author TEXT, is_bot INTEGER DEFAULT 0,
    created_at TEXT, path TEXT, line INTEGER, body TEXT,
    kind TEXT,                       -- inline | review | conversation
    followed_by_commit INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS pr_commits (unit_id INTEGER NOT NULL, sha TEXT, date TEXT);

CREATE TABLE IF NOT EXISTS unit_class (
    unit_id INTEGER PRIMARY KEY,
    parts TEXT NOT NULL,             -- JSON {type: share}
    confidence REAL NOT NULL, summary TEXT, source TEXT,
    depth TEXT DEFAULT 'title'       -- title: from title, description, file list; diff: the diff was read
);
-- What a fix repairs, as judged by a model that read the diff. src repairs dst.
CREATE TABLE IF NOT EXISTS repairs (
    src INTEGER NOT NULL, dst INTEGER NOT NULL, confidence REAL NOT NULL, source TEXT,
    PRIMARY KEY (src, dst)
);
-- Every classification ever imported, to measure how far two passes agree.
CREATE TABLE IF NOT EXISTS class_history (
    unit_id INTEGER NOT NULL, parts TEXT NOT NULL, confidence REAL NOT NULL, source TEXT,
    depth TEXT NOT NULL,             -- title | diff | audit
    repairs TEXT                     -- JSON list of unit ids, for diff and audit
);
CREATE TABLE IF NOT EXISTS comment_class (
    comment_id INTEGER PRIMARY KEY, severity TEXT NOT NULL, confidence REAL NOT NULL, source TEXT
);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY,
    date TEXT NOT NULL, type TEXT NOT NULL, title TEXT NOT NULL,
    subject TEXT,                    -- the person, model or file the event is about
    certainty TEXT NOT NULL DEFAULT 'sure',     -- sure | unsure
    importance TEXT NOT NULL DEFAULT 'minor',   -- major | minor
    evidence TEXT, source TEXT NOT NULL DEFAULT 'auto'  -- auto | agent | user
);
"""

UNIT_TYPES = (
    "feature", "fix", "corrective_rewrite", "evolutive_refactor", "revert", "chore", "unclear",
)
SEVERITIES = ("question", "nit", "bug", "design")


def data_dir(workdir, slug):
    path = os.path.join(workdir, "data", slug)
    os.makedirs(path, exist_ok=True)
    return path


_OPEN = []


def close_all():
    """Close every database this process opened. Windows cannot delete a file that is still open."""
    while _OPEN:
        try:
            _OPEN.pop().close()
        except sqlite3.Error:
            pass


def open_db(data):
    os.makedirs(data, exist_ok=True)
    db = sqlite3.connect(os.path.join(data, "10x.db"), timeout=60)
    _OPEN.append(db)
    db.row_factory = sqlite3.Row
    db.executescript(SCHEMA)
    for statement in ("ALTER TABLE units ADD COLUMN key TEXT",
                      "ALTER TABLE unit_class ADD COLUMN depth TEXT DEFAULT 'title'"):
        try:
            db.execute(statement)   # databases from before the column existed
        except sqlite3.OperationalError:
            pass
    return db


def get_meta(db, key, default=None):
    row = db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return json.loads(row["value"]) if row else default


def set_meta(db, key, value):
    db.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", (key, json.dumps(value)))


def load_weights(path=None):
    with open(path or DEFAULT_WEIGHTS, encoding="utf-8") as handle:
        return json.load(handle)


def slugify(text):
    return re.sub(r"[^\w.-]+", "_", text).strip("_")


def day(iso):
    """Any ISO timestamp -> 'YYYY-MM-DD' in UTC."""
    import datetime
    stamp = datetime.datetime.fromisoformat(iso.replace("Z", "+00:00"))
    if stamp.tzinfo is not None:
        stamp = stamp.astimezone(datetime.timezone.utc)
    return stamp.strftime("%Y-%m-%d")


def parse_day(text):
    import datetime
    return datetime.date.fromisoformat(text[:10])
