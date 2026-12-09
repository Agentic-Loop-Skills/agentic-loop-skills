# Architecture

## Components

```text
               ┌──────────────── host agent (Copilot / Claude Code / Codex) ────────────────┐
               │  skills: debate, verify (drivers) · agentic-loop-setup · agentic-loop-audit │
               └──────────────┬─────────────────────────────────────────────┬───────────────┘
                              │ headless: `run`                              │ interactive: `next` / `record`
                              ▼                                              ▼
        ┌──────────────────────────────── .agentic-loop/bin/agentic_loop.py ───────────────────────────┐
        │ state machines · sealed ledger · prompt assembly · validation · git gates · round commits    │
        │ backend invocation (headless) · doctor · agent-profile generation · installer                │
        └───────┬───────────────────────────┬───────────────────────────────┬──────────────────────────┘
                │ argv per role             │ reads/writes                  │ reads
                ▼                           ▼                               ▼
   copilot -p --agent --model …   runs/<id>/<kind>/ledger.md      config.toml · contract.md
   claude -p --model …            runs/<id>/<kind>/turns/*        instructions/*.md · context files
   codex exec -m …                runs/<id>/<kind>/artifacts/*    .github/agents · .claude/agents
```

Only the engine runs executable logic. The four skills tell the host agent when to call it and how to delegate
turns.

## Run layout

```text
.agentic-loop/runs/<id>/<debate|verify>/
  ledger.md                 sealed, append-only ledger (the only shared state)
  state.json                cache of the prepared turn (attempt, diagnostics, ledger anchor, pre-turn snapshot);
                            not evidence. The headless driver keeps its own copy in memory for the turn.
  turns/r<NN>-<action>-a<k>.prompt.md       exact prompt of attempt k
  turns/r<NN>-<action>-a<k>.response.md     the role's reply (redacted)
  turns/r<NN>-<action>-a<k>.payload.json    parsed JSON (review/verify)
  turns/r<NN>-<action>-a<k>.stderr.log      backend stderr (redacted)
  turns/r<NN>-<action>-a<k>.diff            diff since base, written for every verify-loop turn (verifier, fixer,
                                            resolver); the prompt points to it
  artifacts/accepted-plan.md                debate closure (input to the build phase)
  artifacts/verified-resolution.md          verify resolution (input to landing)
inputs/                                     optional: verbatim upstream outputs saved by the skills
```

## Ledger format (v1)

```text
<!-- agentic-loop:ledger v1 kind=<debate|verify> id=<id> -->
# <Debate|Verification> ledger: <id>
> human instructions ...
<!-- loop-preamble-end -->

---

## [<KIND>][ROUND <n>][AUTHOR: <TAG>][STATUS: <STATUS>]
<!-- loop-meta {json} -->

<body>
<!-- loop-seal v1 seq=<k> prev=<64 hex> hash=<64 hex> -->
```

- `hash = sha256(prev + "\n" + entry_text)`. `entry_text` runs from the header line through the end of the body,
  including the final newline. Line endings are normalised to LF before hashing, and the first `prev` is 64 zeros.
- A body line that looks like a seal or the preamble marker is escaped when written, so a reply cannot forge a seal.
- Text appended after the last seal is a pending human block. A block may start with
  `## [HUMAN-DIRECTIVE][TO: a, b][RESUME: action]`; text without a header is a directive to all roles. The engine
  seals pending blocks only when it prepares the next turn, before anything else is appended. Unknown `TO` targets
  widen the directive to everyone (`meta.to_unrecognised`); a resume action that does not fit the loop falls back
  to the default action (`meta.resume_action_unrecognised`).
- Text that appears after the last seal **while a role turn is running** is never sealed as a directive: a role
  could have written it. `record` (and the headless driver after a failed turn) escalates instead, quotes the text
  in the escalation, and drops it. A human re-issues it with `directive` between turns.
- The `directive` command seals immediately. When a turn is prepared, the entry records `meta.during_turn`; that
  turn's prompt does not contain it, and the next turn's does.
- The seal detects accidental and casual edits. It is not a cryptographic signature: someone who can write the
  file and run the engine can recompute it (`reseal` exists for that, and records itself).

