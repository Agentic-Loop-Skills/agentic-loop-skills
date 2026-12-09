# Installing the agentic loop skills

This file is the install protocol. **Agents: when a user asks you to install these skills (or "the agentic loop",
"debate and verify"), follow the protocol below.** Humans can follow it too, or use the manual path at the end.

## Protocol for agents

1. **Identify the pack.** The pack root is the directory containing this `INSTALL.md`. Its `skills/` folder holds
   four skills: `debate`, `verify`, `agentic-loop-setup`, `agentic-loop-audit`. Read `pack.json` for the version and
   requirements.

2. **Identify the target repository.** This is the repository the user wants the loop in, usually the workspace
   you are working in. It is never the pack itself. If it is unclear, ask.

3. **Load the setup skill and follow it.** Read `skills/agentic-loop-setup/SKILL.md` and execute its Steps with:
   - `PACK_SKILLS` = `<pack root>/skills`
   - `SETUP_DIR` = `<pack root>/skills/agentic-loop-setup`
   - target `--root` = the target repository

   That skill:
   - detects the environment (Python, model CLIs, existing skills, upstream requirements/plan/build skills, test
     commands);
   - interviews the user with [skills/agentic-loop-setup/references/interview.md](skills/agentic-loop-setup/references/interview.md);
   - writes the answers file, shows it, dry-runs the installer, installs, and runs the audit.

4. **Do not improvise.** In particular:
   - Do not copy skill folders, edit config, or generate agent files by hand. The installer does all of that,
     records hashes, and protects local edits.
   - Do not guess model ids; ask.
   - Do not skip the dry run or the audit.

5. **Finish** with the setup skill's report, then tell the user to reload their harness so it discovers the new
   skills and agents.

### Rules that hold throughout

- Ask before anything that costs money or touches remote systems. The live probe calls each model once; the smoke
  run takes about 2-4 model turns.
- The installer refuses to overwrite modified files or foreign skills with the same name. Show the user each
  conflict; use `--force` only with their approval.
- Never write credentials into any file. Each model CLI uses its own login.

## Installing from GitHub with `gh skill`

`gh skill` (GitHub CLI 2.90+, public preview) can fetch the skills from the published pack:

```text
gh skill preview Agentic-Loop-Skills/agentic-loop-skills agentic-loop-setup
gh skill install Agentic-Loop-Skills/agentic-loop-skills agentic-loop-setup   # repeat for debate, verify, agentic-loop-audit
```

Then run the `agentic-loop-setup` skill in the target repository. `gh skill` places the skill folders; the setup
skill still creates the runtime (`.agentic-loop/`), the config and the role agents. When asked for the pack, point
it at the installed skills folder; the first install from such a copy shows a warning, because the installer has no
record to compare it with. Later reinstalls from an installed copy are refused if it was modified. Inspect skills before installing them: skills can contain instructions and scripts.

## Manual install (no agent)

1. Copy the example from [answers-schema.md](skills/agentic-loop-setup/references/answers-schema.md) to `answers.json`
   and edit it. At minimum set `harnesses`, and both `sides` with a backend and an exact model id each; the two
   models must differ. The installer keeps a normalised copy at `.agentic-loop/setup-answers.json`;
   upgrade, repair and reconfigure start from that copy.
2. Dry run, then install:

   ```text
   python skills/agentic-loop-setup/assets/engine/agentic_loop.py --root <repo> install --answers answers.json --dry-run
   python skills/agentic-loop-setup/assets/engine/agentic_loop.py --root <repo> install --answers answers.json
   ```
3. Audit, optionally with one model call per side:

   ```text
   python skills/agentic-loop-audit/scripts/audit.py --root <repo> [--probe]
   ```
4. Commit the installed files: `.agentic-loop/` (except `runs/`), the skill folders, and the agent profiles.

## What gets installed

| Path (project scope) | Contents | Managed |
|---|---|---|
| `.github/skills/<4 skills>/` (Copilot) | Skill folders | yes |
| `.claude/skills/<4 skills>/` (Claude Code) | Skill folders | yes |
| `.agents/skills/<4 skills>/` (Codex) | Skill folders | yes |
| `.github/agents/loop-<role>-<side>.agent.md` | Copilot role agents (tools and model per role and side) | yes, generated from config |
| `.claude/agents/loop-<role>-<side>.md` | Claude Code role subagents | yes, generated from config |
| `.agentic-loop/bin/agentic_loop.py` | The engine | yes |
| `.agentic-loop/config.toml` | Your configuration (backed up before any replacement) | rendered from answers |
| `.agentic-loop/contract.md`, `instructions/*.md` | Yours to edit. Created once, never overwritten | no |
| `.agentic-loop/setup-answers.json`, `install-state.json` | Answers and the managed-file hashes | yes |
| `.gitignore` block | Ignores `.agentic-loop/runs/`, locks and config backups | marked block |
| Optional block in `AGENTS.md` / copilot-instructions / `CLAUDE.md` | When to run debate and verify | marked block |

Personal scope puts the skill folders under `~/.copilot/skills`, `~/.claude/skills` or `~/.agents/skills` instead.
The runtime and agents stay in the repository.

## Upgrade, repair, uninstall

Use the `agentic-loop-setup` skill with `upgrade`, `repair` or `uninstall`. By hand, run the installer with the saved
answers (`.agentic-loop/setup-answers.json`), or uninstall with `install --uninstall` (preview with `--dry-run`).
Uninstall removes unmodified managed files and the marked blocks. It keeps modified files, which stay listed in
`install-state.json`, and it leaves the config, answers, contract, instructions and runs; delete `.agentic-loop/`
to remove those.
