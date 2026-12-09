---
name: debate
description: Adversarial plan debate. Takes the plan your plan skill produced and has an independent second model review it against the requirements and the project contract; the author model revises until the reviewer approves, or the loop stops for a human decision. Produces the accepted plan the build phase executes. Use right after a plan is written, or when asked to debate, review, challenge, stress-test or harden a plan before implementation.
argument-hint: "<work-id> [author-side] [--plan FILE] [--requirements FILE] [--context FILE] [--note TEXT] [--driver headless|interactive] [--max-rounds N]"
license: MIT
compatibility: Requires Python 3.11+, git, and the agentic-loop runtime in .agentic-loop/ (installed by the agentic-loop-setup skill). The headless driver also needs the configured model CLIs (GitHub Copilot CLI, Claude Code or Codex).
metadata:
  pack: agentic-loop
  version: "1.0.0"
---

# Debate

Run the planning debate on a work item. Two different models take opposing roles: the **author** side owns the plan
(revises it and writes the closure); the **checker** side reviews it. The loop engine
(`.agentic-loop/bin/agentic_loop.py`) owns the state machine, the sealed ledger, every prompt and every gate. You
drive it and report the outcome. You never play a role yourself.

Where it plugs in:

```text
requirements skill -> plan skill -> [debate] -> build -> [verify] -> land
                                      ^ you are here
```

The debate only plans and reviews. It never edits product code. Its output is the accepted plan at
`.agentic-loop/runs/<id>/debate/artifacts/accepted-plan.md`.

## Input

Parse the user's request (slash-command arguments or plain language):

1. **Work id** (required): the identifier of the work item, e.g. an issue key (`PROJ-142`, `142`, `auth-timeout`).
   It names the run: letters, digits, `.`, `_`, `-`, at most 64 characters. If it is missing, ask for it.
2. **Author side** (optional): one of the two sides in `.agentic-loop/config.toml` (`[sides.*]`). That side plans and
   closes; the other reviews. Defaults to `loop.author`. If the value names no configured side, ask.
3. **Optional flags:** `--plan FILE`, `--requirements FILE`, `--context FILE` (repeatable), `--note TEXT`,
   `--driver headless|interactive`, `--max-rounds N`.

## Steps

All commands run from the repository root. `ENGINE` is `python .agentic-loop/bin/agentic_loop.py` (use `py -3` on
Windows if `python` is not Python 3.11+).

1. **Preflight.** Run `ENGINE doctor`. Any `FAIL` (or a missing engine) means the loop is not installed correctly:
   stop and tell the user to run the `agentic-loop-audit` skill (or `agentic-loop-setup`). `WARN` lines are fine;
   mention any that concern this run.

2. **Existing run?** Run `ENGINE status debate <id>`. If it succeeds, the run already exists. Skip to step 4 and
   resume it: the ledger is the source of truth, and re-running continues from the last recorded entry.

3. **Initialise from the requirements and the plan.**
   - *Requirements* (required): use `--requirements`. Otherwise the engine resolves `handoff.requirements` from the
     config. Otherwise, if the requirements skill produced them in this conversation, save that output **verbatim**
     to `.agentic-loop/runs/<id>/inputs/requirements.md` and pass it. If none exists, ask the user. Never write
     requirements yourself.
   - *Plan* (expected): use `--plan`, then `handoff.plan`, then the plan skill's output in this conversation (saved
     verbatim to `.agentic-loop/runs/<id>/inputs/plan.md`). The plan is sealed as round 1 (`AUTHOR: PLAN_SKILL`) and
     goes straight to review. If no plan exists, say so: the author side writes round 1 itself.
   - Run `ENGINE init debate <id> --requirements <file> [--plan <file>] [--context <file>]... [--note "<text>"] [--author <side>]`.

