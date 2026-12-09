# Answers file

`<root>/.agentic-loop/setup-answers.json` is the single input of the installer:

```text
agentic_loop.py --root <root> install --answers <file> --skills-source <pack skills dir>
```

The installer validates it, renders `.agentic-loop/config.toml` from it, and keeps it for `upgrade` and `repair`.
It contains no credentials.

## Fields

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `harnesses` | list of `copilot`, `claude`, `codex` | yes | | Which skill folders to install into. |
| `scope` | `project` or `personal` | no | `project` | Personal installs skills under the home directory. |
| `driver` | `headless` or `interactive` | no | `headless` | |
| `sides` | object with exactly 2 keys | yes | | Key = side name (`^[a-z][a-z0-9-]{0,23}$`). |
| `sides.<name>.backend` | `copilot`, `claude`, `codex` (or a backend you add to the config) | yes | | |
| `sides.<name>.model` | string | yes | | Exact model id. Must differ between sides. |
| `sides.<name>.effort` | string | no | `""` | Claude/Codex reasoning effort. |
| `sides.<name>.agent_model` | string | no | `""` | Model spelling for agent profiles, if it differs. |
| `author` | side name | no | first side | Default author side. |
| `allow_same_model` | bool | no | `false` | Only with the user's explicit consent. |
| `agents.formats` | list of `copilot`, `claude` | no | `["copilot"]` | Role agent profiles to generate. |
| `handoff.requirements` / `.plan` / `.build_notes` | path template with `{id}` | no | `""` | Empty = provided at run time. |
| `git.base_ref` | string | no | `""` (auto) | |
| `git.protected_branches` | list of strings | no | `["main", "master"]` | |
| `git.commit_trailer` | string | no | `""` | |
| `git.commit_runs` | bool | no | `false` | `false` adds `.agentic-loop/runs/` to `.gitignore`. |
| `context.contract` | `default`, `none`, or a path | no | `default` | `default` installs `.agentic-loop/contract.md`. |
| `context.files` | list of paths/globs | no | `[]` | |
| `context.commands` | list of `{name, run, roles, kinds, timeout_seconds, max_chars}` | no | `[]` | `run` is an argv list. |
| `verify.evidence_commands` | list of strings | no | `[]` | |
| `limits.max_rounds` / `min_review_chars` / `max_attempts` / `turn_timeout_minutes` | int | no | 10 / 600 / 3 / 30 | |
| `hook_docs.append_to` | path or `null` | no | `null` | Gets one marked, idempotent block. |

## Example

```json
{
  "harnesses": ["copilot", "claude"],
  "scope": "project",
  "driver": "headless",
  "sides": {
    "claude": { "backend": "copilot", "model": "<claude model id from your Copilot model list>" },
    "gpt":    { "backend": "copilot", "model": "<gpt model id from your Copilot model list>" }
  },
  "author": "claude",
  "agents": { "formats": ["copilot", "claude"] },
  "handoff": {
    "requirements": "docs/specs/{id}/requirements.md",
    "plan": "docs/specs/{id}/plan.md",
    "build_notes": ""
  },
  "git": { "base_ref": "origin/main", "protected_branches": ["main"], "commit_trailer": "", "commit_runs": false },
  "context": {
    "contract": "default",
    "files": ["AGENTS.md", "docs/ARCHITECTURE.md"],
    "commands": [
      { "name": "Changed files", "run": ["git", "diff", "--name-only", "{merge_base}...HEAD"], "roles": ["verifier", "fixer"], "kinds": ["verify"] }
    ]
  },
  "verify": { "evidence_commands": ["npm test", "npm run lint"] },
  "limits": { "max_rounds": 10, "min_review_chars": 600, "max_attempts": 3, "turn_timeout_minutes": 30 },
  "hook_docs": { "append_to": "AGENTS.md" }
}
```
