# Agentic Loop Skills

**Debate** and **verify**: two adversarial, two-model loops for agentic development. They run as
[Agent Skills](https://agentskills.io) in **GitHub Copilot** (VS Code agent mode, Copilot CLI, the Copilot cloud
agent), **Claude Code** and **OpenAI Codex**.

```text
 requirements ──► plan ──► ┌───────────┐ ──► build ──► ┌───────────┐ ──► land
 (your skill)  (your skill)│  debate   │  (your skill) │  verify   │
                           │ plan ⇄    │               │ verify ⇄  │
                           │ review    │               │ fix+commit│
                           └───────────┘               └───────────┘
                      accepted-plan.md            verified-resolution.md
```

- **debate** runs right after your plan skill. A second, independent model reviews the plan against the
  requirements and your project contract. The author model revises until the reviewer approves, or until the loop
  stops for a human decision.
- **verify** runs right after your build phase. An independent model verifies the implementation and must show
  executable evidence. When it finds problems, the author model fixes them, the engine commits each round, and the
  loop repeats until the work is verified or escalated.

You keep your own requirements, plan and build skills; the loops plug in between them. Two more skills install and
check the pack:

| Skill | Purpose |
|---|---|
| [`debate`](skills/debate/SKILL.md) | Plan ⇄ review loop. Output: an accepted plan. |
| [`verify`](skills/verify/SKILL.md) | Verify ⇄ fix loop with evidence. Output: a verified, committed resolution. |
| [`agentic-loop-setup`](skills/agentic-loop-setup/SKILL.md) | Interview-driven install, reconfigure, upgrade, repair and uninstall. |
| [`agentic-loop-audit`](skills/agentic-loop-audit/SKILL.md) | Proves each harness discovers the pack and the runtime is healthy. |

## Install

Clone the pack anywhere on your machine:

```text
git clone https://github.com/Agentic-Loop-Skills/agentic-loop-skills.git
```

Then open the repository you want the loop in, with an agent that has shell access (Copilot agent mode or CLI,
Claude Code, Codex), and say:

> Install the agentic loop skills from `<path to the clone>`.

The agent follows [INSTALL.md](INSTALL.md):
1. It detects your environment.
2. It asks four short batches of questions: harnesses and scope; the two models; hand-off paths and git rules; the
   contract and context.
3. It shows you the answers and a dry run, installs, and audits the result.

Nothing is installed until you confirm the dry run.

To install without an agent, write an answers file
([schema](skills/agentic-loop-setup/references/answers-schema.md)) and run:

```text
python skills/agentic-loop-setup/assets/engine/agentic_loop.py --root <your repo> install --answers answers.json
python skills/agentic-loop-audit/scripts/audit.py --root <your repo>
```

**Requirements:**
- Python 3.11+ and git in the target repository.
- For the recommended *headless* driver, one or more model CLIs: GitHub Copilot CLI (`copilot`), Claude Code
  (`claude`) or Codex (`codex`).
- The *interactive* driver needs no CLI: the host agent delegates each turn to a role subagent.

## Use

```text
/debate PROJ-142            # after your plan skill wrote the plan
/verify PROJ-142            # after the build is committed on a work branch
/debate PROJ-142 gpt        # swap which side authors for this run
```

Each loop ends in one of three ways:
- **ACCEPTED:** `.agentic-loop/runs/<id>/debate/artifacts/accepted-plan.md` (debate) or
  `.agentic-loop/runs/<id>/verify/artifacts/verified-resolution.md` (verify).
- **ESCALATED:** a human decides, e.g. answers the reviewer's blocking question, and resumes with a directive.
- **FAILED:** the step failed after all its attempts. The ledger is unchanged, so re-run it.

## Why it works: the principles

The loop is built so that a model's judgement is used only where judgement is needed. Every rule is owned by
deterministic code. In short (full rationale in [docs/PRINCIPLES.md](docs/PRINCIPLES.md)):

1. **Requirements are the root.** Acceptance criteria are extracted at the start and must be traced through the plan
   to evidence.
2. **Two independent models.** One side authors, the other checks. They must be different models, ideally from
   different vendors. Models and effort are pinned explicitly, never inherited from ambient config.
3. **The ledger is the only shared state.** Every turn reads it and appends to it. The next action is a pure
   function of the ledger, so any run can be resumed, by any driver, at any time. The ledger is hash-sealed, so
   edited evidence is detected.
