# Lead, Agents and Estimates

How `/project-meta budget` lets either Claude or Codex run the project, keeps agents across sessions, picks
models, and learns what work costs. Tool: `scripts/crew.py` (`-h` lists arguments).

## One lead at a time, on any host

State lives in `.harness/pool/`, not in a conversation, so any session can pick it up.

- `crew.py lead claude` or `lead codex` makes that host the lead and prints where things stand. Taking over
  from the other host needs `--why`. Then check any task shown as RUNNING before starting more.
- Only the lead hires, starts agents, accepts work and talks to the user. Workers cannot start agents.
- `crew.py brief` prints the same picture again, for example after the lead's context was compacted.

| Lead | Codex agents | Claude agents |
|---|---|---|
| Claude desktop app | `crew.py run` | `crew.py run`, or built-in subagents given `run --print-prompt` |
| Codex, or a terminal | `crew.py run` | `crew.py run` |

`crew.py run` for Claude uses the command line's own sign-in: the user runs `claude auth login` once.

## Keep the lead small

The lead settles scope and decisions, writes briefs, accepts work and talks to the user. Agents implement,
run long tests and edit docs. The lead edits only when writing a brief would take longer than making the change.

Every token brought into the lead is paid for again on each later call. Let agents read large files and report
what matters, read diffs for changes, and cap command output.

Start a new session at a natural break when `brief` or `done` advises it. Record decisions and briefs first.
In the new session, `crew.py lead <host>` prints where things stand. After an hour's pause the cache is gone
and the whole context is stored again, so a new session is cheaper than returning to a long one.

`brief` and `done` show spend by job: lead, build, scout, check. If the lead takes more than about 40%, hand over
more and start fresh sessions earlier. That figure is a starting target, not a measured optimum.

Check with scripts first. Use a model review once per risky change, on the diff only, and turn its findings into
checks. Lead spend is shown separately at API prices because the lead's work already contributes to task costs.

## Agents persist, sessions do not

`hire` gives an agent a name, a model, a role and a notes file in `.harness/pool/agents/`. `run` resumes its last
session, so it remembers the project. A long session rereads its whole history at every step, so after three
tasks `run` starts a new one that begins from the notes. Every report ends with notes for next time, which are
appended to that file (newest 40 lines kept). Prune the file when it goes stale.

Notes are passed on as hints, not rules. METR saw a rule against escalating to humans
[spread between agent teams](https://metr.org/blog/2026-12-22-anthropic-alignment-assessment/), so only the user
sets lasting rules: when an agent proposes one, ask. Reports also carry "Open points": what is unfinished, worked
around or unchecked. `run` prints them and warns when the section is missing. Settle them, or pass them to the user,
before `done`.

If a provider's safety filter stops a run, `run` keeps what the agent said so far. Do not reword the request to
get past it: give that part to another platform or check it yourself.

Hire by standing role, not per task, and give each a `--job`: `build` (implements), `scout` (reads large files and
sources, answers in a page) or `check` (reviews on another platform than the author). Two or three is usually enough.
To label an agent hired before, `retire` it and `hire` the same name again; its notes and task count stay, and its
first label also covers its earlier unlabelled runs. A later change of job applies from then on.
Runs are read-only unless `--write`; give writers their own folder with `--dir`. A git worktree keeps its data in
the main repo, and an agent's sandbox may not be able to read that: if git fails there, use a separate clone
(`git clone <repo> <folder>`) and bring the commit back with `git fetch <folder>`.

## Choosing a model

Judge two things separately, because difficulty barely predicts usage (Bai et al. below):

- **Difficulty** (`low`, `mid`, `high`) sets the lowest model tier allowed. High means unclear cause, design
  trade-offs, or a mistake that is costly and hard to notice.
- **Size** (`S`, `M`, `L`) predicts tokens. Look at the code before choosing; estimates made after a short look
  are better than ones made from the request alone.

`route <task> --size M --difficulty mid --apply` picks the lowest allowed tier and, within it, the model that
takes the smallest share of what its platform has left. If nothing fits, wait, cut scope or ask. Budget never
lowers the tier. For a reviewer, add `--avoid <author's platform>`. `--bulk` allows the smallest models, for
extracting and summarising only.

## How estimates learn

1. Start: published figures count as three runs. P80 is twice P50, about the spread seen between repeated runs
   of one task.
2. Each accepted task adds one real data point: exact tokens from `run`, otherwise derived from credits spent.
   Prices per token come from the user's own mix of cached and new input, shown by `crew.py usage`.
3. A model that fails at least twice, and at least half the time, at one difficulty is skipped there. Record the
   reason with `done --status fail --cause`: only `model` counts, so a bad brief does not blame the model.
4. `crew.py review` lists surprises. When a cause will recur, record it with `lesson_registry.py`; recorded
   lessons are shown to every new lead by `brief`. Refresh prices and benchmarks in
   [model-rates.json](model-rates.json) when models change.

## Published evidence

Read 2026-12-27.

- [Artificial Analysis coding agents](https://artificialanalysis.ai/agents/coding-agents/claude-code), index
  v2.1 at **max** effort: Claude Code with Opus 5.6 scores 60 at $10.92 and 1.1 h per task;
  [Codex with GPT-6.3 Astra](https://artificialanalysis.ai/agents/coding-agents/codex) scores 55 at $6.20 and
  23 min. Our default is medium effort, so these are upper references, not estimates.
- [Bai et al.](https://arxiv.org/abs/2604.22750): the costliest run of a task typically uses twice the tokens of
  the cheapest; most tokens are input; human difficulty ratings align only weakly with usage.
- No figures were found for Sonnet 5.6, Haiku 5.5 or GPT-6.2 Sol. Their estimates rest on price and our own runs.
