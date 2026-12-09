---
name: verify
description: Independent verification-and-fix loop after the build phase. A second model adversarially verifies the implementation against the requirements and the accepted plan and must show executable evidence; the author model fixes whatever it finds, the engine commits every fix round, and this continues until the work is verified or a human has to decide. Use after implementation is done, before landing, or when asked to verify, double-check, prove or close out a change.
argument-hint: "<work-id> [author-side] [--requirements FILE] [--plan FILE] [--build-notes FILE] [--base REF] [--driver headless|interactive] [--max-rounds N]"
license: MIT
compatibility: Requires Python 3.11+, git, a work branch (not a protected branch), and the agentic-loop runtime in .agentic-loop/ (installed by the agentic-loop-setup skill). The headless driver also needs the configured model CLIs (GitHub Copilot CLI, Claude Code or Codex).
metadata:
  pack: agentic-loop
  version: "1.0.0"
---

# Verify

Run the verification loop on a work item whose implementation exists on the current work branch. One model
checks the work independently. The other model fixes what it finds, and the engine commits each fix round. This
continues until the work is verified or a human has to decide. The loop
engine (`.agentic-loop/bin/agentic_loop.py`) owns the state machine, the sealed ledger, every prompt and every gate.
You drive it and report the outcome. You never play a role yourself.

`debate` only produces a plan; `verify` changes code until the work is actually fixed.

```text
requirements skill -> plan skill -> [debate] -> build -> [verify] -> land
                                                            ^ you are here
```

## Input

Parse the user's request (slash-command arguments or plain language):

1. **Work id** (required): same id as the debate run, when there was one. If it is missing, ask for it.
2. **Author side** (optional): the side that fixes and writes the resolution; the other side verifies. Defaults to
   `loop.author`. If the value names no configured side, ask.
3. **Optional flags:** `--requirements FILE`, `--plan FILE` (accepted plan), `--build-notes FILE` (the build phase's
   summary), `--base REF` (the branch the work merges into), `--context FILE`, `--note TEXT`,
   `--driver headless|interactive`, `--max-rounds N`.

## Steps

All commands run from the repository root. `ENGINE` is `python .agentic-loop/bin/agentic_loop.py` (use `py -3` on
Windows if `python` is not Python 3.11+).

1. **Preflight.** Run `ENGINE doctor`. Any `FAIL` (or a missing engine) means the loop is not installed correctly:
   stop and point the user to the `agentic-loop-audit` skill.

2. **Branch and tree.** Confirm the current branch is the work branch, not one of `git.protected_branches`. The
   build must be committed. Fixer turns refuse to start on a dirty tree, because each round commit must contain
   only the fixer's edits. If the tree is dirty, ask the user whether to commit the build first. Never discard
   their changes.

3. **Existing run?** Run `ENGINE status verify <id>`. If it succeeds, skip to step 5 and resume it.

4. **Initialise.**
   - *Requirements* (required): resolve them as in `debate`: `--requirements`, then `handoff.requirements`, then
     the requirements skill's output saved verbatim to `.agentic-loop/runs/<id>/inputs/requirements.md`.
   - *Accepted plan*: when a debate run with the same id was accepted, the engine picks up
     `runs/<id>/debate/artifacts/accepted-plan.md` by itself. Otherwise use `--plan` or `handoff.plan`.
   - *Build notes* (optional): the build phase's summary, via `--build-notes` or `handoff.build_notes`.
   - Run `ENGINE init verify <id> --requirements <file> [--plan <file>] [--build-notes <file>] [--base <ref>] [--context <file>]... [--note "<text>"] [--author <side>]`.

5. **Drive the loop** with the configured driver (`loop.driver`; `--driver` overrides it for this run):
   - **Headless** (preferred, unattended): run `ENGINE run verify <id> [--max-rounds N]` in the
     foreground with a long timeout (at least 90 minutes). Do not poll.
   - **Interactive**: repeat `ENGINE next verify <id> --json`, delegate the turn to the subagent named by `agent`
     with the message
     `Read the task file at <prompt_file> and carry it out exactly. Reply with only the output its Output contract requests.`,
     save its reply verbatim to `response_file`, then run `ENGINE record verify <id> --json`. `recorded`: continue.
     `rejected`: run `next` again. `escalated` or `failed`: stop. Never play the verifier or the fixer in your own
     context. Never stage or commit the fixer's edits yourself: `record` commits them after its gates pass.

6. **Report the outcome** (see *Outcome*).

## Outcome

