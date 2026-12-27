# Recipe: budget

Turn the user's 5-hour windows on several agent platforms into one credit pool, propose a first
delivery at 2h / 3h / 4h, track what it really costs, and keep earlier nodes reachable.

## When to load

- User invokes `/project-meta budget`, or asks what fits in a usage window or credit budget
- User wants Claude, Codex, or Antigravity to share a project
- User asks about spend, wants the budget dashboard, or wants to roll back or explore routes in parallel

## Mode

**editing** — writes only `<repo>/.harness/pool/` (local, git-ignored) and, on `fork`, a new sibling folder.

## Required references

- [`references/credit-pool.md`](../references/credit-pool.md) — units, reading each platform, routing by cost
- [`references/crew.md`](../references/crew.md) — lead, standing agents, model choice, estimates

## Workflow

CLI: `python3 scripts/credit_pool.py <command>`, run inside the target repo; `-h` lists arguments.

0. **Take the lead.** In an existing project run `crew.py lead <this host>` first; it prints where things stand.
1. **Read the pool.** `init` once, then `read`; run `calibrate` the first time. A platform you cannot
   read is not connected. Never fill in a guessed number.
2. **Propose the first delivery**: the smallest result the user can actually use to judge the
   direction. Write tasks to `.harness/pool/plan.json` in value order, `"mvp": true` on that set.
   Each has `id`, `title`, `platform`, `credits: [P50, P80]`, `minutes`, `needs`, `accept`, and
   `"basis": "guess"`. An existing build plan is the source. Then `crew.py route <task> --size … --difficulty …
   --apply` replaces the guess with a model and a credit range.
3. **Offer tiers.** `tiers 2 3 4`. For each, say what the user can do afterwards and what is left
   out; recommend one. If 2h cannot hold the first delivery, shrink the delivery, not the estimates.
4. **Dispatch.** `start <task>` refuses when the task's P80 would eat the reserve; that is the point to
   ask the user, not to retry. When two platforms suit a task, use the one whose window resets first.
   Then write a brief with the goal, allowed scope, acceptance check, credit cap (stop and report when
   reached) in `.harness/pool/briefs/<task>.md`, and `crew.py run <task> --agent <name>`, which also does the
   `start`. Contract-worthy runs go to `orchestration`. See [Keep the lead small](../references/crew.md#keep-the-lead-small) when dispatching.
5. **Accept.** `done <task> --status … --evidence …`. Evidence is reproducible: test output, a
   screenshot, an artifact that opens. Have a different platform check important results, and record
   `--checked-by`. A check that did not run is reported as not run, and the work is `partial`. `done` then
   forecasts whether the remaining credits still cover the first delivery; if it says SHORT, offer the user
   three ways on: hand over to another platform, cut scope, or wait for the reset. See [Keep the lead small](../references/crew.md#keep-the-lead-small) between tasks.
6. **Learn.** `crew.py review` lists where cost or models surprised you; record causes that will recur.
7. **Show it.** `render` after every node and decision, and open the page for the user.

## When to stop for the user

One question at a time, with a recommendation. Otherwise keep going.

- Choosing a tier, or changing the scope of the first delivery
- A task passing its P80, or needing the 15% reserve
- A fork that leads to a different product, not just a different implementation
- Anything public, paid, or irreversible

Record each with `decide --expect …`, and close it with `outcome` once the result is known. That pair
is how the user learns which of their calls worked.

## Rollback and parallel routes

Rolling back means `fork <node>`: a new route in a new folder. Existing work is never overwritten.

- **Fork** after two nodes in a row that do not move the acceptance check, or when new evidence
  overturns an earlier decision.
- **Go parallel** when the answer is uncertain, a probe of each route costs at most 10% of the
  remaining credits, and one metric and stop condition are written down first.
- **Do neither** when routes differ only in implementation detail, or only a full build would tell.

`fork --compare` records the criteria before any work starts. Give every route the same brief, and do not
show one route's work to another. Have a platform that wrote neither score each criterion. Take the best
route as the base and port over only the one or two parts where a loser was clearly better. If all routes
fail the same way, the brief was wrong: rewrite it instead of averaging.

Recommend, and `adopt` after the user confirms. Parked routes stay on the map.

## Output

What was delivered with its evidence, spend against budget, which estimates were off, and the most
valuable next step. Then the standard footer.

## Anti-patterns

- Adding credits from two platforms as if they were the same unit
- Reading "5 hours" as five hours of work: a heavy run can empty a window in well under one
- Committing `.harness/pool/`, or rendering quota data into `docs/dashboard.html`