4. **Name the rule as an invariant.** Plans and changes state an invariant that, once broken, reproduces the
   problem, and the layer responsible for it. The fix changes that layer minimally; surplus scope moves to separate work.
5. **Substance and evidence gates.** Reviews have a substance floor and structured verdicts (no vague approvals).
   VERIFIED requires executed evidence, or a named deferred check, plus a result for every acceptance criterion.
6. **Role isolation.**
   - Reviewers and verifiers must leave the workspace unchanged; the engine compares git state, dirty-file
     contents, agent instruction files and repository metadata around each of their turns.
   - The fixer must not commit, switch branches, hide edits from git, or touch the loop's own files; a violation
     escalates. These checks detect misbehaviour after the turn. They are not a sandbox: use each CLI's sandbox or
     deny flags for that.
   - The engine commits every fix round on a non-protected branch.
7. **Bounded, informed retries and first-class escalation.** A rejected reply is retried with the exact diagnostic.
   BLOCKED, the round limit and gate violations stop for a human. Humans steer with directives.

## Inject your own instructions and context

| Scope | Mechanism |
|---|---|
| Every turn | `context.files` (e.g. `AGENTS.md`), `[[context.commands]]` output, the contract file |
| Every turn of one role | `.agentic-loop/instructions/<role>.md` (`all.md` for every role) |
| One run | `--note`, `--context FILE` at init; `agentic_loop.py directive <kind> <id> --text "..." [--to reviewer]` |
| By hand | Append `## [HUMAN-DIRECTIVE][TO: fixer]` + text to the end of the run's ledger |
| Resume after escalation | `directive ... --resume [--action plan|review|patch|verify] --text "<decision>"` |

Details, precedence and examples: [docs/CONTEXT-INJECTION.md](docs/CONTEXT-INJECTION.md).

## Drivers: which one for Copilot?

- **Headless (recommended).** The engine runs `copilot -p --agent loop-<role>-<side> --model <pinned> --no-ask-user -s
  --deny-tool …` once per turn. Copilot CLI is the Copilot surface that gives an unattended turn with an explicit
  model and enforced tool deny-rules, the same guarantees a cross-model orchestrator needs. One Copilot login gives
  both sides different vendors' models.
- **Interactive (fallback).** In VS Code chat or the Copilot cloud agent, where a long-running command is not
  practical, the host agent delegates each turn to a role custom agent. Every transition still goes through the
  engine (`next` / `record`), so gates cannot be skipped. Model pinning then depends on the harness honouring the
  agent profile, and the ledger marks those turns `model_pin: agent-profile (unverified)`.

## Documentation

| Document | For |
|---|---|
| [INSTALL.md](INSTALL.md) | Agents installing the pack (the install protocol), and humans installing by hand |
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | Engine, ledger format, state machines, drivers, gates, exit codes |
| [docs/CONFIGURATION.md](docs/CONFIGURATION.md) | Every `config.toml` key; adding a backend |
| [docs/CONTEXT-INJECTION.md](docs/CONTEXT-INJECTION.md) | All the ways to steer the loop |
| [docs/PRINCIPLES.md](docs/PRINCIPLES.md) | Each rule, and the failure it prevents |
| [docs/TROUBLESHOOTING.md](docs/TROUBLESHOOTING.md) | Symptoms and fixes |

## Repository layout

```text
skills/
  debate/SKILL.md
  verify/SKILL.md
  agentic-loop-setup/
    SKILL.md
    references/        interview.md, answers-schema.md
    assets/engine/     agentic_loop.py  (the engine; installed to .agentic-loop/bin/)
    assets/templates/  config.toml, contract.md, instructions/*.md, hook-block.md, runtime-README.md
  agentic-loop-audit/
    SKILL.md
    scripts/audit.py
docs/            architecture, configuration, context injection, principles, troubleshooting
tests/           unittest suite with a scriptable fake model CLI
pack.json        machine-readable pack metadata
```

## Developing the pack

```text
python -m unittest discover -s tests       # engine, installer and audit tests (no model calls)
python skills/agentic-loop-audit/scripts/audit.py --pack .
```

When you change behaviour, bump the version in all of these together; the tests enforce it:
- `ENGINE_VERSION` in the engine;
- `metadata.version` in every `SKILL.md`;
- `version` in `pack.json`.

## License

MIT. See [LICENSE](LICENSE). Installed copies keep the notice through each skill's `license` field and
the SPDX headers in the scripts.
