# Setup interview

Ask these questions in four batches. For each one, show the recommended default and a one-line reason drawn from
what you detected in step 2. A user who answers "defaults" accepts every recommended value in that batch. Record the
answers in the answers object ([answers-schema.md](answers-schema.md)); the field each question fills is shown in
brackets.

When your harness has a structured question tool (VS Code `askQuestions`, Claude Code `AskUserQuestion`, ...), use it:
at most four questions per call, the recommended option first and labelled "(Recommended)". Otherwise ask in chat
with numbered options and wait for the answer.

---

## Batch 1: Where and how the loop runs

**Q1. Which agent tools should discover the skills?** [`harnesses`, multi-select]
- GitHub Copilot (VS Code agent mode, Copilot CLI, Copilot cloud agent): installs to `.github/skills/`
- Claude Code: installs to `.claude/skills/`
- OpenAI Codex: installs to `.agents/skills/`

Recommended: the tool you are running in, plus any other tool the team uses. Some Copilot surfaces also read
`.claude/skills/` and `.agents/skills/`. When several are selected, the audit reports the duplicate copies and
confirms they are identical.

**Q2. Install scope?** [`scope`]
- Project (Recommended): skill folders are committed to the repository and shared with everyone who clones it.
- Personal: skill folders go to your home directory (`~/.copilot/skills`, `~/.claude/skills`, `~/.agents/skills`)
  and apply to all your repositories.

Either way, the runtime (`.agentic-loop/`: engine, config, ledgers) is per repository.

**Q3. How should model turns run?** [`driver`]
- Headless (Recommended when a model CLI is installed): the engine runs one non-interactive CLI turn per role. Models
  are pinned by explicit flags, and tool deny-rules are enforced by the CLI. The loop runs unattended. Needs Copilot
  CLI, Claude Code or Codex on this machine.
- Interactive: you (the host agent) delegate each turn to a role subagent. This works in VS Code chat and in the
  Copilot cloud agent. Model pinning relies on the harness honouring the agent profile's `model`, so the ledger
  records those turns as "unverified".

**Q4. Which tools should get role agent profiles?** [`agents.formats`]
- copilot: `.github/agents/loop-<role>-<side>.agent.md`. Used by Copilot subagents and by headless Copilot
  (`--agent`, which applies the role's tool restrictions).
- claude: `.claude/agents/loop-<role>-<side>.md`. Used by Claude Code subagents.

Recommended: matches Q1 (Codex has no agent profiles; with Codex use the headless driver).

## Batch 2: The two independent models

The loop's core guarantee is that the model checking the work is not the model that produced it. Each side has a
name, a backend (which CLI runs it) and an exact model id.

**Q5. Side names?** [keys of `sides`]
Recommended: name each side after its model family (for example `claude` and `gpt`). Then `/debate 142 gpt` reads
naturally ("gpt authors, the other side reviews"). The defaults `alpha`/`beta` work too. Lowercase letters, digits and
hyphens only.

**Q6. Backend and model for each side?** [`sides.<name>.backend`, `sides.<name>.model`]
- Backend: `copilot` (one Copilot login gives access to several vendors' models), `claude` or `codex`.
- Model: the exact id the backend accepts. Ask the user; never guess. For Copilot, `copilot --help` and `/model` in
  an interactive Copilot CLI session list the available ids. Different vendors per side are strongly recommended.
  The installer refuses identical models unless `allow_same_model` is set, and you must explain why that weakens the
  loop before setting it.
- Optional: reasoning effort [`sides.<name>.effort`], used by the Claude (`--effort`) and Codex backends.
- Optional: `agent_model`, when agent profiles need a different spelling of the model than the CLI flag.

**Q7. Which side authors by default?** [`author`]
The author plans revisions, fixes and writes closures. The other side reviews and verifies. Users can swap it per run
(`/debate <id> <side>`). Recommended: the side whose model is strongest at implementation.

## Batch 3: Hand-off and git

**Q8. Where do the upstream skills leave their output?** [`handoff.requirements`, `handoff.plan`, `handoff.build_notes`]
Path templates relative to the repository root, with `{id}` for the work id, e.g. `docs/specs/{id}/requirements.md`.
Use what you learned from the requirements, plan and build skills' SKILL.md. Leave a value empty when the skill only
answers in chat: debate/verify then save that output verbatim at run time.

**Q9. Git rules?** [`git.base_ref`, `git.protected_branches`, `git.commit_trailer`, `git.commit_runs`]
- Base branch the work merges into. Recommended: the detected default branch (e.g. `origin/main`).
- Protected branches where fixer turns must never run. Recommended: `main`, `master` plus the detected default.
- Optional commit trailer for fix-round commits (e.g. `Co-authored-by: Agentic Loop <loop@example.invalid>`).
  Recommended: none. Fix commits use your git identity.
- Commit run ledgers as an audit trail? Recommended: no. Ledgers stay under the git-ignored `.agentic-loop/runs/`.

## Batch 4: What the models are told

**Q10. Contract?** [`context.contract`]
- Default (Recommended): install the generic change contract (`.agentic-loop/contract.md`): name the rule as an
  invariant, change the owning layer minimally, trace requirements to evidence. You can edit it afterwards.
- Existing document: give the path of your project's rules (for example a section file of AGENTS.md).
- None.

**Q11. Always-injected context files?** [`context.files`]
Recommended: the detected agent-instruction and architecture docs (`AGENTS.md`, `.github/copilot-instructions.md`,
`CONTRIBUTING.md`, `docs/ARCHITECTURE.md`). Small files are inlined; large ones are listed for the role to read.
Optional context commands [`context.commands`] inject command output (for example a CI summary script).

**Q12. Evidence commands?** [`verify.evidence_commands`]
The commands the verifier should run as executable evidence, and the fixer as validation. Recommended: the detected
test and lint commands (e.g. `npm test`, `pytest -q`, `make check`).

**Q13. Limits?** [`limits`]
Recommended: `max_rounds` 10, `min_review_chars` 600, `max_attempts` 3, `turn_timeout_minutes` 30.

**Q14. Document the hook points for other agents?** [`hook_docs.append_to`]
Appends one marked block explaining when to run debate and verify, and how to steer them.
- `AGENTS.md` (Recommended when it exists)
- `.github/copilot-instructions.md`
- `CLAUDE.md`
- None

---

After the interview: write the answers file, show it, confirm, dry-run, install, audit (SKILL.md steps 4-7).
