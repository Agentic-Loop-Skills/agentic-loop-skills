# Agent guidance for this repository

This repository is a **skill pack**, not an application: the agentic loop (`debate` + `verify`), with its setup and
audit skills.

- **Asked to install these skills into a project?** Follow [INSTALL.md](INSTALL.md). It hands over to
  `skills/agentic-loop-setup/SKILL.md`, which interviews the user and runs the deterministic installer. Never copy
  the files by hand.
- **Asked to change the pack?**
  - All executable logic lives in `skills/agentic-loop-setup/assets/engine/agentic_loop.py` (Python 3.11+, standard
    library only) and `skills/agentic-loop-audit/scripts/audit.py`. The skills only drive them.
  - Keep each `SKILL.md` under 500 lines and its `description` under 1024 characters (Agent Skills spec). The folder
    name must equal the `name` field.
  - Bump the version in `ENGINE_VERSION`, every `SKILL.md` `metadata.version` and `pack.json` together.
  - Run `python -m unittest discover -s tests` and `python skills/agentic-loop-audit/scripts/audit.py --pack .`
    before committing. The tests use a scriptable fake model CLI and make no model calls.
- Never put credentials, model API keys or personal data in any file of this pack.
