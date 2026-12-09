# Principles

Each principle below is stated as a rule, followed by the failure it prevents and the place in the pack that
enforces it. Rules enforced by code are listed as such; rules that depend on a model's judgement are prompt-enforced
and say so. Keep that distinction when you extend the loop: anything that can be checked by code belongs in the
engine, not in a prompt.

## 1. The loop starts from the requirements, and every criterion ends in evidence

**Rule.** The run is initialised from the requirements skill's output. Acceptance criteria (`- [ ]` lines or `AC-n:`
ids) are extracted and sealed. Plans must map each criterion to a step and a check, and VERIFIED must report every
criterion.

**Prevents.** Plans that solve a different problem than the one asked, and "done" without proof for half the
criteria.

**Enforced by.** The engine (`init`, `validate_json_reply`: a VERIFIED reply with a missing or `unmet` criterion is
rejected). Criterion mapping in plans is prompt-enforced (the planner's required "Requirements Traceability"
section, and reviewer rejection rules).

## 2. The checker is independent of the author

**Rule.** Two sides with different models take opposing roles. The author plans, fixes and closes; the checker
reviews and verifies. Each turn pins its model explicitly. The engine never inherits an ambient default model or
effort.

**Prevents.** A model approving its own work. A config edit silently swapping a model mid-run. An effort downgrade
that leaves no trace in the output.

**Enforced by.**
- Config validation refuses identical models unless `allow_same_model` is set.
- `{model}` must appear in every backend's argv.
- Every ledger entry records side, model and driver.
- Interactive turns are marked `model_pin: agent-profile (unverified)`.

## 3. The ledger is the only shared state, and the next action is a pure function of it

**Rule.** Every turn reads the ledger and appends one entry. `next_action(ledger)` decides what happens next. No
driver keeps state that the ledger does not.

**Prevents.** Lost progress after a crash. Duplicated turns. Two drivers disagreeing about where the loop is. A
human unable to see why the loop did something.

**Enforced by.** The engine's state machines (`next_action`), the per-step consistency check in `record` (a reply to
a stale turn is refused), and ledger locking.

## 4. Recorded evidence cannot be edited silently

**Rule.** Ledger entries are append-only and hash-chained. Any edit to a sealed entry stops the loop until a human
reseals it, and the reseal itself is recorded.

**Prevents.** With a local-file ledger, the fixer has file-edit tools and could otherwise rewrite a verification
verdict. A tracker-based ledger (issue comments) has no such hole, because roles cannot reach the tracker. The seal
restores that property for a local file.

**Enforced by.** `Ledger.verify` on every read, the `check` command, the doctor's ledger scan and the `reseal`
audit entry.

## 5. Name the rule as an invariant; change the owning layer, minimally

**Rule.** A plan or change states the invariant it establishes, written so that **breaking the invariant
reproduces the problem**, and names the layer responsible for it. The diff edits that layer. The smallest diff that
restores the invariant wins; extra scope moves to separate work.

**Prevents.** Guards bolted onto a caller one layer above the defect, which hide it instead of fixing it. A sentence
about responsibility ("the retry module handles timeouts") looks like a rule, but any edit inside that module
satisfies it, so it constrains nothing. Feature creep hidden inside a fix.

**Enforced by.** Prompts (reviewer and verifier rejection rules) and the project contract injected into every turn.
This is judgement, so it is deliberately not code.

## 6. Reviews must have substance, and verdicts must be structured

**Rule.**
- A review or verification is one JSON object.
- Its Markdown has at least `min_review_chars` characters, counted with every whitespace run collapsed to one
  space, so padding with blank lines or indentation buys no length; copying the example is rejected.
- CHANGES_REQUESTED lists concrete changes, and APPROVED/VERIFIED lists none: a conditional approval is
  CHANGES_REQUESTED.
- BLOCKED asks the exact question a human must answer.

**Prevents.** An "LGTM" that advances the loop. Approvals carrying hidden conditions. Escalations that do not say
what the human must decide.