| Kind | Author | Statuses |
|---|---|---|
| `INPUT-REQUIREMENTS` | HUMAN | RECORDED (meta: `criteria`, `run.author`, source, sha256) |
| `INPUT-CONTEXT` | HUMAN | RECORDED |
| `INPUT-PLAN` (verify) | HUMAN | ACCEPTED |
| `INPUT-BUILD` (verify) | HUMAN | RECORDED (meta: `base_ref`, `head_at_init`) |
| `AI-PLAN` | side tag, or `PLAN_SKILL` for the seeded round 1 | PROPOSED |
| `AI-REVIEW` | checker side | APPROVED, CHANGES_REQUESTED, BLOCKED |
| `AI-CLOSURE` | author side | ACCEPTED_REVIEW |
| `AI-ESCALATION` | ORCHESTRATOR | HUMAN_REVIEW_NEEDED |
| `AI-VERIFY` | checker side | VERIFIED, CHANGES_REQUESTED, BLOCKED |
| `AI-PATCH` | author side | APPLIED_FIX (meta: `commit`, `files_changed`) |
| `AI-RESOLUTION` | author side | ACCEPTED_VERIFICATION |
| `AI-VERIFY_ESCALATION` | ORCHESTRATOR | HUMAN_REVIEW_NEEDED |
| `HUMAN-DIRECTIVE` | HUMAN | ACTIVE, RESUME (meta: `to`, `resume`, `resume_action`, `during_turn`, `redactions`) |
| `LOOP-AUDIT` | HUMAN | RESEALED (meta: `changed`, `relinked`) |

## State machines

Debate:

| Last flow entry | Next |
|---|---|
| none | `plan` 1 (author) |
| `AI-PLAN` n | `review` n (checker) |
| `AI-REVIEW` APPROVED | `closure` n (author) |
| `AI-REVIEW` BLOCKED | escalate |
| `AI-REVIEW` CHANGES_REQUESTED | `plan` n+1, or escalate when `n - segment_start + 1 >= max_rounds` |
| `AI-CLOSURE` / `AI-ESCALATION` | terminal; a later RESUME directive gives `plan` n+1 (default) or `review` (same plan) |

Verify:

| Last flow entry | Next |
|---|---|
| none | `verify` 1 (checker) |
| `AI-VERIFY` VERIFIED | `resolution` n (author) |
| `AI-VERIFY` BLOCKED | escalate |
| `AI-VERIFY` CHANGES_REQUESTED | `patch` n+1 (author), or escalate at the round limit |
| `AI-PATCH` n | `verify` n |
| `AI-RESOLUTION` / `AI-VERIFY_ESCALATION` | terminal; a later RESUME gives `patch` (if the last verification requested changes) or `verify` |

`segment_start` is the round of the first flow entry after the most recent RESUME directive that follows a terminal
entry (closure, resolution or escalation), so resuming restarts the round budget. A RESUME written while the loop
is still running is an ordinary directive and does not extend the budget.

## The turn protocol (shared by both drivers)

1. **`prepare` (`next`)**
   1. Seal any pending human blocks (this is the only place they are sealed), then compute the next action. The
      author side is the one sealed at `init`; a different `--author` is refused.
   2. Escalations are written directly; no model is involved.
   3. For a model turn: run the pre-turn gate (git is required). The fixer needs a non-protected branch and a clean
      tree. Every role gets a fresh snapshot: branch, HEAD, `git status` plus the content hash of every dirty path,
      the content of agent instruction files (`AGENTS.md`, `CLAUDE.md`, `CLAUDE.local.md`, `GEMINI.md`,
      `.github/copilot-instructions.md`, `.github/instructions/`, `.github/prompts/`, `.claude/settings.json`,
      `.claude/commands/`, `.codex/`, `.mcp.json`, `.vscode/mcp.json`), and a digest of repository metadata (git
      config, hooks, excludes, refs, and index entries flagged assume-unchanged or skip-worktree).
   4. Assemble the prompt and write `turns/<tag>.prompt.md`.
   5. Store the prepared action, the attempt number, the diagnostics, the ledger anchor (sequence and hash of the
      last sealed entry) and the snapshot in `state.json`.