| Engine result | Meaning | What you do |
|---|---|---|
| exit 0 / `ACCEPTED` | Verified, and the resolution is sealed. | Report it, and hand `artifacts/verified-resolution.md` (including any deferred checks) to the landing phase. |
| exit 3 / `ESCALATED` | `HUMAN_REVIEW_NEEDED`: BLOCKED, the round limit, a fixer failure, or a workspace gate. | Show the reason and the latest verification. Ask the user to decide. |
| exit 1 | The step failed after all its attempts. The ledger is unchanged. | Report it. Re-run once. If it fails again, stop. |
| exit 2 / exit 4 | Usage or configuration problem (protected branch, dirty tree, bad config) / ledger integrity. | Report the exact message and what to fix. |

**Resuming.** Record the user's decision with `ENGINE directive verify <id> --resume --text "<decision>"`. Optionally
add `--action patch` (fix more) or `--action verify` (re-verify, e.g. after the environment was fixed). The default
is `patch` when the last verification requested changes, otherwise `verify`. Then run step 5 again.

```text
Verify <id>: ACCEPTED | ESCALATED | FAILED
Rounds: <n>   Fix commits: <shas>   Author: <side> (<model>)   Verifier: <side> (<model>)
Evidence: <executed / deferred items from the last verification>
Resolution: .agentic-loop/runs/<id>/verify/artifacts/verified-resolution.md   (or: escalation reason)
```

## Loop state machine

| Last ledger entry | Next action |
|---|---|
| (inputs only) | `verify` round 1, by the checker |
| `AI-VERIFY` VERIFIED | `resolution`: the author writes the closure |
| `AI-VERIFY` CHANGES_REQUESTED | `patch` round n+1 by the author, or escalation if the round budget is used up |
| `AI-VERIFY` BLOCKED | escalation (`HUMAN_REVIEW_NEEDED`) |
| `AI-PATCH` round n | `verify` round n |
| `AI-RESOLUTION` / `AI-VERIFY_ESCALATION` | terminal, until a `HUMAN-DIRECTIVE` with `RESUME` |

## Verification invariant

VERIFIED requires evidence. The engine rejects a VERIFIED reply without it, and re-prompts:

- **(a) Executable evidence:** at least one `executed` item, such as the reproducer or the tests that exercise the change
  passing, with the command and the observed result; **or**
- **(b) Deferred behavioural confirmation:** a `deferred` item naming the specific suite, job or check that will run
  it, and why it could not run here (sandbox, network, permissions).

Every extracted acceptance criterion (`- [ ]` lines or `AC-n:` ids in the requirements) must be reported. VERIFIED
is impossible with an `unmet` criterion; `unverifiable` needs a deferred item. Pure static review is
CHANGES_REQUESTED. The verifier is also told to reject changes that violate the project contract: the wrong owning
layer, or surplus beyond the minimal invariant-restoring diff.

## Fixer round commit contract

- A fixer turn starts only on the work branch, with a clean tree.
- The fixer edits files but never stages, commits, pushes or switches branches.
- After the turn the engine checks that the branch and HEAD are unchanged (only the engine commits), that git
  metadata is unchanged (config, hooks, excludes, refs, assume-unchanged/skip-worktree flags: nothing hides an edit
  from git), that no git-ignored agent instruction file changed, and that no loop-owned path was touched
  (`git.loop_owned_paths`: the role being judged may not change the loop's rules; a rename counts as touching both
  paths). It then commits the round as `loop(<id>): apply fixer round <n> edits`.
- Every round ends committed with a clean tree, because the verifier judges committed state. Any violation
  escalates instead of being recorded.

## Verifier isolation

Verifier turns may run read-only commands and tests but must not change the working tree, agent instruction
files or git metadata. A verifier turn that does escalates, even when its backend then fails, so make sure build and
test artefacts are git-ignored. The engine sets `PYTHONDONTWRITEBYTECODE=1` for every turn. Models are pinned explicitly per side, and
the two sides must be different models.

## Review substance floor

`verification_markdown` needs at least `loop.min_review_chars` characters (default 600), counted with every whitespace
run collapsed to one space. A rejected reply is re-prompted with the engine's exact diagnostics, up to `loop.max_attempts`. If every attempt is rejected,
the step fails with the ledger unchanged. The floor is a heuristic for substance, not proof of sound evidence.

## Injecting context and instructions

Same mechanisms as `debate`:
- Run-time: `ENGINE directive verify <id> --text "<text>" [--to fixer|verifier|author|checker]`.
- Directives appended to the end of the ledger file, between turns only (text that appears during a turn is
  quarantined and the loop escalates).
- `--note` / `--context` at init.
- `.agentic-loop/instructions/<role>.md`.
- Config: `context.files`, `[[context.commands]]`, and `verify.evidence_commands` (the commands the project treats as
  standard evidence).
