# Configuration reference (`.agentic-loop/config.toml`)

The setup skill renders this file from your answers. You can edit it by hand; afterwards run
`python .agentic-loop/bin/agentic_loop.py doctor`. If you changed sides, models or agent formats, also run
`... install-agents`. Unknown keys are ignored, and missing keys take the defaults shown here.

## `[loop]`

| Key | Default | Meaning |
|---|---|---|
| `max_rounds` | 10 | Rounds before escalation. Counted per resume segment. |
| `min_review_chars` | 600 | Substance floor for `review_markdown` / `verification_markdown`, counted with every whitespace run collapsed to one space. |
| `min_markdown_chars` | 200 | Floor for plans, closures and resolutions. |
| `max_markdown_chars` | 60000 | Ceiling for any reply. |
| `max_attempts` | 3 | Attempts per step. Validation rejections and backend failures share it. |
| `retry_backoff_seconds` | `[5, 10]` | Wait before attempt 2, then attempt 3 and later. |
| `turn_timeout_minutes` | 30 | Per backend call. The process tree is killed on timeout. |
| `history_entries` | 6 | Recent loop entries included in prompts. |
| `history_entry_chars` | 12000 | Truncation per history entry. |
| `runs_dir` | `.agentic-loop/runs` | Ledgers, prompts, replies and artifacts. |
| `driver` | `headless` | `headless` or `interactive`. The skills accept `--driver` to override it for one run. |
| `author` | first side | Default author side. Choose another per run with `init --author`; it is sealed and fixed for the life of the run. |
| `allow_same_model` | false | Lets both sides use the same model. This weakens the loop; avoid it. |

## `[sides.<name>]` (exactly two)

| Key | Meaning |
|---|---|
| `backend` | Name of a `[backends.*]` table. |
| `model` | Exact model id, passed explicitly on every turn. |
| `effort` | Reasoning effort, passed via the backend's `effort_args`. Empty means none is passed. |
| `agent_model` | Model spelling for agent profiles, if it differs from the CLI flag. Empty means `model`. |

Side names: lowercase letters, digits and hyphens, starting with a letter. Naming sides after model families
(`claude`, `gpt`) makes swaps read naturally: `/debate 142 gpt`.

## `[agents]`

| Key | Default | Meaning |
|---|---|---|
| `prefix` | `loop` | Agents are named `<prefix>-<role>-<side>` for the roles planner, reviewer, verifier and fixer. |
| `formats` | `["copilot"]` | `copilot` writes `.github/agents/*.agent.md`; `claude` writes `.claude/agents/*.md`. |

Profiles are generated from the config (`install-agents`) and checked by `doctor`. Do not hand-edit them; put
role-specific instructions in `instructions/<role>.md`.

## `[handoff]`

Path templates (relative to the repo root, `{id}` = run id) where the upstream skills leave their output.

| Key | Used by |
|---|---|
| `requirements` | `init` of both loops when `--requirements` is not given |
| `plan` | debate: the plan seeded as round 1. verify: the accepted plan, when there is no accepted debate artifact |
| `build_notes` | verify: the build phase's summary |

## `[git]`

| Key | Default | Meaning |
|---|---|---|
| `base_ref` | `""` (auto) | Branch the work merges into. Auto tries `origin/HEAD`, `origin/main`, `origin/master`, `main`, `master`. |
| `protected_branches` | `["main", "master"]` | Fixer turns refuse to run on these. |
| `commit_message` | `loop({id}): apply fixer round {round} edits` | Subject of each fix-round commit. |
| `commit_trailer` | `""` | Optional second paragraph, e.g. a `Co-authored-by:` trailer. |
| `author_name`, `author_email` | `""` | Override the commit identity for round commits. Both must be set; empty means your git identity. |
| `loop_owned_paths` | `.agentic-loop/`, agents and skill folders | A fixer edit under these paths escalates. |

## `[context]`

