# 10x-or-not

Everyone says agentic development made them 10x or 20x faster. Almost nobody
measures it. This measures it, from the one source that has the whole history:
your git repository.

You give your coding agent one repository. It gives you back an HTML report
with two numbers for every event that changed how the team works (AI arrived,
the model changed, a skill or tool was added, a person joined or left):

- **throughput**: how much more was shipped after the event
- **quality**: how much of what was shipped had to be fixed, rewritten or reverted

The report opens with three boxes for the whole analyzed period: throughput of
the team at the end against the start, the same per person, and the share of
features that needed no fix. Everything below them says what those numbers
rest on.

Events that fall within three weeks of each other are compared once, as a
group, because their effects cannot be told apart.

The two numbers are never merged into one. Whether the quality you got is worth
the throughput you gained is your call.

## Examples

Reports for a few public repositories, as the tool wrote them:
https://agentchatham.github.io/10x-or-not/

People are not named in them. A published report is written with
`report.py --anonymize`, which shows each person as "Contributor A", "B", ...

## Requirements

- **git**
- **Python 3.9 or newer.** It must be installed; the tools use only the standard
  library, so there is nothing to `pip install`.
  - Linux: usually already there. Otherwise `sudo apt install python3` (or your
    distribution's equivalent).
  - macOS: `xcode-select --install` (also installs git), or `brew install python`.
  - Windows: `winget install Python.Python.3.12`
- **A coding agent** with a shell: Claude Code, Codex, Cursor, Gemini CLI or any
  other. Nothing here depends on one agent. An agent that can start sub-agents
  on a cheaper model will spend less; one that cannot does the same work itself.
- Optional, for pull requests, review comments and approvals: the `gh` CLI,
  logged in, or a `GH_TOKEN` / `GITHUB_TOKEN` environment variable. Without it
  the analysis still runs on git history alone, with fewer scores, and says so.

## Use

Copy this into your agent:

```text
Clone https://github.com/agentchatham/10x-or-not into ~/.10x-or-not/tool
(or run `git pull` there if it already exists). Read AGENT.md in that
directory and follow it exactly. Start by asking me which repository to analyze.
```

The agent asks for the repository (a link or a local path). That is all it
needs. It runs the analysis without further questions, tells you what it found
and what it could not determine, and only then shows numbers. Its questions
(is the number of people right, are there events the repository does not show)
come at the end, with the report.

## What it measures

The unit is the pull request, not the commit: commits inside one pull request
never count against each other. For every merged pull request:

- **First-draft quality**: how many corrections it needed before merge, from
  review comments that were followed by a change, weighted by how serious they
  were.
- **Did it need a fix**: blame finds, for every later change, the pull requests
  whose lines it replaced. Touching a pull request's lines is not the same as
  repairing it, so a strong model reads every possible fix and names the
  earlier change whose fault it corrects, or none. It reads the diff, cut to
  fit; where the first pass is already sure of a fix, it decides only what the
  fix repairs, from the description and the blame candidates. The headline
  quality number is the share of features that had a fix traced to them within
  30, 90, 180 and 365 days. A feature that has not been watched for the whole window
  is counted as not known yet, never as clean. The report also shows how long
  fixes take to arrive, and fixes per 1000 lines per month, which is comparable
  across sizes and ages.
- **Generations**: a window cannot show what arrives after it, so each
  quarter's features are also followed to today, with the share whose first
  fix came late. Next to it, for the fixes of each quarter: who wrote them,
  how many close a reported issue, and how old the code they repair was. That
  tells a quarter that is paying for what it just built from one that is
  clearing old faults.
- **Outcome score**: the same links weighted by how much of the pull request
  was replaced and by what (a revert costs more than a fix). Kept as a
  secondary number: most fixes touch a small share of lines, so it moves little.
- **Throughput**: features per week and per person, and net of fixes (features
  minus fixes), so that a jump made of repairs does not look like output.

Whoever repairs something earns points, and so does a reviewer whose comment led
to a change. Where the tool is not sure (a change of unclear type, an uncertain
event) it says so and counts that part as neutral.

Events are found in the repository itself: the first agent trace, a change of
the model named in commit trailers, agent instructions and skills being added,
people joining and leaving, app accounts starting to open pull requests. Agents
are recognized only by explicit traces, never guessed from style.

## How it works

| Step | Tool | Who |
|---|---|---|
| Check the repository | `tools/preflight.py` | script |
| Pull requests, reviews, comments | `tools/collect_github.py` | script |
| Commits, units, whose lines each change replaced | `tools/collect_git.py` | script |
| Events | `tools/events.py` | script, reviewed by the agent |
| First pass: type of each change, severity of each comment | `tools/classify.py export`, `CLASSIFY.md` | cheaper sub-agents |
| Second pass: what is a fix, and what each fix repairs, from the diff | `tools/classify.py deep`, `CLASSIFY.md` | the strongest model |
| Second opinion on a sample, to measure agreement | `tools/classify.py deep --audit` | a different model |
| The same sample again, to measure how much one model's answers move | `tools/classify.py deep --repeat` | the same model |
| Scores | `tools/score.py`, `config/weights.json` | script |
| Report | `tools/report.py` | script |

Everything mechanical is a script, so it gives the same result every time and
costs no tokens. The model is used only where judgment is needed. Working data
lives in `~/.10x-or-not/`; nothing is written into the analyzed repository.

## What it costs

The scripts cost nothing. Classification costs tokens, and the second pass is
most of it: its size follows the number of fixes in the history, not the number
of changes. On two public repositories with about 7,000 changes each, it read
2,300 and 4,300 diffs. Before the savings that are now built in (a shorter
diff, and no diff where the first pass is sure), that was about 8 and 13
million fresh input tokens on the strong model, several times that in cached
re-reads, and about 1 million output tokens.

The tool prints an estimate before each pass and the agent tells you the
number before the expensive one. On a large history, limit the period: the
collectors take `--since YYYY-MM-DD`, and the agent offers it.

## What leaves your machine

The scripts send nothing anywhere. They read git locally and, for pull
requests, GitHub through your own `gh` login or token. What your agent reads to
classify (titles, descriptions, review comments, excerpts of diffs) goes to
whichever model provider your agent uses, like everything else it reads.

The weights in `config/weights.json` are starting values, not measured ones.
Change them and run `score.py` and `report.py` again: that takes seconds and
repeats nothing else.

## Limits

- Pull requests are read from GitHub only. GitLab and Azure DevOps repositories
  are analyzed from git history alone for now.
- A new account is a new person until you say otherwise. Pull requests opened
  by an app account belong to that account and to no person.
- Classification by a model is not exactly repeatable. Measured on one
  repository: the same model given the same 48 changes twice gave the same
  answer on "fix or not" for 94%, and named the same cause for 30 of the 35
  fixes. The report shows these rates for your run. They are agreement between
  models; nobody has checked the labels against a person's judgment.
- **Most fixes cannot be traced to the change that caused them.** On the two
  large repositories above, 66% and 71% of fixes repaired code older than the
  analyzed period, or the model could not tell which change introduced the
  fault. Those fixes count against nobody, so the share of features that
  needed a fix is a lower bound.
- Review comments by app accounts (AI reviewers) are not scored. An AI
  reviewer is treated as part of the tooling: its arrival is an event.
- An agent used without a trace (autocomplete, a chat window) is invisible, and
  that work is attributed to the person.
  "No agent trace" does not mean "written without AI".
- Code nobody uses is never repaired and looks perfect.
- Events that fall close together cannot be told apart. The report lists the
  overlaps; it does not resolve them.
- Used to grade people, the scores will be gamed: repairs will be labelled as
  refactors. It is built to watch a team change over time, not to rank it.

## Status

Early. It has been run end to end with Claude Code on Linux, on four
repositories (two small, two with about 7,000 changes). The instructions are
written for any agent, but no other agent has run them yet. The tests run on
Linux, macOS and Windows; a full analysis has not been run on macOS or Windows.
The weights are starting values and have not been calibrated.

## Development

```sh
python3 -m unittest discover -s tests
```

Standard library only, Python 3.9 or newer. No dependencies to install.

## License

MIT. See [LICENSE](LICENSE).
