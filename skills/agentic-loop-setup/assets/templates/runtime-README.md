# .agentic-loop

Runtime for the `debate` and `verify` skills. Managed by the `agentic-loop-setup` skill.

| Path | What | Edit? |
|---|---|---|
| `bin/agentic_loop.py` | The engine (state machine, ledger, prompts, gates, headless driver). | No: reinstall to upgrade. |
| `config.toml` | Sides, models, backends, limits, git rules, context sources. | Yes, then run `doctor`. |
| `contract.md` | Rules every plan, review, patch and verification is judged against. | Yes. |
| `instructions/*.md` | Per-role prompt additions (`all.md`, `planner.md`, `reviewer.md`, ...). | Yes. |
| `runs/<id>/<debate|verify>/` | Sealed ledger, prompts, replies, diffs, artifacts. Git-ignored by default. | Only by appending directives, between turns (or use `directive`). |
| `install-state.json` | Hashes of managed files, used to detect local edits on reinstall. | No. |

Common commands (run from the repository root):

```text
python .agentic-loop/bin/agentic_loop.py doctor                 # check the installation
python .agentic-loop/bin/agentic_loop.py status debate <id>     # ledger summary and next action
python .agentic-loop/bin/agentic_loop.py run debate <id>        # drive a loop headlessly
python .agentic-loop/bin/agentic_loop.py directive verify <id> --text "..." [--to fixer] [--resume]
python .agentic-loop/bin/agentic_loop.py install-agents         # regenerate role agents after model changes
```

Exit codes: 0 accepted/ok, 1 failure, 2 usage/config, 3 escalated to a human, 4 ledger integrity, 5 reply rejected.
