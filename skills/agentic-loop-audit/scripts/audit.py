#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 The agentic-loop contributors.
"""Audit an agentic-loop installation (or the pack itself).

Checks what each harness will actually discover:
- skill folders and their frontmatter (Agent Skills specification);
- which locations each chosen harness reads, plus duplicates that can shadow each other;
- foreign skills with the same names, and mixed pack versions;
- managed files changed since install.

It then runs the engine's own `doctor` (config, models, backends, agent profiles, ledgers) and merges its findings.

Read-only, unless --probe is given: then the engine calls each model backend once.
Standard library only. The discovery part runs on Python 3.8+; the engine itself needs 3.11+.

Usage:
  python audit.py --root <repository> [--json] [--probe] [--strict]
  python audit.py --pack <pack directory> [--json]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

PACK_NAME = "agentic-loop"
PACK_SKILLS = ("debate", "verify", "agentic-loop-setup", "agentic-loop-audit")
NAME_RE = re.compile(r"\A[a-z0-9]+(?:-[a-z0-9]+)*\Z")
KNOWN_FIELDS = {
    "name", "description", "license", "compatibility", "metadata", "allowed-tools",
    "argument-hint", "user-invocable", "disable-model-invocation", "context", "model", "agent",
}
# (location, scope, harnesses that read it). "copilot*" = some Copilot surfaces only (CLI / cloud agent).
LOCATIONS = [
    (".github/skills", "project", ["copilot"]),
    (".claude/skills", "project", ["claude", "copilot*"]),
    (".agents/skills", "project", ["codex", "copilot*"]),
    ("~/.copilot/skills", "personal", ["copilot"]),
    ("~/.claude/skills", "personal", ["claude"]),
    ("~/.agents/skills", "personal", ["codex", "copilot*"]),
]
PRIMARY = {
    "copilot": {"project": ".github/skills", "personal": "~/.copilot/skills"},
    "claude": {"project": ".claude/skills", "personal": "~/.claude/skills"},
    "codex": {"project": ".agents/skills", "personal": "~/.agents/skills"},
}

findings: list[dict[str, str]] = []


def add(check: str, status: str, message: str, fix: str = "") -> None:
    findings.append({"check": check, "status": status, "message": message, "fix": fix if status != "pass" else ""})


# ---------------------------------------------------------------------------
# Frontmatter (the YAML subset SKILL.md files use: scalars, quoted strings, one nested map, simple lists)
# ---------------------------------------------------------------------------


def _scalar(raw: str):
    raw = raw.strip()
    if not raw:
        return ""
    if raw[0] == '"' and raw.endswith('"'):
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return raw[1:-1]
    if raw[0] == "'" and raw.endswith("'"):
        return raw[1:-1].replace("''", "'")
    if raw in ("true", "false"):
        return raw == "true"
    if raw.startswith("[") and raw.endswith("]"):
        return [_scalar(x) for x in raw[1:-1].split(",") if x.strip()]
    return raw


def parse_frontmatter(text: str):
    text = text.lstrip("\ufeff").replace("\r\n", "\n")
    if not text.startswith("---\n"):
        return None, "SKILL.md does not start with a '---' YAML frontmatter block", ""
    end = text.find("\n---", 4)
    if end < 0:
        return None, "frontmatter block is not closed with '---'", ""
    block = text[4:end]
    body = text[end + 4:].lstrip("\n")
    data: dict = {}
    current = None
    for number, line in enumerate(block.split("\n"), start=2):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if line.startswith((" ", "\t")):
            if current is None:
                return None, f"line {number}: indented line without a parent key", body
            item = line.strip()
            if item.startswith("- "):
                if not isinstance(data[current], list):
                    data[current] = []
                data[current].append(_scalar(item[2:]))
            elif ":" in item:
                if not isinstance(data[current], dict):
                    data[current] = {}
                key, _, value = item.partition(":")
                data[current][key.strip()] = _scalar(value)
            else:
                return None, f"line {number}: cannot parse {item!r}", body
            continue
        if ":" not in line:
            return None, f"line {number}: expected 'key: value'", body
        key, _, value = line.partition(":")
        key = key.strip()
        if key in data:
            return None, f"line {number}: duplicate key {key!r}", body
        data[key] = _scalar(value) if value.strip() else {}
        current = key
    return data, None, body


def validate_skill(skill_dir: Path):
    """Returns (frontmatter or None, list of (status, message))."""
    problems = []
    path = skill_dir / "SKILL.md"
    if not path.is_file():
        return None, [("fail", "SKILL.md is missing")]
    text = path.read_text(encoding="utf-8", errors="replace")
    data, error, body = parse_frontmatter(text)
    if error:
        return None, [("fail", error)]
    name = data.get("name")
    if not isinstance(name, str) or not name:
        problems.append(("fail", "frontmatter 'name' is missing"))
    else:
        if len(name) > 64 or not NAME_RE.match(name):
            problems.append(("fail", f"name {name!r} is invalid (lowercase letters, digits, single hyphens; max 64): the harness silently skips it"))
        if name != skill_dir.name:
            problems.append(("fail", f"name {name!r} does not match its folder {skill_dir.name!r}: the harness silently skips it"))
    description = data.get("description")
    if not isinstance(description, str) or not description.strip():
        problems.append(("fail", "frontmatter 'description' is missing"))
    elif len(description) > 1024:
        problems.append(("fail", f"description is {len(description)} characters; the limit is 1024"))
    compatibility = data.get("compatibility")
    if isinstance(compatibility, str) and len(compatibility) > 500:
        problems.append(("fail", f"compatibility is {len(compatibility)} characters; the limit is 500"))
    metadata = data.get("metadata", {})
    if metadata and not isinstance(metadata, dict):
        problems.append(("fail", "metadata must be a map of string keys to string values"))
    unknown = sorted(set(data) - KNOWN_FIELDS)
    if unknown:
        problems.append(("warn", f"unrecognised frontmatter fields (ignored by most harnesses): {', '.join(unknown)}"))
    lines = text.count("\n") + 1
    if lines > 500:
        problems.append(("warn", f"SKILL.md has {lines} lines; keep it under 500 and move detail to references/"))
    if not body.strip():
        problems.append(("fail", "SKILL.md has no instructions after the frontmatter"))
    return data, problems


def dir_digest(path: Path) -> str:
    digest = hashlib.sha256()
    for file in sorted(p for p in path.rglob("*") if p.is_file() and "__pycache__" not in p.parts):
        digest.update(file.relative_to(path).as_posix().encode())
        digest.update(b"\0")
        digest.update(file.read_bytes().replace(b"\r\n", b"\n"))
        digest.update(b"\0")
    return digest.hexdigest()


def expand(location: str, root: Path) -> Path:
    return Path(os.path.expanduser(location)) if location.startswith("~") else root / location


# ---------------------------------------------------------------------------
# Pack audit (used by the pack's own tests and by setup before installing)
# ---------------------------------------------------------------------------


def audit_pack(pack: Path) -> None:
    skills = pack / "skills"
    engine = skills / "agentic-loop-setup" / "assets" / "engine" / "agentic_loop.py"
    engine_version = None
    if engine.is_file():
        match = re.search(r'^ENGINE_VERSION = "([^"]+)"', engine.read_text(encoding="utf-8"), re.M)
        engine_version = match.group(1) if match else None
    add("pack.engine", "pass" if engine_version else "fail", f"engine {engine_version or 'missing'} at {engine}",
        "The setup skill must carry assets/engine/agentic_loop.py.")
    for skill in PACK_SKILLS:
        data, problems = validate_skill(skills / skill)
        for status, message in problems:
            add(f"pack.{skill}.frontmatter", status, message, "Fix the SKILL.md frontmatter.")
        if data is not None and not [p for p in problems if p[0] == "fail"]:
            add(f"pack.{skill}.frontmatter", "pass", f"{skill}: valid ({len(str(data.get('description', '')))}-char description)")
            meta = data.get("metadata") or {}
            version = meta.get("version") if isinstance(meta, dict) else None
            add(f"pack.{skill}.version", "pass" if version == engine_version else "fail",
                f"{skill} version {version}, engine {engine_version}", "Bump every skill's metadata.version with the engine.")
    templates = skills / "agentic-loop-setup" / "assets" / "templates"
    for name in ("config.toml", "contract.md", "hook-block.md", "runtime-README.md", "instructions/all.md"):
        add(f"pack.template.{name}", "pass" if (templates / name).is_file() else "fail", f"template {name}",
            "Restore the missing template.")
    script = skills / "agentic-loop-audit" / "scripts" / "audit.py"
    add("pack.audit-script", "pass" if script.is_file() else "fail", "audit script present")
    manifest = pack / "pack.json"
    if manifest.is_file():
        try:
            meta = json.loads(manifest.read_text(encoding="utf-8"))
            add("pack.manifest.version", "pass" if meta.get("version") == engine_version else "fail",
                f"pack.json version {meta.get('version')}, engine {engine_version}", "Bump pack.json with the engine.")
            add("pack.manifest.skills", "pass" if tuple(meta.get("skills", [])) == PACK_SKILLS else "fail",
                f"pack.json skills {meta.get('skills')}", f"List exactly: {', '.join(PACK_SKILLS)}.")
        except json.JSONDecodeError as exc:
            add("pack.manifest", "fail", f"pack.json is not valid JSON: {exc}")


# ---------------------------------------------------------------------------
# Installation audit
# ---------------------------------------------------------------------------


def audit_install(root: Path, *, probe: bool) -> None:
    runtime = root / ".agentic-loop"
    state_path = runtime / "install-state.json"
    state = {}
    if state_path.is_file():
        try:
            state = json.loads(state_path.read_text(encoding="utf-8"))
            add("install.state", "pass", f"installed by setup (engine {state.get('engine_version')}, harnesses "
                f"{', '.join(state.get('harnesses', []))}, scope {state.get('scope')})")
        except json.JSONDecodeError:
            add("install.state", "fail", "install-state.json is not valid JSON", "Re-run the setup skill in repair mode.")
    else:
        add("install.state", "fail", "no .agentic-loop/install-state.json: the loop was not installed by the setup skill",
            "Run the agentic-loop-setup skill.")
    harnesses = state.get("harnesses") or []
    scope = state.get("scope") or "project"

    # Where is each pack skill, and what does it look like?
    seen: dict[str, list[tuple[str, Path, dict | None, str]]] = {s: [] for s in PACK_SKILLS}
    for location, _scope, _readers in LOCATIONS:
        base = expand(location, root)
        for skill in PACK_SKILLS:
            folder = base / skill
            if not folder.is_dir():
                continue
            data, problems = validate_skill(folder)
            for status, message in problems:
                add(f"skill.{skill}@{location}", status, message, "Re-run setup (repair) or fix the SKILL.md.")
            pack = ((data or {}).get("metadata") or {}).get("pack") if isinstance((data or {}).get("metadata"), dict) else None
            if data is not None and pack != PACK_NAME:
                add(f"skill.{skill}@{location}", "fail",
                    f"a different skill named {skill!r} lives here (metadata.pack = {pack!r}); harnesses will load one of them unpredictably",
                    "Rename or remove the foreign skill, or install the pack to another location.")
                continue
            seen[skill].append((location, folder, data, dir_digest(folder)))

    for harness in harnesses:
        primary = PRIMARY.get(harness, {}).get(scope)
        if not primary:
            continue
        missing = [s for s in PACK_SKILLS if not any(loc == primary for loc, *_ in seen[s])]
        add(f"discovery.{harness}", "fail" if missing else "pass",
            f"{harness} reads {primary}: " + (f"missing {', '.join(missing)}" if missing else "all four skills present"),
            "Re-run the setup skill in repair mode.")

    # Shadowing: the same skill visible to one harness from several locations.
    for harness in ("copilot", "claude", "codex"):
        readable = [loc for loc, _s, readers in LOCATIONS if harness in readers or f"{harness}*" in readers]
        for skill in PACK_SKILLS:
            copies = [(loc, digest) for loc, _f, _d, digest in seen[skill] if loc in readable]
            if len(copies) > 1:
                same = len({d for _l, d in copies}) == 1
                add(f"shadowing.{harness}.{skill}", "warn" if same else "fail",
                    f"{skill} is visible to {harness} from {', '.join(l for l, _ in copies)} "
                    + ("(identical copies)" if same else "(DIFFERENT copies: the harness may load a stale one)"),
                    "Harmless while identical. Otherwise re-run setup, or remove the stale copy.")

    # Versions
    engine_path = runtime / "bin" / "agentic_loop.py"
    engine_version = None
    if engine_path.is_file():
        match = re.search(r'^ENGINE_VERSION = "([^"]+)"', engine_path.read_text(encoding="utf-8"), re.M)
        engine_version = match.group(1) if match else None
    add("runtime.engine", "pass" if engine_version else "fail",
        f"engine {engine_version or 'missing'} at .agentic-loop/bin/agentic_loop.py", "Re-run the setup skill (repair).")
    versions = {((d or {}).get("metadata") or {}).get("version") for s in PACK_SKILLS for _l, _f, d, _g in seen[s]}
    versions.discard(None)
    if engine_version:
        mixed = sorted(v for v in versions if v != engine_version)
        add("versions", "fail" if mixed else "pass",
            f"skill versions {sorted(versions) or ['none']} vs engine {engine_version}",
            "Re-run the setup skill (upgrade) so the skills and the engine match.")

    # Managed files changed since install
    modified, missing_files, odd = [], [], []
    for key, digest in (state.get("files") or {}).items():
        # Keys are relative to the repository root, or "~/..." for personal skill folders.
        if not isinstance(key, str) or Path(key).is_absolute() or ".." in key.split("/") or "\\" in key:
            odd.append(str(key))
            continue
        path = Path.home() / key[2:] if key.startswith("~/") else root / key
        if not path.is_file():
            missing_files.append(key)
        elif hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest() != digest:
            # Same normalisation as the installer: autocrlf conversion is not a local edit.
            modified.append(key)
    if state:
        add("install.files", "fail" if missing_files else ("warn" if modified else "pass"),
            f"{len(state.get('files') or {})} managed files: {len(modified)} modified, {len(missing_files)} missing",
            "Re-run setup (repair). Modified files are only overwritten with your approval (--force).")
        for key in (missing_files + modified)[:10]:
            add("install.file", "fail" if key in missing_files else "warn", f"{'missing' if key in missing_files else 'modified'}: {key}")
        if odd:
            add("install.state-keys", "fail", f"install-state.json lists paths the installer never writes: {', '.join(odd[:5])}",
                "Re-run setup (repair); the uninstaller ignores these entries.")

    answers_path = runtime / "setup-answers.json"
    if answers_path.is_file():
        try:
            answers = json.loads(answers_path.read_text(encoding="utf-8"))
            target = (answers.get("hook_docs") or {}).get("append_to")
            if target:
                text = (root / target).read_text(encoding="utf-8") if (root / target).is_file() else ""
                ok = "<!-- agentic-loop:begin -->" in text
                add("install.hook-docs", "pass" if ok else "warn", f"hook-point block in {target}: {'present' if ok else 'missing'}",
                    "Re-run setup (repair) to restore it.")
        except json.JSONDecodeError:
            add("install.answers", "warn", "setup-answers.json is not valid JSON", "Re-run setup (reconfigure).")

    # Engine doctor (config, models, backends, agents, ledgers)
    if engine_path.is_file():
        argv = [sys.executable, str(engine_path), "--root", str(root), "doctor", "--json"] + (["--probe"] if probe else [])
        try:
            proc = subprocess.run(argv, cwd=root, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=900)
            report = json.loads(proc.stdout)
            for item in report.get("findings", []):
                findings.append({**item, "check": "engine." + item["check"]})
        except (OSError, subprocess.SubprocessError, json.JSONDecodeError) as exc:
            add("engine.doctor", "fail", f"engine doctor did not run: {type(exc).__name__}: {exc}",
                "Run it by hand: python .agentic-loop/bin/agentic_loop.py doctor (needs Python 3.11+).")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Audit an agentic-loop installation or pack.")
    target = parser.add_mutually_exclusive_group()
    target.add_argument("--root", help="repository to audit (default: git root of the current directory)")
    target.add_argument("--pack", help="audit the pack sources instead of an installation")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--probe", action="store_true", help="call each model backend once (costs one request per side)")
    parser.add_argument("--strict", action="store_true", help="treat warnings as failures")
    args = parser.parse_args(argv)
    findings.clear()
    if args.pack:
        audit_pack(Path(args.pack).resolve())
    else:
        root = Path(args.root).resolve() if args.root else None
        if root is None:
            try:
                root = Path(subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True,
                                           check=True).stdout.strip()).resolve()
            except (OSError, subprocess.CalledProcessError):
                root = Path.cwd().resolve()
        audit_install(root, probe=args.probe)
    failed = any(f["status"] == "fail" for f in findings) or (args.strict and any(f["status"] == "warn" for f in findings))
    if args.json:
        print(json.dumps({"ok": not failed, "findings": findings}, indent=2))
    else:
        for f in findings:
            print(f"[{f['status'].upper():4}] {f['check']}: {f['message']}")
            if f.get("fix"):
                print(f"       fix: {f['fix']}")
        counts = {s: sum(1 for f in findings if f["status"] == s) for s in ("pass", "warn", "fail")}
        print(f"\n{counts['pass']} pass, {counts['warn']} warn, {counts['fail']} fail -> {'FAILED' if failed else 'OK'}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
