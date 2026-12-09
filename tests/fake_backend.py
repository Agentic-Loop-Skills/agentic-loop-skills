"""Scriptable stand-in for a model CLI, used by the engine tests.

The engine sets AGENTIC_LOOP_ROLE. FAKE_SCRIPT points at a JSON file:
  {"planner": [step, ...], "reviewer": [...], "verifier": [...], "fixer": [...], "closer": [...], "resolver": [...]}
Each step is {"reply": str | object, "write": {path: content}, "append": {path: text}, "git": [[args...]],
"edit_json": {path: {key: value}}, "exit": int, "stderr": str}. The side effects simulate roles that misbehave.
Steps are consumed in order; a consumed-step counter is kept next to the script file.
The fake records the argv and the task text it received so tests can assert on prompts and flags.
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path


def main() -> int:
    role = os.environ.get("AGENTIC_LOOP_ROLE", "unknown")
    script_path = Path(os.environ["FAKE_SCRIPT"])
    script = json.loads(script_path.read_text(encoding="utf-8"))
    counter_path = script_path.with_suffix(".counter.json")
    counters = json.loads(counter_path.read_text(encoding="utf-8")) if counter_path.exists() else {}
    index = counters.get(role, 0)
    counters[role] = index + 1
    counter_path.write_text(json.dumps(counters), encoding="utf-8")

    args = sys.argv[1:]
    prompt = ""
    if not sys.stdin.isatty():
        try:
            prompt = sys.stdin.read()
        except Exception:
            prompt = ""
    if not prompt:
        joined = " ".join(args)
        match = re.search(r"task file at (\S+)", joined)
        if match:
            prompt = Path(match.group(1)).read_text(encoding="utf-8")
    log_path = script_path.with_suffix(".calls.jsonl")
    with open(log_path, "a", encoding="utf-8") as log:
        log.write(json.dumps({"role": role, "index": index, "argv": args, "prompt": prompt}) + "\n")

    steps = script.get(role, [])
    if index >= len(steps):
        print(f"fake backend: no scripted step {index} for role {role}", file=sys.stderr)
        return 9
    step = steps[index]
    for rel_path, content in (step.get("write") or {}).items():
        target = Path.cwd() / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    for rel_path, content in (step.get("append") or {}).items():
        with open(Path.cwd() / rel_path, "a", encoding="utf-8") as handle:
            handle.write(content)
    for command in step.get("git") or []:
        # Simulates a role that runs version control on its own (which the gates must catch).
        import subprocess
        subprocess.run(["git", *command], cwd=Path.cwd(), check=True, capture_output=True)
    for rel_path, changes in (step.get("edit_json") or {}).items():
        target = Path.cwd() / rel_path
        data = json.loads(target.read_text(encoding="utf-8"))
        data.update(changes)
        target.write_text(json.dumps(data), encoding="utf-8")
    if step.get("stderr"):
        print(step["stderr"], file=sys.stderr)
    code = int(step.get("exit", 0))
    if code:
        return code
    reply = step.get("reply", "")
    if not isinstance(reply, str):
        reply = json.dumps(reply)
    out_file = None
    if "-o" in args:
        out_file = args[args.index("-o") + 1]
    if out_file:
        Path(out_file).write_text(reply, encoding="utf-8")
    elif step.get("envelope"):
        print(json.dumps({"result": reply}))
    else:
        print(reply)
    return 0


if __name__ == "__main__":
    sys.exit(main())
