# Troubleshooting

Start with `python <audit skill>/scripts/audit.py --root .` and `python .agentic-loop/bin/agentic_loop.py doctor`.
Most findings name their fix.

## Discovery

| Symptom | Cause | Fix |
|---|---|---|
| `/debate` does not appear in the `/` menu | The harness has not reloaded, the skill is in a folder this harness does not read, or the frontmatter is invalid | Reload the window or restart the session. Run the audit: `discovery.<harness>` and `skill.*` findings say which. |
| The skill folder exists but is never loaded | `name` does not match the folder name, or contains invalid characters. Harnesses skip such skills silently. | Restore the folder name, or re-run setup (repair). |
| Copilot loads an old copy | The same skill is in `.github/skills` and in `.claude/skills` / `.agents/skills`, and they differ | The audit reports `shadowing.* DIFFERENT copies`. Remove the stale copy. |
| The role agents are not offered as subagents | The CLI loads hand-made agents only at startup, or the profiles are missing or out of sync | Restart the session; run `install-agents`. |

## Backends

| Symptom | Cause | Fix |
|---|---|---|
| The probe fails with "Copilot CLI was not found" while `copilot` is on PATH | Some editors put a `copilot` stub on PATH that only prints install instructions. The doctor's "executable found" check cannot tell it from the real CLI; the probe can. | Install the Copilot CLI and make sure it comes first on PATH, or use the interactive driver. |
| The probe answers, but not `PONG` | Wrong model id, or a flag the CLI version does not accept | Check the id against the CLI's model list, and the CLI version against the preset. |
| Claude: "cannot be launched inside another Claude Code session" | Nested session guard | The preset sets `CLAUDECODE=""`; keep that `env` entry. |
| Copilot asks to trust the folder, or a turn hangs | First use of the CLI in this folder | Run `copilot` once interactively in the repo and trust it. The preset passes `--no-ask-user`, so questions are not asked mid-turn. |
| Codex verifier cannot run the tests | Its read-only sandbox blocks writes | Expected. The verifier uses a `deferred` item naming the CI job, or make the tests write-free. |
| A turn times out | Large repository or high effort | Raise `loop.turn_timeout_minutes`, or lower the effort deliberately. |
| A Windows `.cmd` shim fails on an argument containing a double quote | cmd.exe cannot pass embedded quotes safely | Remove quotes from the backend args. The Codex preset uses `model_reasoning_effort=<value>` without quotes for this reason. |

## Gates and escalations

| Symptom | Cause | Fix |
|---|---|---|
| `refusing to run a fixer turn on protected branch` | You are on `main` | Check out a work branch. |
| `a fixer turn needs a clean working tree` | Uncommitted build changes, or scratch files | Commit the build (or discard the scratch), then resume. Never let the agent discard your changes. |
| Escalated: "the verifier turn is read-only but it modified the workspace" | Tests or builds wrote files git does not ignore (coverage, build output) | Add them to `.gitignore`, restore the tree, and resume with `directive --resume --action verify`. |
| Escalated: "the fixer modified loop-owned paths" | The fixer edited the contract, config, engine, agents or skills | Revert those edits (`git restore` or `git revert`), add a directive explaining why they are off-limits, and resume. |
| Escalated: "could not commit the fixer's edits" | A pre-commit hook failed, or there is no git identity | Fix the hook failure (or set `git.author_name`/`author_email`), commit or restore the tree, and resume. |
| Escalated: round limit | The author and checker did not converge | Read the latest review or verification, decide, and resume with a directive. |
| Escalated: "unsealed text was appended to the ledger while the turn ran" | Someone (or the role) appended to `ledger.md` during a turn; the engine cannot tell who | Read the quoted text in the escalation. If you wrote it, re-issue it with `directive` (it is safe while a turn runs), then resume. If you did not, treat the role as misbehaving. |
| Escalated: "the fixer moved HEAD" | The fixer committed, reset or rebased on its own | Inspect the extra commits, reset to the recorded HEAD (or keep them deliberately), and resume. Only the engine commits fix rounds. |
| Escalated: "repository metadata changed" | A role edited git config, hooks or excludes, created or moved refs, or flagged files with `update-index --assume-unchanged`/`--skip-worktree` | Undo it (`git update-index --no-skip-worktree <path>`, restore the config), then resume. |
| Escalated: "agent instruction files changed" | A read-only role edited `AGENTS.md`, `CLAUDE.md`, `.github/instructions/...`, or the fixer edited a git-ignored one | Restore the file and resume. Such files steer the next role's harness without reaching the ledger. |
| Escalated: "... failed and had modified the workspace" | A read-only role crashed after writing files | Inspect and restore the tree, then resume. The engine does not retry on top of half-applied edits. |
| `the author side is fixed for the life of a run` | `--author` given to `next`/`run` differs from the side sealed at `init` | Drop `--author`, or start a new run id with `init --author <side>`. |
| `not a git repository` | Both loops need git for their gates | `git init`, commit, and run `init` again. |
| `--action ... is not valid for a debate/verify loop` | Resume actions are `plan`/`review` (debate) and `patch`/`verify` (verify) | Use a valid action. A hand-written invalid action falls back to the default and is noted in the directive's meta. |
| `the step was rejected 3 time(s)` | The role kept returning invalid output (too short, missing keys...) | Read `turns/*.response.md` and the diagnostics. Re-run, or add a directive. Repeated failures usually point to the model or effort, not the engine. |

## Ledger

| Symptom | Cause | Fix |
|---|---|---|
| Exit 4, "content changed after it was sealed" | A sealed entry was edited | `git diff` cannot show it, because runs are ignored. Compare the entry with `turns/` and decide. If the edit is intended: `reseal <kind> <id> --reason "..." --i-understand`; the reseal is recorded. |
| `ledger is locked by another loop process` | Two drivers at once, or a crashed process | Wait, or run `unlock <kind> <id>` if no loop is running. |
| `the ledger advanced since this turn was prepared` | Another driver or a human recorded a turn after `next` | Run `next` again. |
| Exit 4, "the ledger entries this turn was prepared against were rewritten" | A reseal or a replaced ledger file during a turn | Inspect the ledger (`check`), then run `next` again. The reply of that turn is not recorded. |

## Interactive driver

| Symptom | Cause | Fix |
|---|---|---|
| `directive recorded; the prepared turn ... does not include it` | You added a directive after `next` | Expected: the next turn's prompt includes it. Re-run `next` before delegating if the current turn needs it. |
| Turns recorded with `model_pin: agent-profile (unverified)` | The harness chose the subagent's model; the engine could not pin it | Expected for interactive runs. Use headless when the model pin matters. |
| The host agent wants to play the role itself | No subagent capability in this harness | Do not allow it. Switch to headless, or use a harness with subagents. Same-context role play makes the author and the checker the same model. |
