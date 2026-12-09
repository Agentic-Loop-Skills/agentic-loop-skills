<!--
Project instructions for EVERY loop role (planner, reviewer, closer, verifier, fixer, resolver).
Anything you write below (outside this comment) is appended to every role's prompt under "Your instructions".
Role-specific files (planner.md, reviewer.md, verifier.md, fixer.md, closer.md, resolver.md) are appended after this.

Good uses: architecture facts the loop keeps getting wrong, naming conventions, "never touch X", where tests live,
how to run the app locally. Keep it short; long references belong in [context] files in config.toml.

For one-off steering of a single run, use a directive instead:
  python .agentic-loop/bin/agentic_loop.py directive <debate|verify> <id> --text "..."
-->
