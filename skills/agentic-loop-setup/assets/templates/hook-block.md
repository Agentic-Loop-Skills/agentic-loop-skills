## Agentic loop (debate + verify)

This repository uses the agentic loop. It plugs into the delivery flow at two fixed points:

1. **After the plan skill, before building:** run the `debate` skill on the work item. An independent reviewer model
   challenges the plan until it approves it (or a human must decide). Build from the accepted plan it produces at
   `.agentic-loop/runs/<id>/debate/artifacts/accepted-plan.md`.
2. **After the build phase, before landing:** run the `verify` skill. An independent verifier model checks the
   implementation with executable evidence; the author model fixes what it finds, one committed round at a time.

Rules for every agent working here:

- Do not edit files under `.agentic-loop/` (config, contract, engine, ledgers) unless the user asks you to.
- Steer a running loop only through directives: `python .agentic-loop/bin/agentic_loop.py directive <debate|verify> <id> --text "..."`.
- A loop that reports `HUMAN_REVIEW_NEEDED` waits for the user's decision; do not resume it on your own judgement.
- Check the installation with the `agentic-loop-audit` skill.