**Enforced by.** `validate_json_reply`. The floor is a heuristic: long boilerplate passes it, so the substance rule
also stays in the prompt.

## 7. VERIFIED requires evidence

**Rule.** VERIFIED requires either
- an `executed` evidence item (a green run of the reproducer or of the tests that exercise the change, with the
  command and the result), or
- a `deferred` item naming the specific suite, job or check that will run it, and why it could not run here.

Pure static review is never VERIFIED.

**Prevents.** "Looks correct to me" being recorded as verified. Deferred checks being forgotten: the resolution
lists them as watchouts for landing.

**Enforced by.** `validate_json_reply` (VERIFIED needs at least one evidence item, and an `unverifiable` criterion
needs a deferred item). Prompts define which evidence counts.

## 8. Roles are isolated

**Rule.**
- Read-only roles (planner, reviewer, closer, resolver, verifier) must leave the workspace exactly as they found it.
- The fixer edits files but never stages, commits, pushes or switches branches, and never touches loop-owned paths.
- The engine commits each fix round, on a non-protected branch, starting from a clean tree, and every round ends
  clean.

**Prevents.**
- A verifier "helpfully" fixing what it was supposed to judge.
- Fix rounds that mix unrelated changes.
- Verifiers judging uncommitted state.
- History rewrites.
- The judged role editing the rules it is judged by (contract, config, engine, agents).

**Enforced by.** `pre_turn_gate`, `post_readonly_gate`, `post_fixer_gate` (escalation on any violation), plus each
backend's own sandbox or deny flags as defence in depth. The gates detect changes after the turn: they compare
git state, dirty-file contents, agent instruction files and repository metadata, so they catch edits a role
hides with `git update-index`, excludes or its own commits. They do not stop a role while it runs, and they do
not see files outside the repository (for example a global git excludes file).

## 9. Retries are bounded and informed; escalation is a first-class outcome

**Rule.**
- Every step has `max_attempts`. Rejections and backend failures share that budget.
- A rejected reply is retried with the exact diagnostics in the prompt.
- BLOCKED, the round limit and gate violations escalate to a human. A human resumes with a directive, which restarts
  the round budget.
- A fixer that fails after changing the workspace escalates instead of retrying on a dirty tree.

**Prevents.**
- Blind retries that resend an identical prompt and fail identically.
- Infinite loops.
- A transient network error consuming the human's attention.
- A retry layered on half-applied edits.

**Enforced by.** `prepare`/`record`/`run_headless`, the escalation entries and the `directive --resume` mechanism.

## 10. Humans steer through the ledger

**Rule.** Every human instruction is a sealed `HUMAN-DIRECTIVE` entry, optionally scoped to a side or role. Every
subsequent prompt for those roles shows it, newest last and ahead of the default instructions. It never overrides
the output contract or the safety rules.

**Prevents.** Instructions given in a chat window that later turns never see, and steering that leaves no record.

**Enforced by.** The ledger, `_directives_for` and prompt assembly.

## 11. Secrets are never quoted

**Rule.** Roles never quote credential values. They state the key name and its classification instead. The engine
scrubs common secret shapes from every prompt, reply and command output before writing them.

**Prevents.** Tokens in ledgers, in commit history, and in prompts sent to a third-party model.

**Enforced by.** Prompts, plus `redact()` as a backstop. The backstop only catches known shapes, which is why the
prompt rule stays.

## 12. Long work is awaited, never polled

**Rule.**
- The headless driver is one foreground command, run with a long timeout (or in the background with a completion
  notification).
- The interactive driver advances one turn per subagent call.

**Prevents.** Agents that burn their context on `sleep && check` loops, and agents that give up early.

**Enforced by.** The skills' instructions.

## 13. Deterministic code owns every rule it can check

**Rule.** The engine owns the state machine, sealing, validation, gates, commits and file placement (including
installation). Models are asked only for judgement: plans, reviews, fixes, verification.

**Prevents.** "The agent forgot step 4." Skills that work for one model and not another. Installs that differ by who
performed them.

**Enforced by.** The architecture: the skills are thin drivers around `agentic_loop.py`.