2. **The role produces a reply.** Headless: the engine runs the backend argv. Interactive: the host delegates to the
   role agent and saves the reply verbatim.
3. **`record`**
   1. Check the ledger: the anchored entries are unchanged (else exit 4), nothing but human directives was sealed
      since `prepare` (else run `next` again), and no unsealed text appeared during the turn (else quarantine and
      escalate, without committing anything).
   2. Run the post-turn gate:
      - read-only roles: branch, HEAD, status, dirty-file contents, instruction files and repository metadata all
        unchanged;
      - fixer: branch and HEAD unchanged (only the engine commits), repository metadata unchanged, no git-ignored
        instruction file changed, and no loop-owned path touched (renames are seen as delete plus add); then commit
        the round and require a clean tree.

      A gate violation is recorded as an escalation. A headless turn whose backend fails also runs the gate, so a
      read-only role that crashed after writing escalates instead of being retried.
   3. Validate the reply. A rejection bumps the attempt and stores the diagnostics for the next prompt; after
      `max_attempts` the step fails with the ledger unchanged. Fixer format problems are only warnings, because its
      edits are already committed.
   4. Seal the entry and write the artifacts (closure / resolution).

### Prompt assembly order

1. Title and role framing
2. Previous-attempt diagnostics (on retries)
3. Operating rules (common rules plus the role's access rules)
4. Human directives
5. Requirements and the extracted acceptance criteria
6. Run context files
7. Loop-specific inputs: plan under review / review to address / accepted plan / build notes / verification to
   address / evidence commands
8. Project contract
9. Repository context: branch, HEAD, base, commits and diff stat since base, plus the path of the full diff
10. Project context: inlined files, referenced large files, context command output
11. Loop history, excluding entries already shown
12. Built-in role instructions plus `instructions/all.md` and `instructions/<role>.md`
13. Output contract

### Headless invocation

`argv = [resolved executable] + expanded backend.args`.

- Group tokens expand to lists: `{@access}` (per the role's profile `read`, `verify` or `edit`), `{@effort}` (only
  when the side has an effort), `{@agent}` (only when the backend's `agent_format` is installed) and `{@schema}`
  (JSON turns only).
- `input = stdin` pipes the prompt. `input = instruction` passes a short instruction to read the task file, for CLIs
  whose prompt is an argument.
- Each process runs in its own process group or job and is killed as a tree on timeout, on Ctrl+C and on any other
  error while it runs (POSIX: SIGTERM, then SIGKILL after a grace period).
- A backend's output file (`-o`) is deleted after it is read; the reply is kept, redacted, in the response file.
- On Windows, `.cmd`/`.bat` shims get an explicitly quoted command line.

## Exit codes

| Code | Meaning |
|---|---|
| 0 | Success. For `run`: the loop was accepted, or stopped by `--max-steps` |
| 1 | Workflow failure: attempts exhausted, or a backend that cannot run |
| 2 | Usage or configuration error (protected branch, dirty tree, invalid config, unknown run) |
| 3 | Escalated: `HUMAN_REVIEW_NEEDED` |
| 4 | Ledger integrity failure |
| 5 | `record` rejected the reply; a retry prompt is ready |

## `next --json` contract (interactive driver)

```json
{
  "state": "turn | accepted | escalated",
  "action": "plan | review | closure | verify | patch | resolution | accepted | escalated | escalate",
  "round": 2,
  "reason": "",
  "author": "claude",
  "role": "reviewer",
  "side": "gpt",
  "model": "<model id>",
  "agent": "loop-reviewer-gpt",
  "attempt": 1,
  "prompt_file": ".agentic-loop/runs/<id>/debate/turns/r02-review-a1.prompt.md",
  "response_file": ".agentic-loop/runs/<id>/debate/turns/r02-review-a1.response.md",
  "output": "json | markdown",
  "errors": [],
  "message": ""
}
```

`record --json` returns `{"state": "recorded|rejected|escalated|failed", "errors": [...], "message": "...",
"recorded": "<header>", "next": {"action": ..., "round": ...}}`.