4. **Drive the loop** with the configured driver (`loop.driver`; `--driver` overrides it for this run):
   - **Headless** (preferred, unattended): run `ENGINE run debate <id> [--max-rounds N]` in the
     foreground with a long timeout (at least 60 minutes; each turn can take up to `turn_timeout_minutes`). Do not
     poll. If your environment cannot keep a command running that long, use the interactive driver instead.
   - **Interactive** (VS Code chat, Copilot cloud agent, or no model CLI): repeat until the state is not `turn`:
     1. `ENGINE next debate <id> --json`, then read `state`, `agent`, `prompt_file`, `response_file`.
     2. If `state` is `turn`, delegate to the subagent / custom agent named by `agent`. In VS Code or Copilot, delegate
        to that custom agent. In Claude Code, use the Task tool with that subagent type. Send exactly this message:
        `Read the task file at <prompt_file> and carry it out exactly. Reply with only the output its Output contract requests.`
     3. Save the subagent's final reply **verbatim** to `response_file`. Do not summarise, fix or reformat it.
     4. `ENGINE record debate <id> --json`. `recorded`: continue. `rejected`: go back to step 1 (a retry prompt
        carrying the engine's diagnostics is ready). `escalated` or `failed`: stop.

     If you cannot delegate to an isolated subagent, do **not** play the role in your own context. That would make
     the author and the checker the same model. Switch to headless, or stop and explain.

5. **Report the outcome** (see *Outcome*).

## Outcome

| Engine result | Meaning | What you do |
|---|---|---|
| exit 0 / `ACCEPTED` | The reviewer approved and the closure is sealed. | Report it and hand `artifacts/accepted-plan.md` to the build phase. |
| exit 3 / `ESCALATED` | `HUMAN_REVIEW_NEEDED`: the reviewer returned BLOCKED, the round limit was reached, or a gate tripped. | Show the escalation reason, blocking question and required changes from the last ledger entry. Ask the user to decide. Do not decide yourself. |
| exit 1 | The step failed after all its attempts (backend error, or replies repeatedly rejected). The ledger is unchanged. | Report the diagnostic. Re-run once. If it fails the same way again, stop and report. |
| exit 2 / exit 4 | Configuration problem / a sealed ledger entry was edited. | Report it and point to `doctor` / `check`. Never reseal on the user's behalf. |

**Resuming after an escalation.** Record the user's decision as a directive and resume:
`ENGINE directive debate <id> --resume --text "<the user's decision>"`. This optionally takes `--action plan` (the
default, which revises the plan) or `--action review` (re-review the same plan, e.g. after a blocking question was
answered). Then run step 4 again. Resuming restarts the round budget.

Report in this shape:

```text
Debate <id>: ACCEPTED | ESCALATED | FAILED
Rounds: <n>   Author: <side> (<model>)   Checker: <side> (<model>)   Driver: headless|interactive
Accepted plan: .agentic-loop/runs/<id>/debate/artifacts/accepted-plan.md   (or: escalation reason + question)
Ledger: .agentic-loop/runs/<id>/debate/ledger.md
```

## Loop state machine

The engine derives the next action from the ledger alone. Any run can therefore be resumed, by any driver, at any
time.

| Last ledger entry | Next action |
|---|---|
| (requirements only) | `plan` round 1, by the author |
| `AI-PLAN` round n | `review` round n, by the checker |
| `AI-REVIEW` APPROVED | `closure`: the author consolidates the accepted plan |
| `AI-REVIEW` CHANGES_REQUESTED | `plan` round n+1, or escalation if the round budget is used up |
| `AI-REVIEW` BLOCKED | escalation (`HUMAN_REVIEW_NEEDED`) |
| `AI-CLOSURE` / `AI-ESCALATION` | terminal, until a `HUMAN-DIRECTIVE` with `RESUME` |

## Review gate

The engine validates every review before it is sealed, and re-prompts the reviewer with the exact diagnostics
(up to `loop.max_attempts`) when it fails:

- The reply is one JSON object: `status`, `review_markdown`, `required_changes`, `blocking_question`.
- **Substance floor:** `review_markdown` has at least `loop.min_review_chars` characters (default 600), counted with
  every whitespace run collapsed to one space, so whitespace buys no length, and a copy of the example is rejected.
  Length is only a proxy: meeting the floor does not prove the review is well founded.
- CHANGES_REQUESTED must list concrete `required_changes`; APPROVED must list none (conditional approvals are
  CHANGES_REQUESTED); BLOCKED must ask the exact `blocking_question`.

## Plan contract

The reviewer is instructed to reject any plan that:
- does not state an **invariant that, once broken, reproduces the problem**, together with the layer responsible for
  it. "Module X handles Y" describes responsibility; it is not an invariant.
- changes a downstream call site instead of the owning layer.
- leaves an acceptance criterion unmapped to a verifiable check.
- confuses symptoms with root causes.
- skips verification, documentation, reuse or minimal-change reasoning.
- carries surplus scope.

The project's own contract (`context.contract`, default `.agentic-loop/contract.md`) is injected into every turn.

## Injecting context and instructions

| Scope | How |
|---|---|
| This run, all roles | `--note "<text>"` at init, or `ENGINE directive debate <id> --text "<text>"` at any time |
| This run, one side or role | `--to author|checker|planner|reviewer|closer` on `directive` |
| This run, extra files | `--context FILE` at init (sealed into the ledger) |
| By hand, between turns | append `## [HUMAN-DIRECTIVE]` (optional `[TO: reviewer]`, `[RESUME]`) to the end of the ledger file. Text that appears while a turn runs is quarantined and the loop escalates, so use `directive` when a turn may be running. |
| Every run, one role | `.agentic-loop/instructions/<role>.md` (`all.md` for every role) |
| Every run, project knowledge | `context.files` and `[[context.commands]]` in the config; the contract file |

Directives take priority over the default instructions but never over the output contract or the safety rules.

## Integrity and isolation

- The ledger is append-only and hash-sealed. Editing a sealed entry stops the loop (exit 4) until a human runs
  `ENGINE reseal ... --reason ... --i-understand`, which is itself recorded.
- Models are pinned explicitly per side; the engine never inherits an ambient default model. The two sides must be
  different models.
- Debate roles are read-only. A turn that changes the working tree, agent instruction files or git metadata
  escalates instead of being recorded.
- The author side is chosen at `init` and fixed for the life of the run.
- Credentials are never quoted. Prompts forbid it, and the engine scrubs common secret shapes before anything is
  written.
