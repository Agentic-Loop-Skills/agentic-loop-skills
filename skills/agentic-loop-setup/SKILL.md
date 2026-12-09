---
name: agentic-loop-setup
description: Installs, configures, upgrades, repairs or uninstalls the agentic loop skill pack (debate + verify) in a repository. Interviews the user about harnesses (GitHub Copilot, Claude Code, Codex), install scope, driver, the two independent models, hand-off from the requirements/plan/build skills, git rules, contract, context and evidence commands, then installs deterministically and audits the result. Use when the user says "install these skills", "set up the debate/verify loop", "configure the agentic loop", "change the loop's models", or "uninstall the loop".
argument-hint: "[install|reconfigure|upgrade|repair|uninstall] [--root PATH]"
license: MIT
compatibility: Requires Python 3.11+ and git. Run it from an agent with shell access (Copilot agent mode or CLI, Claude Code, Codex).
metadata:
  pack: agentic-loop
  version: "1.0.0"
---

# Agentic Loop Setup

Install the agentic loop into a repository by interviewing the user and then running the engine's deterministic
installer. You decide nothing silently. Every choice is either an answer from the user or a stated, recommended
default the user accepted. You never copy or edit the installed files by hand: the installer places them, records
their hashes, and refuses to overwrite local edits unless the user approves `--force`.

Paths used below:
- `SETUP_DIR`: the directory containing this `SKILL.md`.
- `PACK_SKILLS`: the directory holding the four pack skills (`debate`, `verify`, `agentic-loop-setup`,
  `agentic-loop-audit`). When this skill runs from a cloned pack, that is `<pack>/skills`. When it is already
  installed, it is the parent of `SETUP_DIR`.
- `INSTALLER`: `python SETUP_DIR/assets/engine/agentic_loop.py` (use `py -3` on Windows if needed).

## Input

Parse the request for a mode and an optional `--root PATH`:

| Mode | When |
|---|---|
| `install` (default) | No `.agentic-loop/config.toml` in the target repository. |
| `reconfigure` | Change answers (models, driver, hand-off...). Interview again, pre-filled from `.agentic-loop/setup-answers.json`. |
| `upgrade` | A newer pack is available: reinstall with the saved answers. |
| `repair` | The audit reported drift or missing files: reinstall with the saved answers. |
| `uninstall` | Remove the managed files. Config, contract, instructions and runs are kept. |

If the target already has a config and the user said only "install", ask which of reconfigure, upgrade or repair
they mean.

## Steps

1. **Locate the pieces.**
   - Target repository: `--root`, otherwise the current workspace's git root. Confirm it with the user when the
     workspace is the pack itself or holds several repositories. It must be a git repository: both loops compare git
     state around every role turn. If it is not one, say so and ask the user to `git init` and commit first.
   - `PACK_SKILLS` must contain all four skills. If any is missing, stop and ask where the pack is (a clone, or the
     folder the user downloaded).

2. **Detect, do not ask, what you can observe.** Collect these facts before the interview and use them to propose
   defaults:
   - **Python:** `python --version` (3.11+ required).
   - **Model CLIs:** `copilot --version`, `claude --version`, `codex --version` (installed or not).
   - **Your own harness:** which product you are running in.
   - **Existing installs:** existing `.agentic-loop/`; existing skill folders `.github/skills`, `.claude/skills` and
     `.agents/skills`, including any skills already named `debate` or `verify`, which would conflict.
   - **Upstream skills:** requirements, plan and build skills in those folders (names containing `require`, `spec`,
     `plan` or `build`). Read their SKILL.md to learn where they save their output.
   - **Default branch:** `git symbolic-ref --short refs/remotes/origin/HEAD`, or the current upstream.
   - **Test and lint commands:** from `package.json` scripts, `Makefile`, `pyproject.toml`, `justfile`,
     `Cargo.toml` or `go.mod`.
   - **Context documents:** existing `AGENTS.md`, `.github/copilot-instructions.md`, `CLAUDE.md`, `CONTRIBUTING.md`,
     architecture docs.

3. **Interview.** Follow [references/interview.md](references/interview.md) exactly:
   - The questions come in four short batches.
   - Each question shows the recommended default and the reason for it.
   - The user can answer "defaults" for any batch.
   - Use your harness's structured question tool when it has one. Otherwise ask in chat with numbered options.
   - Never skip the models question: the two sides must be different models, and only the user knows which models
     their account can use.

4. **Write the answers.** Build the answers object described in
   [references/answers-schema.md](references/answers-schema.md). Save it to `<root>/.agentic-loop/setup-answers.json`,
   show it to the user, and ask for confirmation.

5. **Dry run.** Run `INSTALLER --root <root> install --answers <root>/.agentic-loop/setup-answers.json --skills-source PACK_SKILLS --dry-run`
   and show the planned actions.
   - If the installer reports that files were modified locally or already exist (e.g. another `debate` skill, or an
     edited config), show each one and ask the user. Rerun with `--force` only if they approve. The config is backed
     up before it is replaced.

6. **Install.** Run the same command without `--dry-run`. Upgrade and repair use the saved answers file unchanged.
   Uninstall is `INSTALLER --root <root> install --uninstall` (add `--dry-run` first to show what it would do). It
   removes unmodified managed files and the marked `.gitignore` and hook-point blocks, keeps modified files (still
   listed in `install-state.json`), and leaves the config, answers, contract, instructions and runs in place.

7. **Audit.** Run the `agentic-loop-audit` skill, or directly `python <installed audit dir>/scripts/audit.py --root <root>`.
   Fix every FAIL before reporting success, re-running `repair` when it says so. Offer the optional live probe
   (`python .agentic-loop/bin/agentic_loop.py doctor --probe`). It costs one model request per side, so ask first.

8. **Report and hand over.** Report:
   - what was installed and where;
   - the two sides (backend, model) and which side authors by default;
   - the driver;
   - the hand-off paths.

   Then give the next steps:
   - reload the harness so it discovers the new skills and agents (VS Code: reload the window; Copilot CLI and
     Claude Code: restart the session);
   - commit the installed files (`.agentic-loop/` except `runs/`, the skill folders, and the agent profiles);
   - use the loop: `/debate <id>` after the plan skill, `/verify <id>` after the build.

## Rules

- Do not invent model ids. Ask the user, and offer to verify them with the probe.
- Do not set `allow_same_model` unless the user explicitly accepts a weaker loop after being told why.
- Do not write credentials anywhere. The loop uses each CLI's own login, never keys in config.
- Do not edit the target's existing skills, agents or docs. The installer only appends one marked block, and only
  when the user picked a hook-docs target.
- Re-running setup is safe: managed files whose content matches are left alone. Files the user created
  (`contract.md`, `instructions/*.md`) are created once and never overwritten.
