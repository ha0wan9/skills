# Credit Pool

Units and platform facts behind `/project-meta budget`. Checked 2026-12-27. Plans change often: when
this page and a live reading disagree, trust the reading.

## Units

- **1 credit = 1% of one platform's 5-hour window**, the one number every platform exposes.
- **An N-hour budget = 20 × N credits per platform and at most N hours of wall clock.** Both are caps.
- Credits are **not interchangeable across platforms**. `calibrate` estimates what a window is worth at
  API prices. That compares size, not capability, and is not what the user pays.
- A weekly cap sits above the 5-hour window. Where the ratio is known, `available` is the smaller of the two.
- When tasks overlap on one platform, what was burned is split by how long each ran, and marked approximate.
- Once a route is adopted, only work on it and on the nodes it grew from counts as done.
- Percentages are whole numbers and may lag, so do not judge a task under about 2 credits on its own.

## Reading each platform

| Platform | How | Notes |
|---|---|---|
| Claude | In the desktop app call `get_usage`, then `read --claude 5h%,weekly%,5h_reset,weekly_reset`; in a terminal, `/usage` | Claude chat and Claude Code share the limits |
| Codex | `read` parses the latest `rate_limits` in `~/.codex/sessions` | As fresh as the last Codex run; `/status` shows it live |
| Antigravity | `read` runs `agy -p /usage --output-format json` and takes the Gemini buckets | Format taken from alethe's source; not yet run against a real account here |

Antigravity's Free and AI Plus plans have only a weekly limit, so this 5-hour unit does not apply to them.

## Dispatching

- **Claude**: this session, a subagent, or a new session.
- **Codex**: `codex exec` when the CLI exists. With only the desktop app, write the brief to
  `.harness/pool/briefs/<task>.md` and ask the user to have Codex run it.
- **Antigravity**: the `agy` CLI (see `agy --help`), or a brief file.

Give absolute paths to the repo and to `credit_pool.py`; the other agent may not have this skill.

## Routing by cost

Tier policy stays in [multi-agent-protocols](multi-agent-protocols.md). This table only adds price, and the
ledger overrides it once it holds a few comparable tasks.

| Work | Start with | Why |
|---|---|---|
| Planning, trade-offs, synthesis | Claude Opus | Thinking once is cheaper than rework |
| Well-scoped implementation | Claude Sonnet or GPT Sol | 1/2 the price of Opus; 1/4 of Astra |
| Stuck, hard problems only | GPT Astra | 4× Sol; it can empty a Plus window quickly |
| Acceptance | A platform other than the author's | Same-model reviewers share blind spots |

The largest saving is short context: every step of a long session rereads its history. Use one session per
task, and hand over through the brief and the ledger rather than a pasted transcript.

## Prior art

Surveyed 2026-12-27. Borrowed: forecasting at each boundary
([budget-pilot](https://github.com/aryand1/budget-pilot)), a stop line before starting work and the
Antigravity format ([alethe](https://github.com/Kc1t/alethe-orchestrate-skill)), spending the window that
resets first ([magpie](https://github.com/yetone/magpie)), fixed criteria, an outside judge and grafting
([pstack arena](https://github.com/backnotprop/pstack)), blind parallel attempts
([shift](https://github.com/chen9965/shift)), and keeping quota apart from money
([paperclip](https://github.com/paperclipai/paperclip)).

Not adopted: proxies that pool accounts (they hold credentials and may break provider terms), automatic
window warm-up, a server or run engine (AP-COORD-7), and always-on orchestration for small tasks.

Prices used by `calibrate` are in [model-rates.json](model-rates.json).
Plans: [Claude](https://support.claude.com/en/articles/8325606-what-is-the-pro-plan),
[Codex](https://learn.chatgpt.com/docs/pricing), [Antigravity](https://antigravity.google/docs/plans).