| Key | Default | Meaning |
|---|---|---|
| `contract` | `.agentic-loop/contract.md` | The rules every turn is judged against (inlined, up to 20,000 characters). Empty means none. |
| `files` | `[]` | Always-injected files or globs. Inlined while the total stays under `inline_max_chars`; larger files are listed by path. |
| `inline_max_chars` | 40000 | Budget for inlined context files. |
| `instructions_dir` | `.agentic-loop/instructions` | Holds `all.md` plus `<role>.md`. HTML comments are stripped. |
| `[[context.commands]]` | none | Commands whose output is injected. See below. |

```toml
[[context.commands]]
name = "Changed files since base"
run = ["git", "diff", "--name-only", "{merge_base}...HEAD"]   # argv list, no shell
roles = ["verifier", "fixer"]     # role names, "author", "checker" or "all"
kinds = ["verify"]                # "debate", "verify"
timeout_seconds = 60
max_chars = 8000
```

Placeholders: `{id}`, `{root}`, `{base}`, `{merge_base}`. Output is redacted and bounded, and the exit code is shown.

## `[verify]`

| Key | Meaning |
|---|---|
| `evidence_commands` | Commands the project treats as standard evidence. The verifier is told to run the relevant ones; the fixer uses them as validation. |

## `[backends.<name>]`

| Key | Meaning |
|---|---|
| `command` | Executable name or path (resolved via `PATH`; `.cmd`/`.bat` shims are handled on Windows). |
| `input` | `stdin` (prompt piped) or `instruction` (the prompt stays in the task file; `{instruction}` tells the CLI to read it). |
| `output` | `stdout` or `file` (`{output_file}`). |
| `envelope` | `text`, or `json-result`: stdout is a JSON object whose `result` field holds the reply. |
| `args` | argv template. Placeholders: `{model}`, `{effort}`, `{agent}`, `{instruction}`, `{prompt_file}`, `{prompt_file_rel}`, `{output_file}`, `{schema_file}`, `{workdir}`. Group tokens: `{@access}`, `{@effort}`, `{@agent}`, `{@schema}`. A group token left out of `args` is appended at the end. |
| `access.read` / `access.verify` / `access.edit` | Per-role tool permissions. `read`: planner, reviewer, closer, resolver. `verify`: verifier. `edit`: fixer. |
| `effort_args`, `agent_args`, `schema_args` | Used only when applicable: the side has an effort; `agent_format` is installed; the turn is a JSON turn. |
| `agent_format` | Use `agent_args` only when this agent format is installed. |
| `env` | Extra environment for the process (a TOML inline table). |

The engine always sets `AGENTIC_LOOP_ROLE` and `PYTHONDONTWRITEBYTECODE=1` (unless you set the latter yourself).

### The shipped presets

| Backend | Turn shape | Notes |
|---|---|---|
| `copilot` | `copilot -p "<read task file>" --model M --agent loop-<role>-<side> --no-ask-user -s` plus deny rules | `read`: no writes, no shell. `verify`: no writes, no git or gh. `edit`: no git or gh. |
| `claude` | `claude -p --model M [--effort E] --output-format json --strict-mcp-config` plus tool lists, prompt on stdin | `CLAUDECODE=""` allows nesting inside Claude Code. |
| `codex` | `codex exec -m M [-c model_reasoning_effort=E] --sandbox read-only|workspace-write [--output-schema S] -o OUT -` | A read-only sandbox may stop tests that write files; the verifier then uses deferred evidence. |

### Adding a backend

Any CLI that can run one non-interactive turn with an explicit model works. Example for a hypothetical `mycli`:

```toml
[backends.mycli]
command = "mycli"
input = "stdin"
output = "stdout"
envelope = "text"
args = ["run", "--model", "{model}", "--no-interactive", "{@access}"]
effort_args = []
agent_args = []
schema_args = []

[backends.mycli.access]
read = ["--read-only"]
verify = ["--read-only", "--allow-shell"]
edit = ["--allow-edits", "--deny-command", "git"]
```

Then point a side at it, run `doctor --probe`, and check that the access profiles really restrict what each role
can do. The engine's gates are the last line of defence, not the only one.
