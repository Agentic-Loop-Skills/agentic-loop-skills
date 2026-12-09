# Injecting instructions and context into the loop

Every role prompt is assembled by the engine from fixed sources, so an instruction reaches a model only if it is in
one of them. Choose the narrowest source that fits.

| You want to | Use | Lifetime | Visible to |
|---|---|---|---|
| Teach every turn about the project | `context.files` (e.g. `AGENTS.md`, architecture docs) | Every run | All roles |
| Give every turn live facts | `[[context.commands]]` (CI summary, changed files, schema dump...) | Every run, recomputed per turn | Chosen roles / kinds |
| Set the bar for judgement | `context.contract` (default `.agentic-loop/contract.md`) | Every run | All roles |
| Tune one role permanently | `.agentic-loop/instructions/<role>.md` (`all.md` for every role) | Every run | That role |
| Tell the verifier what evidence the project trusts | `verify.evidence_commands` | Every run | Verifier, fixer |
| Add material to one run | `init --context FILE` (repeatable) | That run (sealed) | All roles |
| Steer one run from the start | `init --note "..."` | That run (sealed directive) | All roles |
| Steer a run in flight | `agentic_loop.py directive <kind> <id> --text "..." [--to ...]` | Rest of the run (sealed) | Targeted roles |
| Steer without the CLI | Append a `## [HUMAN-DIRECTIVE]` block to the ledger **between turns** | Sealed when the next turn is prepared | Targeted roles |
| Answer an escalation and continue | `directive ... --resume [--action ...] --text "<decision>"` | Re-opens the loop and restarts the round budget | Targeted roles |

## Precedence

Inside a prompt, the order is:
1. operating rules
2. human directives
3. requirements
4. loop inputs
5. contract
6. repository and project context
7. history
8. built-in role instructions, then `instructions/all.md`, then `instructions/<role>.md`
9. output contract

How conflicts resolve:
- **Human directives** win over default instructions, but never over the operating rules (no writes for read-only
  roles, no VCS operations for the fixer, no secrets) or the output contract.
- **Project instruction files** refine the built-in role instructions. They are appended after them, so the more
  specific text comes last.

## Directive syntax

Command:

```text
python .agentic-loop/bin/agentic_loop.py directive verify PROJ-142 --to fixer --text "Keep the public signature of parse_seconds unchanged."
python .agentic-loop/bin/agentic_loop.py directive debate PROJ-142 --resume --action review --text "Decision: support only seconds and minutes; hours are out of scope."
python .agentic-loop/bin/agentic_loop.py directive verify PROJ-142 --file notes/ci-findings.md --to checker
```

By hand, append to the end of `.agentic-loop/runs/<id>/<kind>/ledger.md`:

```markdown
## [HUMAN-DIRECTIVE][TO: reviewer, verifier]
The payments service must stay backwards compatible with v2 clients; reject plans that change the wire format.

## [HUMAN-DIRECTIVE][RESUME: patch]
Decision on the blocking question: use the existing retry helper; do not add a new one.
```

- `TO` targets: `all` (the default), `author`, `checker`, `planner`, `reviewer`, `closer`, `verifier`, `fixer`,
  `resolver`. An unknown target widens the directive to `all`, so a typo never silently drops it.
- `RESUME` re-opens an accepted or escalated loop. The optional action is:
  - debate: `plan` (the default: revise) or `review` (re-review the same plan);
  - verify: `patch` or `verify`. The default is `patch` when the last verification requested changes, otherwise
    `verify`.
- Do not edit sealed entries. Only append, and only between turns: the engine seals your block when it prepares the
  next turn. A block that appears while a role turn is running is quarantined and the loop escalates, because the
  engine cannot tell whether you or the role wrote it. Use the `directive` command when a turn may be running.
- Directive text is redacted like everything else. A resume action that does not fit the loop (for example
  `patch` in a debate) is ignored in favour of the default action; the `directive` command refuses it outright.

## Context commands

```toml
[[context.commands]]
name = "Open CI failures for this branch"
run = ["python", "scripts/ci_failures.py", "--branch", "HEAD", "--work-item", "{id}"]
roles = ["checker"]
kinds = ["verify"]
timeout_seconds = 90
max_chars = 6000
```

- Commands run from the repository root with no shell. Output is redacted, bounded, and labelled with the exit code.
- A failing command does not stop the loop; the role sees the failure.
- Keep them fast and side-effect free. Read-only roles' gates also apply to anything these commands write.

## What not to inject

- Secrets. Every model sees the prompt, and the ledger keeps it.
- Instructions that conflict with the role isolation. They are ignored, and a role that follows them trips the
  gates.
- Entire documentation trees. Use `context.files` for the few documents that matter, and let roles read the rest
  on demand.
