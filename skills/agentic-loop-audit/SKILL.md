---
name: agentic-loop-audit
description: Audits and discovers the agentic loop installation (debate + verify) in a repository. Confirms each chosen harness (GitHub Copilot, Claude Code, Codex) can discover the skills and role agents, validates skill frontmatter, detects shadowing duplicates, foreign same-name skills, version skew and edited managed files, then checks config, model independence, backends, agent profiles and ledger integrity. Use after setup or upgrades, when /debate or /verify does not appear or misbehaves, or when asked to check, diagnose or verify the loop installation.
argument-hint: "[--root PATH] [--probe] [smoke]"
license: MIT
compatibility: Requires Python 3 for the discovery checks and Python 3.11+ for the engine checks.
metadata:
  pack: agentic-loop
  version: "1.0.0"
---

# Agentic Loop Audit

Prove that the agentic loop is installed so that it works. That means three things:

1. **Discovery:** each harness the user chose can find the skills and role agents.
2. **Configuration:** the engine's configuration is sound, including the two models being independent.
3. **Runtime:** optionally, the model backends answer.

Report every finding with its fix. This skill only reads, unless the user agrees to the probe or the smoke run.

`AUDIT` is `python <directory of this SKILL.md>/scripts/audit.py` (use `py -3` on Windows if needed).

## Steps

1. **Static audit.** Run `AUDIT --root <repository root>` (add `--json` if you want to parse it). It checks:
   - **Install record:** `.agentic-loop/install-state.json` exists, with the chosen harnesses and scope.
   - **Discovery paths:** every chosen harness's skill folder holds all four skills. Copilot reads `.github/skills`
     (some Copilot surfaces also read `.claude/skills` and `.agents/skills`); Claude Code reads `.claude/skills`;
     Codex reads `.agents/skills`; personal scope uses the home-directory equivalents.
   - **Frontmatter:** valid per the Agent Skills specification. In particular, the name must match the folder,
     otherwise harnesses silently skip the skill.
   - **Shadowing:** the same skill visible to one harness from several folders (fine while identical, a failure
     when they differ).
   - **Conflicts:** foreign skills named `debate` or `verify`.
   - **Versions:** every skill matches the installed engine.
   - **Managed files:** none modified or missing since install, every install-state entry points inside the
     repository or a personal skill folder, and the hook-point block is present.
   - **Engine `doctor`:** config, model independence, backend executables, agent profiles in sync with config, runs
     directory git-ignored, base branch, contract and context files, ledger integrity.

2. **Self-discovery (you, not the script).** The script sees files; only you can see what your harness actually
   loaded.
   - Look at the skills your harness made available to you in this session. Confirm that `debate`, `verify`,
     `agentic-loop-setup` and `agentic-loop-audit` are listed.
   - If the driver is interactive, confirm that you can delegate to the role agents
     (`loop-planner-<side>`, `loop-reviewer-<side>`, `loop-verifier-<side>`, `loop-fixer-<side>`).

   If the files pass the script but are not loaded:
   - reload the harness (VS Code: reload the window; Copilot CLI and Claude Code: restart the session; Copilot CLI
     loads hand-made agents only after a restart);
   - confirm you opened the repository root, not a subfolder;
   - for personal installs, check that the harness reads that home-directory folder.

   Ask the user to confirm that `/debate` and `/verify` appear when they type `/` in their chat.

3. **Live probe (optional; ask first).** `AUDIT --root <root> --probe` makes each side's backend answer one tiny
   prompt (one model request per side). This confirms authentication, that the model ids are valid, and that the
   flags work. A failing probe names the side, the backend and the CLI's error.

4. **Smoke run (optional; only when the user passes `smoke` or asks for one; about 2-4 model turns).** This is a
   step you perform, not a script flag. Run a throwaway debate end to end:
   1. Write `.agentic-loop/runs/audit-smoke/inputs/requirements.md` containing a one-line goal and one acceptance
      criterion `- [ ] AC-1: ...`.
   2. Write `.agentic-loop/runs/audit-smoke/inputs/plan.md` containing a three-line plan.
   3. Run `python .agentic-loop/bin/agentic_loop.py init debate audit-smoke --requirements <req> --plan <plan>`.
   4. Run `python .agentic-loop/bin/agentic_loop.py run debate audit-smoke --max-steps 2`. Use the interactive
      procedure from the `debate` skill if the driver is interactive.
   5. Confirm that a sealed `AI-REVIEW` entry exists (`status debate audit-smoke`), then delete
      `.agentic-loop/runs/audit-smoke/`.

5. **Report.** List each FAIL and WARN with its fix, then give the overall verdict (OK / FAILED). Most fixes are a
   re-run of the `agentic-loop-setup` skill:
   - **repair** for missing or drifted files, or out-of-sync agents;
   - **upgrade** for version skew;
   - **reconfigure** for model or backend changes.

   Never "fix" a finding by editing managed files, resealing a ledger, or setting `allow_same_model` without the
   user's decision.

## Reading the results

| Finding | Usual cause | Fix |
|---|---|---|
| `discovery.<harness>` FAIL | Skills installed for another harness, or deleted | setup → repair, or reconfigure the harness list |
| `skill.* name does not match its folder` | Folder renamed by hand | Restore the folder name |
| `shadowing.* DIFFERENT copies` | Old copy in another folder the same harness reads | Remove the stale copy, or re-run setup |
| `versions` FAIL | Skills upgraded without the engine, or the reverse | setup → upgrade |
| `engine.config.independence` FAIL | Both sides use the same model | setup → reconfigure with two different models |
| `engine.config.backend.*.executable` | CLI not installed or not on PATH | Install it, or switch the driver to interactive |
| `engine.agents.*` out of sync | Models changed in config | `python .agentic-loop/bin/agentic_loop.py install-agents` |
| `engine.runs.gitignored` WARN | Ledgers would show up in diffs | Add `.agentic-loop/runs/` to `.gitignore` |
| `engine.ledger.*` WARN | A sealed ledger entry was edited (that run stops; the installation is fine) | Inspect it. Only the user decides on `reseal` |
