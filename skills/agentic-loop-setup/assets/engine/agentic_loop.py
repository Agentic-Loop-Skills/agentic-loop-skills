#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 The agentic-loop contributors.
"""agentic_loop -- the deterministic engine behind the `debate` and `verify` skills.

The engine owns every rule that must not depend on a model's judgement:

* the ledger: an append-only Markdown file whose entries are hash-chained
  ("sealed"), so an edit to recorded evidence is detected;
* the next-action state machines of the two loops;
* prompt assembly (requirements, plan, history, directives, contract,
  project context, role instructions, output contract);
* output validation (schemas, substance floor, evidence rules);
* git gates around role turns (read-only roles leave the tree untouched;
  the fixer never touches version control and every fixer round ends
  committed by the engine);
* headless invocation of role backends (Copilot CLI, Claude Code, Codex,
  or any CLI described in the config).

Model turns run either headlessly (`run`) or through the host agent's
subagents (`next` -> delegate -> `record`). Both paths share this file.

Standard library only. Python >= 3.11.
"""

from __future__ import annotations

import argparse
import atexit
import datetime as _dt
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

if sys.version_info < (3, 11):  # pragma: no cover - guarded for old interpreters
    sys.stderr.write("agentic_loop requires Python 3.11 or newer (tomllib).\n")
    raise SystemExit(2)

import tomllib  # noqa: E402

ENGINE_VERSION = "1.0.0"
LEDGER_FORMAT = 1

# ---------------------------------------------------------------------------
# Exit codes (stable contract for skills and scripts)
# ---------------------------------------------------------------------------
EXIT_OK = 0  # step/loop completed (accepted, or nothing to do)
EXIT_ERROR = 1  # workflow failure (retries exhausted, backend broken)
EXIT_USAGE = 2  # bad arguments or configuration
EXIT_ESCALATED = 3  # the loop stopped for a human (HUMAN_REVIEW_NEEDED)
EXIT_INTEGRITY = 4  # a sealed ledger entry was modified
EXIT_REJECTED = 5  # a recorded response failed validation; a retry prompt was written

KINDS = ("debate", "verify")
RESUME_ACTIONS = {"debate": ("plan", "review"), "verify": ("patch", "verify")}
ROLES = ("planner", "reviewer", "closer", "verifier", "fixer", "resolver")
AUTHOR_ROLES = frozenset({"planner", "closer", "fixer", "resolver"})
CHECKER_ROLES = frozenset({"reviewer", "verifier"})
ROLE_ACCESS = {
    "planner": "read",
    "reviewer": "read",
    "closer": "read",
    "resolver": "read",
    "verifier": "verify",
    "fixer": "edit",
}
# Closure/resolution reuse the planner's read-only agent profile.
ROLE_AGENT = {
    "planner": "planner",
    "closer": "planner",
    "resolver": "planner",
    "reviewer": "reviewer",
    "verifier": "verifier",
    "fixer": "fixer",
}
AGENT_ROLES = ("planner", "reviewer", "verifier", "fixer")
ACTION_ROLE = {
    "plan": "planner",
    "review": "reviewer",
    "closure": "closer",
    "verify": "verifier",
    "patch": "fixer",
    "resolution": "resolver",
}
JSON_ACTIONS = frozenset({"review", "verify"})
ROLE_TITLE = {
    "planner": "planner",
    "reviewer": "independent plan reviewer",
    "closer": "planner writing the closure",
    "verifier": "independent verifier",
    "fixer": "fixer",
    "resolver": "author writing the resolution",
}

# Ledger entry kinds
K_REQ = "INPUT-REQUIREMENTS"
K_INPUT_PLAN = "INPUT-PLAN"
K_BUILD = "INPUT-BUILD"
K_CONTEXT = "INPUT-CONTEXT"
K_DIRECTIVE = "HUMAN-DIRECTIVE"
K_AUDIT = "LOOP-AUDIT"
K_PLAN = "AI-PLAN"
K_REVIEW = "AI-REVIEW"
K_CLOSURE = "AI-CLOSURE"
K_ESC = "AI-ESCALATION"
K_VERIFY = "AI-VERIFY"
K_PATCH = "AI-PATCH"
K_RESOLUTION = "AI-RESOLUTION"
K_VESC = "AI-VERIFY_ESCALATION"

FLOW_KINDS = {
    "debate": (K_PLAN, K_REVIEW, K_CLOSURE, K_ESC),
    "verify": (K_VERIFY, K_PATCH, K_RESOLUTION, K_VESC),
}
ACCEPT_KIND = {"debate": K_CLOSURE, "verify": K_RESOLUTION}
ESCALATION_KIND = {"debate": K_ESC, "verify": K_VESC}

DEBATE_REVIEW_STATUSES = ("APPROVED", "CHANGES_REQUESTED", "BLOCKED")
VERIFY_STATUSES = ("VERIFIED", "CHANGES_REQUESTED", "BLOCKED")
EVIDENCE_KINDS = ("executed", "deferred")
CRITERION_STATUSES = ("met", "unmet", "not-applicable", "unverifiable")

RUN_ID_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")
SIDE_RE = re.compile(r"\A[a-z][a-z0-9-]{0,23}\Z")
PLACEHOLDER_MODEL = "REPLACE_ME"

# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class LoopError(Exception):
    exit_code = EXIT_ERROR


class UsageError(LoopError):
    exit_code = EXIT_USAGE


class ConfigError(LoopError):
    exit_code = EXIT_USAGE


class IntegrityError(LoopError):
    exit_code = EXIT_INTEGRITY


class TransientError(LoopError):
    """A backend failure that may succeed on retry (timeout, non-zero exit)."""


class GateError(LoopError):
    """A git/workspace gate was violated by a role turn. Leads to escalation."""


class RejectedOutput(LoopError):
    exit_code = EXIT_REJECTED

    def __init__(self, errors: list[str]):
        super().__init__("; ".join(errors))
        self.errors = errors


# ---------------------------------------------------------------------------
# Small utilities
# ---------------------------------------------------------------------------


def utcnow() -> str:
    return _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sha256_bytes(data: bytes) -> str:
    """Content hash for managed files. Line endings are normalised so that git's autocrlf conversion on
    checkout is not mistaken for a local edit."""
    return hashlib.sha256(data.replace(b"\r\n", b"\n")).hexdigest()


def normalize_newlines(text: str) -> str:
    """CRLF and lone CR become LF. Everything the engine hashes or writes goes through this, so text that is
    written and later read back always has the same bytes (a lone CR used to be turned into LF only on read)."""
    return text.replace("\r\n", "\n").replace("\r", "\n")


def read_text(path: Path) -> str:
    with open(path, "r", encoding="utf-8", errors="replace", newline="") as handle:
        return normalize_newlines(handle.read())


def write_text_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".tmp-{os.getpid()}")
    try:
        with open(tmp, "w", encoding="utf-8", errors="strict", newline="\n") as handle:
            handle.write(normalize_newlines(text))
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()


def unicode_problem(value: Any) -> str | None:
    """Return a description if `value` (a string or nested JSON) cannot be stored as UTF-8 (lone surrogates)."""
    try:
        json.dumps(value, ensure_ascii=False).encode("utf-8")
        return None
    except UnicodeEncodeError:
        return "the reply contains invalid Unicode (an unpaired surrogate escape such as \\ud83d); emit plain UTF-8 text"


def bounded(text: str, limit: int, label: str = "content") -> str:
    if limit <= 0 or len(text) <= limit:
        return text
    omitted = len(text) - limit
    return text[:limit].rstrip() + f"\n\n[... {label} truncated by the loop engine: {omitted} more characters omitted ...]"


def rel(root: Path, path: Path) -> str:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def eprint(*parts: Any) -> None:
    print(*parts, file=sys.stderr, flush=True)


# ---------------------------------------------------------------------------
# Credential redaction (backstop; prompts tell roles never to quote secrets)
# ---------------------------------------------------------------------------

_PRESERVED_VALUE_RE = re.compile(r"\A(?:\$\{?[A-Za-z_][A-Za-z0-9_]*\}?|<[^>]*>|\*+|x{3,}|\.\.\.|null|none|true|false|changeme|example)\Z", re.I)
_SENSITIVE_KEY = r"[A-Za-z0-9_.-]*(?:secret|token|passwd|password|api[_-]?key|private[_-]?key|access[_-]?key|client[_-]?secret|credential|auth[_-]?key)[A-Za-z0-9_.-]*"
_ASSIGNMENT_RE = re.compile(
    r"(?P<lead>(?:^|[\s,{;(])[\"']?(?P<key>" + _SENSITIVE_KEY + r")[\"']?\s*(?::|=)\s*)(?P<q>[\"'`]?)(?P<value>[^\s\"'`,;}]{6,})(?P=q)",
    re.I | re.M,
)
_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"), "<redacted:private-key>"),
    (re.compile(r"(?i)\b(authorization\s*:\s*)(bearer|basic|token)\s+[A-Za-z0-9._~+/=-]{8,}"), r"\1\2 <redacted>"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"), "<redacted:github-token>"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"), "<redacted:github-token>"),
    (re.compile(r"\bsk-(?:ant-|proj-)?[A-Za-z0-9_-]{20,}"), "<redacted:api-key>"),
    (re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}"), "<redacted:slack-token>"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "<redacted:aws-access-key>"),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"), "<redacted:google-api-key>"),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}"), "<redacted:jwt>"),
    (re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)([^\s:/@]+):([^\s@/]+)@"), r"\1\2:<redacted>@"),
)


_CODE_CHARS_RE = re.compile(r"[()\[\]{}<>]")


def _looks_like_secret_value(value: str) -> bool:
    """An unquoted value after a sensitive key counts as a secret only if it looks like one: no call/index syntax,
    and either long, or of moderate length with digits mixed into letters."""
    if _CODE_CHARS_RE.search(value) or re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.]*", value) and not re.search(r"\d", value):
        return False
    has_digit = bool(re.search(r"\d", value))
    has_alpha = bool(re.search(r"[A-Za-z]", value))
    return len(value) >= 20 or (len(value) >= 8 and has_digit and has_alpha)


def redact(text: str) -> tuple[str, int]:
    """Scrub common credential shapes. Returns (text, number_of_redactions)."""
    count = 0
    for pattern, replacement in _PATTERNS:
        text, n = pattern.subn(replacement, text)
        count += n

    def _assign(match: re.Match[str]) -> str:
        nonlocal count
        value = match.group("value")
        if _PRESERVED_VALUE_RE.match(value) or value.startswith("<redacted"):
            return match.group(0)
        if not match.group("q") and not _looks_like_secret_value(value):
            # Unquoted code such as `token_count = len(tokens)` is not a credential; rewriting it would make the
            # verifier judge code that is not in the repository.
            return match.group(0)
        count += 1
        key = match.group("key")
        quote = match.group("q")
        return f"{match.group('lead')}{quote}<redacted:{key}>{quote}"

    text = _ASSIGNMENT_RE.sub(_assign, text)
    return text, count


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

DEFAULT_CONFIG: dict[str, Any] = {
    "loop": {
        "max_rounds": 10,
        "min_review_chars": 600,
        "min_markdown_chars": 200,
        "max_markdown_chars": 60000,
        "max_attempts": 3,
        "retry_backoff_seconds": [5, 10],
        "runs_dir": ".agentic-loop/runs",
        "driver": "headless",
        "author": "alpha",
        "turn_timeout_minutes": 30,
        "history_entries": 6,
        "history_entry_chars": 12000,
        "allow_same_model": False,
    },
    "sides": {},
    "agents": {"prefix": "loop", "formats": ["copilot"]},
    "handoff": {"requirements": "", "plan": "", "build_notes": ""},
    "git": {
        "base_ref": "",
        "protected_branches": ["main", "master"],
        "commit_message": "loop({id}): apply fixer round {round} edits",
        "commit_trailer": "",
        "author_name": "",
        "author_email": "",
        "loop_owned_paths": [
            ".agentic-loop/",
            ".github/agents/",
            ".github/skills/",
            ".claude/agents/",
            ".claude/skills/",
            ".agents/skills/",
        ],
    },
    "context": {
        "contract": ".agentic-loop/contract.md",
        "files": [],
        "inline_max_chars": 40000,
        "instructions_dir": ".agentic-loop/instructions",
        "commands": [],
    },
    "verify": {"evidence_commands": []},
    "backends": {},
}


def _merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _merge(out[key], value)
        else:
            out[key] = value
    return out


@dataclass
class Side:
    name: str
    backend: str
    model: str
    effort: str = ""
    agent_model: str = ""


@dataclass
class Backend:
    name: str
    command: str
    input: str  # stdin | instruction
    output: str  # stdout | file
    envelope: str  # text | json-result
    args: list[str]
    access: dict[str, list[str]]
    effort_args: list[str]
    agent_args: list[str]
    schema_args: list[str]
    env: dict[str, str] = field(default_factory=dict)
    agent_format: str = ""  # agent args are used only when this agent format is installed


class Config:
    def __init__(self, root: Path, path: Path, data: dict[str, Any]):
        self.root = root
        self.path = path
        self.data = data
        loop = data["loop"]
        self.max_rounds = int(loop["max_rounds"])
        self.min_review_chars = int(loop["min_review_chars"])
        self.min_markdown_chars = int(loop["min_markdown_chars"])
        self.max_markdown_chars = int(loop["max_markdown_chars"])
        self.max_attempts = max(1, int(loop["max_attempts"]))
        self.backoff = [int(x) for x in loop["retry_backoff_seconds"]] or [5]
        self.runs_dir = (root / loop["runs_dir"]).resolve()
        self.driver = str(loop["driver"])
        self.author = str(loop["author"])
        self.turn_timeout = int(float(loop["turn_timeout_minutes"]) * 60)
        self.history_entries = int(loop["history_entries"])
        self.history_entry_chars = int(loop["history_entry_chars"])
        self.allow_same_model = bool(loop["allow_same_model"])
        self.sides: dict[str, Side] = {}
        for name, raw in (data.get("sides") or {}).items():
            if not isinstance(raw, dict):
                raise ConfigError(f"[sides.{name}] must be a table")
            self.sides[name] = Side(
                name=name,
                backend=str(raw.get("backend", "")),
                model=str(raw.get("model", "")),
                effort=str(raw.get("effort", "") or ""),
                agent_model=str(raw.get("agent_model", "") or ""),
            )
        self.backends: dict[str, Backend] = {}
        for name, raw in (data.get("backends") or {}).items():
            if not isinstance(raw, dict):
                raise ConfigError(f"[backends.{name}] must be a table")
            self.backends[name] = Backend(
                name=name,
                command=str(raw.get("command", "")),
                input=str(raw.get("input", "stdin")),
                output=str(raw.get("output", "stdout")),
                envelope=str(raw.get("envelope", "text")),
                args=[str(a) for a in raw.get("args", [])],
                access={k: [str(a) for a in v] for k, v in (raw.get("access") or {}).items()},
                effort_args=[str(a) for a in raw.get("effort_args", [])],
                agent_args=[str(a) for a in raw.get("agent_args", [])],
                schema_args=[str(a) for a in raw.get("schema_args", [])],
                env={str(k): str(v) for k, v in (raw.get("env") or {}).items()},
                agent_format=str(raw.get("agent_format", "") or ""),
            )
        self.agent_prefix = str(data["agents"].get("prefix", "loop"))
        self.agent_formats = [str(f) for f in data["agents"].get("formats", [])]
        self.handoff = {k: str(v or "") for k, v in data["handoff"].items()}
        self.git = data["git"]
        self.context = data["context"]
        self.verify = data["verify"]

    # -- derived -----------------------------------------------------------
    def other_side(self, side: str) -> str:
        others = [s for s in self.sides if s != side]
        if len(others) != 1:
            raise ConfigError("exactly two [sides.*] tables are required")
        return others[0]

    def side_for(self, role: str, author: str) -> Side:
        if author not in self.sides:
            raise ConfigError(f"unknown author side {author!r}; configured sides: {', '.join(self.sides)}")
        name = author if role in AUTHOR_ROLES else self.other_side(author)
        return self.sides[name]

    def agent_name(self, role: str, side: str) -> str:
        return f"{self.agent_prefix}-{ROLE_AGENT[role]}-{side}"

    def loop_owned_paths(self) -> list[str]:
        return [str(p).replace("\\", "/") for p in self.git.get("loop_owned_paths", [])]

    def runs_rel(self) -> str:
        return rel(self.root, self.runs_dir).rstrip("/") + "/"


def find_root(explicit: str | None) -> Path:
    if explicit:
        return Path(explicit).resolve()
    env = os.environ.get("AGENTIC_LOOP_ROOT")
    if env:
        return Path(env).resolve()
    here = Path(__file__).resolve()
    # Installed layout: <root>/.agentic-loop/bin/agentic_loop.py
    if here.parent.name == "bin" and here.parent.parent.name == ".agentic-loop":
        return here.parent.parent.parent
    try:
        out = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True, check=True, timeout=30
        ).stdout.strip()
        if out:
            return Path(out).resolve()
    except (OSError, subprocess.SubprocessError):
        pass
    return Path.cwd().resolve()


def load_config(root: Path, explicit: str | None = None) -> Config:
    path = Path(explicit).resolve() if explicit else root / ".agentic-loop" / "config.toml"
    if not path.is_file():
        raise ConfigError(
            f"config not found at {path}. Install the loop with the agentic-loop-setup skill "
            "(or pass --config)."
        )
    try:
        raw = tomllib.loads(read_text(path))
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{path}: invalid TOML: {exc}") from exc
    return Config(root, path, _merge(DEFAULT_CONFIG, raw))


@dataclass
class Finding:
    check: str
    status: str  # pass | warn | fail
    message: str
    fix: str = ""

    def as_dict(self) -> dict[str, str]:
        return {"check": self.check, "status": self.status, "message": self.message, "fix": self.fix}


def validate_config(cfg: Config) -> list[Finding]:
    out: list[Finding] = []

    def add(check: str, ok: bool, message: str, fix: str = "", warn: bool = False) -> None:
        out.append(Finding(check, "pass" if ok else ("warn" if warn else "fail"), message, "" if ok else fix))

    names = list(cfg.sides)
    add("config.sides", len(names) == 2, f"sides configured: {', '.join(names) or 'none'}",
        "Define exactly two tables, e.g. [sides.alpha] and [sides.beta].")
    for name in names:
        add(f"config.side.{name}.name", bool(SIDE_RE.match(name)), f"side name {name!r}",
            "Side names: lowercase letters, digits, hyphens; start with a letter.")
    if len(names) == 2:
        add("config.author", cfg.author in cfg.sides, f"default author side: {cfg.author}",
            f"Set loop.author to one of: {', '.join(names)}.")
        a, b = (cfg.sides[n] for n in names)
        same = a.model.strip().lower() == b.model.strip().lower()
        add("config.independence", (not same) or cfg.allow_same_model,
            f"models: {a.name}={a.model or '(unset)'}, {b.name}={b.model or '(unset)'}",
            "The two sides must use different models (ideally different vendors) so the checker is independent "
            "of the author. Set loop.allow_same_model = true only if you accept a weaker loop.")
    checked_backends: set[str] = set()
    for side in cfg.sides.values():
        add(f"config.side.{side.name}.model", bool(side.model) and side.model != PLACEHOLDER_MODEL,
            f"side {side.name} model: {side.model or '(unset)'}",
            f"Set sides.{side.name}.model to a model id your backend accepts.")
        backend = cfg.backends.get(side.backend)
        add(f"config.side.{side.name}.backend", backend is not None, f"side {side.name} backend: {side.backend or '(unset)'}",
            f"Define [backends.{side.backend}] or point sides.{side.name}.backend at a defined backend.")
        if backend is None or backend.name in checked_backends:
            continue
        checked_backends.add(backend.name)
        b = backend
        add(f"config.backend.{b.name}.command", bool(b.command), f"backend {b.name} command: {b.command or '(unset)'}",
            "Set the executable name or path.")
        add(f"config.backend.{b.name}.io", b.input in ("stdin", "instruction") and b.output in ("stdout", "file")
            and b.envelope in ("text", "json-result"),
            f"backend {b.name} input={b.input} output={b.output} envelope={b.envelope}",
            "input: stdin|instruction; output: stdout|file; envelope: text|json-result.")
        missing = [p for p in ("read", "verify", "edit") if p not in b.access]
        add(f"config.backend.{b.name}.access", not missing, f"backend {b.name} access profiles: {', '.join(sorted(b.access)) or 'none'}",
            f"Add access profiles: {', '.join(missing)}.")
        joined = " ".join(b.args)
        add(f"config.backend.{b.name}.model-arg", "{model}" in joined, f"backend {b.name} passes the model explicitly",
            "Include {model} in args: the loop pins models explicitly and never inherits an ambient default.")
        if b.input == "instruction":
            add(f"config.backend.{b.name}.instruction", "{instruction}" in joined,
                f"backend {b.name} receives the task-file instruction", "input=instruction requires {instruction} in args.")
        if b.output == "file":
            add(f"config.backend.{b.name}.output-file", "{output_file}" in joined,
                f"backend {b.name} writes its reply to {{output_file}}", "output=file requires {output_file} in args.")
        resolved = shutil.which(b.command) if b.command else None
        add(f"config.backend.{b.name}.executable", resolved is not None,
            f"backend {b.name} executable: {resolved or 'not found on PATH'}",
            f"Install {b.command!r} or fix backends.{b.name}.command (needed for the headless driver).",
            warn=cfg.driver != "headless")
    for key in ("max_rounds", "max_attempts"):
        value = int(cfg.data["loop"][key])
        add(f"config.loop.{key}", value >= 1, f"loop.{key} = {value}", f"loop.{key} must be >= 1.")
    add("config.loop.driver", cfg.driver in ("headless", "interactive"), f"loop.driver = {cfg.driver}",
        "loop.driver must be headless or interactive.")
    bad_formats = [f for f in cfg.agent_formats if f not in AGENT_FORMATS]
    add("config.agents.formats", not bad_formats, f"agent formats: {', '.join(cfg.agent_formats) or 'none'}",
        f"Supported formats: {', '.join(AGENT_FORMATS)}.")
    return out


# ---------------------------------------------------------------------------
# Ledger
# ---------------------------------------------------------------------------

GENESIS = "0" * 64
PREAMBLE_END = "<!-- loop-preamble-end -->"
SEAL_RE = re.compile(r"^<!-- loop-seal v1 seq=(\d+) prev=([0-9a-f]{64}) hash=([0-9a-f]{64}) -->$", re.M)
HEADER_RE = re.compile(
    r"^## \[(?P<kind>[A-Z][A-Z_-]*)\]\[ROUND (?P<round>\d+)\]\[AUTHOR: (?P<author>[A-Z0-9_]+)\]\[STATUS: (?P<status>[A-Z_=,]+)\]$"
)
META_RE = re.compile(r"^<!-- loop-meta (\{.*\}) -->$")
HUMAN_HEADER_RE = re.compile(r"^\s*##\s*\[HUMAN-DIRECTIVE\](?P<tags>(?:\s*\[[^\]\n]*\])*)\s*$", re.I | re.M)
TAG_RE = re.compile(r"\[\s*([A-Za-z-]+)\s*(?::\s*([^\]]*))?\]")


@dataclass
class Entry:
    seq: int
    kind: str
    round: int
    author: str
    status: str
    meta: dict[str, Any]
    body: str
    text: str = ""
    prev: str = ""
    hash: str = ""

    @property
    def header(self) -> str:
        return f"## [{self.kind}][ROUND {self.round}][AUTHOR: {self.author}][STATUS: {self.status}]"


def _escape_body(body: str) -> str:
    body = re.sub(r"(?m)^<!-- loop-seal", "<!-- (quoted) loop-seal", body)
    return body.replace(PREAMBLE_END, "<!-- (quoted) loop-preamble-end -->")


def render_entry_text(kind: str, round_no: int, author: str, status: str, meta: dict[str, Any], body: str) -> str:
    meta_line = f"<!-- loop-meta {json.dumps(meta, sort_keys=True, ensure_ascii=False)} -->"
    clean = _escape_body(normalize_newlines(body)).strip("\n")
    header = f"## [{kind}][ROUND {round_no}][AUTHOR: {author}][STATUS: {status}]"
    return f"{header}\n{meta_line}\n\n{clean}\n"


def seal_hash(prev: str, entry_text: str) -> str:
    return sha256_text(f"{prev}\n{entry_text}")


@dataclass
class PendingDirective:
    to: list[str]
    resume: bool
    resume_action: str | None
    body: str


def parse_directive_tags(tags: str) -> tuple[list[str], bool, str | None]:
    to: list[str] = ["all"]
    resume = False
    action: str | None = None
    for name, value in TAG_RE.findall(tags or ""):
        name_l = name.strip().lower()
        if name_l == "to" and value:
            to = [v.strip().lower() for v in value.split(",") if v.strip()] or ["all"]
        elif name_l == "resume":
            resume = True
            action = (value or "").strip().lower() or None
    return to, resume, action


class Ledger:
    def __init__(self, path: Path, kind: str, run_id: str):
        self.path = path
        self.kind = kind
        self.run_id = run_id
        self.lock_path = path.with_name(path.name + ".lock")

    # -- file structure ------------------------------------------------------
    def preamble(self) -> str:
        title = "Debate" if self.kind == "debate" else "Verification"
        return (
            f"<!-- agentic-loop:ledger v{LEDGER_FORMAT} kind={self.kind} id={self.run_id} -->\n"
            f"# {title} ledger: {self.run_id}\n\n"
            "> Append-only and hash-sealed by the agentic-loop engine. Do not edit sealed entries: the engine\n"
            "> refuses to continue when one changes. To steer the loop, append a block at the END of this file:\n"
            ">\n"
            "> `## [HUMAN-DIRECTIVE]` (optional tags: `[TO: reviewer, fixer]`, `[RESUME]`, `[RESUME: patch]`)\n"
            "> followed by your instructions -- or run `agentic_loop.py directive`. Append between turns: the engine\n"
            "> seals the block when it prepares the next turn. Text that appears while a role turn is running is\n"
            "> quarantined and escalated, because the engine cannot tell whether a human or the role wrote it.\n\n"
            f"{PREAMBLE_END}\n"
        )

    def exists(self) -> bool:
        return self.path.is_file()

    def _split(self, text: str) -> tuple[str, list[tuple[str, int, str, str, int]], str]:
        """Return (preamble, [(entry_text, seq, prev, hash, end_offset)], pending_text)."""
        idx = text.find(PREAMBLE_END)
        if idx < 0:
            raise IntegrityError(f"{self.path}: missing preamble marker {PREAMBLE_END}")
        start = idx + len(PREAMBLE_END)
        preamble = text[:start]
        rest = text[start:]
        chunks: list[tuple[str, int, str, str, int]] = []
        pos = 0
        for match in SEAL_RE.finditer(rest):
            chunk = rest[pos:match.start()].lstrip("\n")
            if chunk.startswith("---\n"):
                chunk = chunk[4:].lstrip("\n")
            chunks.append((chunk, int(match.group(1)), match.group(2), match.group(3), match.end()))
            pos = match.end()
        pending = rest[pos:]
        return preamble, chunks, pending

    def read(self) -> tuple[list[Entry], list[PendingDirective], list[str]]:
        """Parse the ledger. Returns (entries, pending_directives, integrity_errors)."""
        if not self.exists():
            raise UsageError(f"run not initialised: {self.path} does not exist")
        text = read_text(self.path)
        _, chunks, pending = self._split(text)
        entries: list[Entry] = []
        errors: list[str] = []
        prev = GENESIS
        for index, (chunk, seq, prev_in, hash_in, _) in enumerate(chunks, start=1):
            if seq != index:
                errors.append(f"entry {index}: seal sequence {seq} out of order")
            if prev_in != prev:
                errors.append(f"entry {index}: seal does not chain to the previous entry")
            actual = seal_hash(prev_in, chunk)
            if actual != hash_in:
                errors.append(f"entry {index}: content changed after it was sealed")
            lines = chunk.split("\n")
            header = HEADER_RE.match(lines[0]) if lines else None
            meta_match = META_RE.match(lines[1]) if len(lines) > 1 else None
            if not header:
                errors.append(f"entry {index}: missing or malformed header line")
                prev = hash_in
                continue
            meta: dict[str, Any] = {}
            body_start = 1
            if meta_match:
                try:
                    meta = json.loads(meta_match.group(1))
                except json.JSONDecodeError:
                    errors.append(f"entry {index}: malformed meta line")
                body_start = 2
            body = "\n".join(lines[body_start:]).strip("\n")
            entries.append(
                Entry(
                    seq=index,
                    kind=header.group("kind"),
                    round=int(header.group("round")),
                    author=header.group("author"),
                    status=header.group("status"),
                    meta=meta,
                    body=body,
                    text=chunk,
                    prev=prev_in,
                    hash=hash_in,
                )
            )
            prev = hash_in
        return entries, self._parse_pending(pending), errors

    @staticmethod
    def _parse_pending(pending: str) -> list[PendingDirective]:
        text = pending.strip()
        if not text:
            return []
        blocks: list[tuple[str, str]] = []
        matches = list(HUMAN_HEADER_RE.finditer(text))
        if not matches:
            blocks.append(("", text))
        else:
            head = text[: matches[0].start()].strip()
            if head:
                blocks.append(("", head))
            for i, match in enumerate(matches):
                end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
                blocks.append((match.group("tags") or "", text[match.end():end]))
        directives: list[PendingDirective] = []
        for tags, body in blocks:
            body = re.sub(r"\A(?:\s*---\s*\n)+", "", body.strip("\n"))
            body = re.sub(r"(?:\n\s*---\s*)+\Z", "", body).strip()
            to, resume, action = parse_directive_tags(tags)
            if not body:
                if not resume:
                    continue
                body = "(resume requested without further instruction)"
            directives.append(PendingDirective(to=to, resume=resume, resume_action=action, body=body))
        return directives

    def verify(self) -> list[Entry]:
        entries, _, errors = self.read()
        if errors:
            raise IntegrityError(
                f"ledger integrity check failed for {self.path}:\n  - " + "\n  - ".join(errors)
                + "\nInspect the file; if the change is intentional run `agentic_loop.py reseal` with a reason."
            )
        return entries

    # -- writing -------------------------------------------------------------
    def create(self, entries: list[tuple[str, int, str, str, dict[str, Any], str]]) -> None:
        if self.exists():
            raise UsageError(f"run already exists: {self.path}")
        text = self.preamble()
        prev = GENESIS
        for seq, (kind, round_no, author, status, meta, body) in enumerate(entries, start=1):
            entry_text = render_entry_text(kind, round_no, author, status, meta, body)
            digest = seal_hash(prev, entry_text)
            text += f"\n---\n\n{entry_text}<!-- loop-seal v1 seq={seq} prev={prev} hash={digest} -->\n"
            prev = digest
        write_text_atomic(self.path, text)

    def pending_raw(self) -> str:
        """The unsealed text after the last seal (hand-appended directive blocks, or anything else)."""
        _, chunks, pending = self._split(read_text(self.path))
        return pending.strip()

    def append(self, new: list[tuple[str, int, str, str, dict[str, Any], str]], *, pending: str = "keep") -> list[Entry]:
        """Append new sealed entries. Returns the full entry list.

        pending: what to do with unsealed text after the last seal --
          "seal" (start of a turn: hand-appended blocks become HUMAN-DIRECTIVE entries first),
          "keep" (the default: leave it unsealed after the new entries), or
          "drop" (it was quarantined by the caller).
        Pending text is sealed only between turns (`seal_pending`), never while a role may have written it."""
        if pending not in ("seal", "keep", "drop"):
            raise ValueError(pending)
        with self.locked():
            entries = self.verify()
            text = read_text(self.path)
            preamble, chunks, pending_text = self._split(text)
            sealed_part = text[: len(preamble) + (chunks[-1][4] if chunks else 0)]
            prev = entries[-1].hash if entries else GENESIS
            seq = len(entries)
            current_round = entries[-1].round if entries else 0
            to_write: list[tuple[str, int, str, str, dict[str, Any], str]] = []
            for directive in (self._parse_pending(pending_text) if pending == "seal" else []):
                known = [t for t in directive.to if t in ("all", "author", "checker", *ROLES)]
                unknown = [t for t in directive.to if t not in known]
                action = directive.resume_action
                bad_action = action is not None and action not in RESUME_ACTIONS.get(self.kind, ())
                body, redactions = redact(directive.body)
                meta = {
                    # An unrecognised target must not silently drop the directive: it widens to everyone.
                    "to": known if known and not unknown else ["all"],
                    "to_unrecognised": unknown,
                    "resume": directive.resume,
                    # An invalid resume action would make every later step fail; fall back to the default action
                    # and keep the typo visible in the meta.
                    "resume_action": None if bad_action else action,
                    "source": "appended-to-ledger",
                    "recorded_at": utcnow(),
                    "redactions": redactions,
                }
                if bad_action:
                    meta["resume_action_unrecognised"] = action
                status = "RESUME" if directive.resume else "ACTIVE"
                if unicode_problem(body):
                    body = body.encode("utf-8", "replace").decode("utf-8")
                to_write.append((K_DIRECTIVE, current_round, "HUMAN", status, meta, body))
            to_write.extend(new)
            out = sealed_part.rstrip("\n") + "\n"
            for kind, round_no, author, status, meta, body in to_write:
                seq += 1
                entry_text = render_entry_text(kind, round_no, author, status, meta, body)
                digest = seal_hash(prev, entry_text)
                out += f"\n---\n\n{entry_text}<!-- loop-seal v1 seq={seq} prev={prev} hash={digest} -->\n"
                prev = digest
            if pending == "keep" and pending_text.strip():
                out += "\n" + pending_text.strip("\n") + "\n"
            write_text_atomic(self.path, out)
        return self.verify()

    def seal_pending(self) -> list[Entry]:
        _, pending, errors = self.read()
        if errors:
            self.verify()
        if pending:
            return self.append([], pending="seal")
        return self.verify()

    def reseal(self, reason: str) -> dict[str, list[int]]:
        """Re-seal the chain after a deliberate human edit. Reports entries whose content changed and entries
        whose link to the previous entry was broken (for example because an entry before them was deleted)."""
        with self.locked():
            text = read_text(self.path)
            preamble, chunks, pending = self._split(text)
            out = preamble.rstrip("\n") + "\n"
            prev = GENESIS
            changed: list[int] = []
            relinked: list[int] = []
            original_prev = GENESIS
            for seq, (chunk, seq_in, prev_in, hash_in, _) in enumerate(chunks, start=1):
                if not chunk.endswith("\n"):
                    chunk += "\n"
                if not HEADER_RE.match(chunk.split("\n", 1)[0]):
                    raise IntegrityError(f"entry {seq}: header line is malformed; fix it before resealing")
                digest = seal_hash(prev, chunk)
                # CONTENT changes, not seals that moved only because an earlier entry did.
                if seal_hash(prev_in, chunk) != hash_in:
                    changed.append(seq)
                # Broken links: the entry no longer follows the entry it was sealed after (deletion or reordering).
                if prev_in != original_prev or seq_in != seq:
                    relinked.append(seq)
                original_prev = hash_in
                out += f"\n---\n\n{chunk}<!-- loop-seal v1 seq={seq} prev={prev} hash={digest} -->\n"
                prev = digest
            if pending.strip():
                out += "\n" + pending.strip("\n") + "\n"
            write_text_atomic(self.path, out)
        entries = self.verify()
        last_round = entries[-1].round if entries else 0
        self.append([(K_AUDIT, last_round, "HUMAN", "RESEALED", {"changed": changed, "relinked": relinked, "at": utcnow()},
                      f"A human re-sealed this ledger. Entries with changed content: {changed or 'none'}. Entries "
                      f"relinked after a removal or reordering: {relinked or 'none'}.\n\nReason: {reason}")],
                    pending="keep")
        return {"changed": changed, "relinked": relinked}

    # -- locking -------------------------------------------------------------
    def locked(self) -> "_Lock":
        return _Lock(self.lock_path)


class _Lock:
    def __init__(self, path: Path, timeout: float = 15.0):
        self.path = path
        self.timeout = timeout
        self.fd: int | None = None

    def __enter__(self) -> "_Lock":
        deadline = time.monotonic() + self.timeout
        while True:
            try:
                self.fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(self.fd, f"pid={os.getpid()} at={utcnow()}\n".encode())
                return self
            except FileExistsError:
                if time.monotonic() > deadline:
                    raise LoopError(
                        f"ledger is locked by another loop process ({self.path}). If no loop is running, "
                        "remove it with `agentic_loop.py unlock`."
                    )
                time.sleep(0.2)

    def __exit__(self, *exc: Any) -> None:
        if self.fd is not None:
            os.close(self.fd)
        try:
            self.path.unlink()
        except FileNotFoundError:
            pass


# ---------------------------------------------------------------------------
# Requirements: acceptance criteria extraction
# ---------------------------------------------------------------------------

_AC_EXPLICIT_RE = re.compile(r"^\s*(?:[-*]\s+(?:\[[ xX]\]\s+)?)?\**(AC-\d+)\**\s*[:.)\-]\s*(.+?)\s*$", re.M)
_AC_CHECKBOX_RE = re.compile(r"^\s*[-*]\s+\[[ xX]\]\s+(.+?)\s*$", re.M)


def extract_criteria(text: str) -> list[dict[str, str]]:
    explicit = [(m.group(1).upper(), m.group(2)) for m in _AC_EXPLICIT_RE.finditer(text)]
    if explicit:
        seen: dict[str, str] = {}
        for ident, body in explicit:
            seen.setdefault(ident, body[:300])
        return [{"id": k, "text": v} for k, v in seen.items()]
    return [{"id": f"AC-{i}", "text": m.group(1)[:300]} for i, m in enumerate(_AC_CHECKBOX_RE.finditer(text), start=1)]


# ---------------------------------------------------------------------------
# State machines
# ---------------------------------------------------------------------------


@dataclass
class Action:
    kind: str  # plan|review|closure|verify|patch|resolution|escalate|accepted|escalated
    round: int
    reason: str = ""
    segment_start: int = 1

    @property
    def role(self) -> str | None:
        return ACTION_ROLE.get(self.kind)

    @property
    def is_model_turn(self) -> bool:
        return self.kind in ACTION_ROLE


TERMINAL_KINDS = frozenset({K_CLOSURE, K_ESC, K_RESOLUTION, K_VESC})


def _segment_start(entries: list[Entry], flow: tuple[str, ...]) -> tuple[int, Entry | None]:
    """Round budget restarts at the first flow entry after a RESUME directive that followed a terminal entry.

    A RESUME written while the loop is still running is only an ordinary directive: it must not extend the round
    budget of a loop that never stopped. Returns (segment_start_round, pending_resume_directive_or_None)."""
    start = 1
    pending: Entry | None = None
    last_flow: Entry | None = None
    for entry in entries:
        if entry.kind == K_DIRECTIVE and entry.meta.get("resume"):
            if last_flow is not None and last_flow.kind in TERMINAL_KINDS:
                pending = entry
        elif entry.kind in flow:
            last_flow = entry
            if pending is not None:
                start = entry.round
                pending = None
    return start, pending


def next_action(kind: str, entries: list[Entry], max_rounds: int) -> Action:
    if not any(e.kind == K_REQ for e in entries):
        raise IntegrityError("ledger has no INPUT-REQUIREMENTS entry; the run was not initialised by the engine")
    flow_kinds = FLOW_KINDS[kind]
    flow = [e for e in entries if e.kind in flow_kinds]
    seg_start, pending_resume = _segment_start(entries, flow_kinds)

    if kind == "debate":
        if not flow:
            return Action("plan", 1, "no plan was seeded; the planner writes round 1", 1)
        last = flow[-1]
        if last.kind in (K_CLOSURE, K_ESC):
            if pending_resume is None:
                return Action("accepted" if last.kind == K_CLOSURE else "escalated", last.round)
            requested = pending_resume.meta.get("resume_action") or "plan"
            if requested == "review":
                plans = [e for e in flow if e.kind == K_PLAN]
                if not plans:
                    raise UsageError("RESUME: review requested but there is no plan to review")
                return Action("review", plans[-1].round, "resumed by a human directive", plans[-1].round)
            if requested != "plan":
                raise UsageError(f"RESUME action {requested!r} is not valid for a debate (use plan or review)")
            return Action("plan", last.round + 1, "resumed by a human directive", last.round + 1)
        if last.kind == K_PLAN:
            return Action("review", last.round, segment_start=seg_start)
        if last.kind == K_REVIEW:
            if last.status == "APPROVED":
                return Action("closure", last.round, segment_start=seg_start)
            if last.status == "BLOCKED":
                return Action("escalate", last.round, "the reviewer reported BLOCKED", seg_start)
            if last.round - seg_start + 1 >= max_rounds:
                return Action("escalate", last.round, f"round limit reached ({max_rounds} rounds)", seg_start)
            return Action("plan", last.round + 1, segment_start=seg_start)
        raise IntegrityError(f"unsupported debate entry {last.kind}")

    # verify
    if not flow:
        return Action("verify", 1, segment_start=1)
    last = flow[-1]
    if last.kind in (K_RESOLUTION, K_VESC):
        if pending_resume is None:
            return Action("accepted" if last.kind == K_RESOLUTION else "escalated", last.round)
        reviews = [e for e in flow if e.kind == K_VERIFY]
        default = "patch" if reviews and reviews[-1].status == "CHANGES_REQUESTED" else "verify"
        requested = pending_resume.meta.get("resume_action") or default
        if requested not in ("patch", "verify"):
            raise UsageError(f"RESUME action {requested!r} is not valid for verification (use patch or verify)")
        return Action(requested, last.round + 1, "resumed by a human directive", last.round + 1)
    if last.kind == K_PATCH:
        return Action("verify", last.round, segment_start=seg_start)
    if last.kind == K_VERIFY:
        if last.status == "VERIFIED":
            return Action("resolution", last.round, segment_start=seg_start)
        if last.status == "BLOCKED":
            return Action("escalate", last.round, "the verifier reported BLOCKED", seg_start)
        if last.round - seg_start + 1 >= max_rounds:
            return Action("escalate", last.round, f"round limit reached ({max_rounds} rounds)", seg_start)
        return Action("patch", last.round + 1, segment_start=seg_start)
    raise IntegrityError(f"unsupported verification entry {last.kind}")


# ---------------------------------------------------------------------------
# Git helpers and gates
# ---------------------------------------------------------------------------


def git(root: Path, *args: str, check: bool = True, env: dict[str, str] | None = None) -> str:
    full_env = None
    if env:
        full_env = dict(os.environ)
        full_env.update(env)
    proc = subprocess.run(
        ["git", *args], cwd=root, capture_output=True, text=True, encoding="utf-8", errors="replace",
        env=full_env, timeout=120,
    )
    if check and proc.returncode != 0:
        raise LoopError(f"git {' '.join(args)} failed: {proc.stderr.strip()[:500]}")
    return proc.stdout.strip("\n")


def is_git_repo(root: Path) -> bool:
    try:
        return git(root, "rev-parse", "--is-inside-work-tree", check=False) == "true"
    except (OSError, subprocess.SubprocessError):
        return False


_RUNS_IGNORED: dict[str, bool] = {}


def _exclude_runs(cfg: Config) -> list[str]:
    """Pathspec that keeps the engine's own run files out of gates, diffs and round commits.

    When git already ignores the runs directory the plain "." is enough, and naming the ignored path in an
    exclude pathspec makes `git add` refuse to run, so the exclude is only added when it is needed."""
    key = str(cfg.root)
    if key not in _RUNS_IGNORED:
        probe = cfg.runs_rel() + "probe.md"
        _RUNS_IGNORED[key] = subprocess.run(["git", "check-ignore", "-q", probe], cwd=cfg.root).returncode == 0
    return ["."] if _RUNS_IGNORED[key] else [".", f":(exclude){cfg.runs_rel()}"]


def worktree_status(cfg: Config) -> list[str]:
    # --no-renames: a rename must show as a deletion plus an addition, so both paths reach the gates.
    # core.quotepath=false: non-ASCII paths come back verbatim, so their content can be hashed.
    out = git(cfg.root, "-c", "core.quotepath=false", "status", "--porcelain=v1", "--no-renames", "--untracked-files=all",
              "--", *_exclude_runs(cfg))
    return [line for line in out.split("\n") if line.strip()]


# Files that agent harnesses load automatically as instructions. A role that edits one of them could steer the
# next role's harness without the change ever reaching a prompt, so the gates watch their content even when git
# ignores them. Paths ending in "/" are directories, walked (bounded). `.claude/settings.local.json` is deliberately
# absent: in interactive sessions the host harness writes it when the user approves a tool ("always allow").
WATCHED_INSTRUCTION_PATHS = (
    "AGENTS.md",
    "AGENTS.override.md",
    "CLAUDE.md",
    "CLAUDE.local.md",
    "GEMINI.md",
    ".mcp.json",
    ".github/copilot-instructions.md",
    ".github/instructions/",
    ".github/prompts/",
    ".claude/settings.json",
    ".claude/commands/",
    ".codex/",
    ".vscode/mcp.json",
)
_WATCH_FILE_LIMIT = 500
_STATUS_HASH_LIMIT = 2000


def _file_digest(path: Path) -> str:
    try:
        if path.is_symlink():
            return "link:" + os.readlink(path)
        if path.is_dir():
            return "<dir>"
        with open(path, "rb") as handle:
            return hashlib.sha256(handle.read()).hexdigest()
    except FileNotFoundError:
        return "<missing>"
    except OSError as exc:
        return f"<unreadable:{exc.__class__.__name__}>"


def _watched_digests(root: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for item in WATCHED_INSTRUCTION_PATHS:
        path = root / item.rstrip("/")
        if item.endswith("/"):
            if not path.is_dir():
                continue
            for count, child in enumerate(sorted(p for p in path.rglob("*") if p.is_file())):
                if count >= _WATCH_FILE_LIMIT:
                    out[item + "<more files not watched>"] = "<truncated>"
                    break
                out[child.relative_to(root).as_posix()] = _file_digest(child)
        elif path.exists() or path.is_symlink():
            out[item] = _file_digest(path)
    return out


def _vcs_digest(root: Path) -> str:
    """Digest of repository metadata a role could use to hide work from the gates: the repository config (hooks
    path, excludes, aliases), the local exclude file, installed hooks, refs, and index entries flagged
    assume-unchanged or skip-worktree (which make `git status` ignore edits)."""
    parts: list[str] = []
    for name in ("config", "info/exclude", "info/attributes"):
        rel_path = git(root, "rev-parse", "--git-path", name, check=False)
        if rel_path:
            parts.append(f"{name}={_file_digest(root / rel_path)}")
    hooks_rel = git(root, "rev-parse", "--git-path", "hooks", check=False)
    hooks = root / hooks_rel if hooks_rel else None
    if hooks and hooks.is_dir():
        for hook in sorted(p for p in hooks.iterdir() if p.is_file() and not p.name.endswith(".sample")):
            parts.append(f"hook:{hook.name}={_file_digest(hook)}")
    parts.append("refs=" + sha256_text(git(root, "for-each-ref", "--format=%(refname) %(objectname)", "refs/heads", "refs/tags", check=False)))
    flagged = [line for line in git(root, "ls-files", "-v", check=False).split("\n") if line[:1] and (line[0].islower() or line[0] == "S")]
    parts.append("flagged=" + sha256_text("\n".join(flagged)))
    return sha256_text("\n".join(parts))


def snapshot(cfg: Config) -> dict[str, Any] | None:
    if not is_git_repo(cfg.root):
        return None
    root = cfg.root
    head = git(root, "rev-parse", "HEAD", check=False) or None
    branch = git(root, "branch", "--show-current", check=False)
    status = worktree_status(cfg)
    # Content of every dirty path, so a further edit to an already-modified file is still a change.
    contents = {p: _file_digest(root / p) for p in _status_paths(status)[:_STATUS_HASH_LIMIT]}
    return {
        "head": head,
        "branch": branch,
        "status": status,
        "status_digest": sha256_text(json.dumps([status, contents], sort_keys=True)),
        "contents": contents,
        "watched": _watched_digests(root),
        "vcs": _vcs_digest(root),
    }


def _watched_changes(before: dict[str, Any], after: dict[str, Any]) -> list[str]:
    old = before.get("watched") or {}
    new = after.get("watched") or {}
    return sorted(p for p in set(old) | set(new) if old.get(p) != new.get(p))


def _is_ignored(root: Path, path: str) -> bool:
    return subprocess.run(["git", "check-ignore", "-q", "--no-index", path], cwd=root).returncode == 0


def resolve_base(cfg: Config, explicit: str | None) -> str | None:
    if not is_git_repo(cfg.root):
        return None
    candidates = [explicit] if explicit else []
    configured = str(cfg.git.get("base_ref") or "")
    if configured:
        candidates.append(configured)
    candidates += ["origin/HEAD", "origin/main", "origin/master", "main", "master"]
    for candidate in candidates:
        if candidate and git(cfg.root, "rev-parse", "--verify", "--quiet", f"{candidate}^{{commit}}", check=False):
            return candidate
    return None


def pre_turn_gate(cfg: Config, role: str) -> dict[str, Any]:
    snap = snapshot(cfg)
    if snap is None:
        raise UsageError("the loops require a git repository: the workspace gates compare git state before and after "
                         "every role turn")
    if role != "fixer":
        return snap
    if not snap["branch"]:
        raise UsageError("refusing to run a fixer turn on a detached HEAD; check out a work branch")
    protected = [str(b) for b in cfg.git.get("protected_branches", [])]
    if snap["branch"] in protected:
        raise UsageError(
            f"refusing to run a fixer turn on protected branch {snap['branch']!r}; check out a work branch "
            "(git.protected_branches)"
        )
    if snap["status"]:
        raise UsageError(
            "a fixer turn needs a clean working tree, because its round commit must hold only the fixer's "
            "edits. Commit or discard these first:\n  " + "\n  ".join(snap["status"][:20])
        )
    return snap


def _owned_violations(cfg: Config, paths: Iterable[str]) -> list[str]:
    owned = [p.rstrip("/") for p in cfg.loop_owned_paths()]
    runs = cfg.runs_rel().rstrip("/")
    bad = []
    for path in paths:
        norm = path.replace("\\", "/").strip('"')
        if norm == runs or norm.startswith(runs + "/"):
            continue
        for prefix in owned:
            if norm == prefix or norm.startswith(prefix + "/"):
                bad.append(norm)
                break
    return bad


def _status_paths(lines: list[str]) -> list[str]:
    paths = []
    for line in lines:
        item = line[3:]
        if " -> " in item:
            item = item.split(" -> ", 1)[1]
        paths.append(item.strip().strip('"'))
    return paths


def post_readonly_gate(cfg: Config, role: str, before: dict[str, Any] | None) -> None:
    if before is None:
        raise GateError(f"missing pre-turn snapshot for the {role} turn")
    after = snapshot(cfg)
    if after is None:
        raise GateError("the repository is no longer a git repository after the turn")
    problems = []
    if after["branch"] != before["branch"]:
        problems.append(f"branch changed from {before['branch']!r} to {after['branch']!r}")
    if after["head"] != before["head"]:
        problems.append(f"HEAD moved from {before['head']} to {after['head']}")
    if after["status_digest"] != before["status_digest"]:
        changed = set(after["status"]) ^ set(before["status"])
        old_c, new_c = before.get("contents") or {}, after.get("contents") or {}
        changed |= {f"(content) {p}" for p in set(old_c) & set(new_c) if old_c[p] != new_c[p]}
        problems.append("working tree changed:\n    " + "\n    ".join(sorted(changed)[:20]))
    watched = _watched_changes(before, after)
    if watched:
        problems.append("agent instruction files changed: " + ", ".join(watched[:20]))
    if before.get("vcs") and after.get("vcs") != before.get("vcs"):
        problems.append("repository metadata changed (git config, hooks, refs, excludes or index flags)")
    if problems:
        raise GateError(
            f"the {role} turn is read-only but it modified the workspace: " + "; ".join(problems)
            + ". Inspect and restore the workspace (or add generated artefacts to .gitignore) before resuming."
        )


def post_fixer_gate(cfg: Config, run_id: str, round_no: int, before: dict[str, Any]) -> dict[str, Any]:
    root = cfg.root
    after = snapshot(cfg)
    if after is None:
        raise GateError("the repository is no longer a git repository after the fixer turn")
    if after["branch"] != before["branch"]:
        raise GateError(f"the fixer changed branches (expected {before['branch']!r}, found {after['branch']!r})")
    head = after["head"]
    if head != before["head"]:
        # The fixer never runs version control; the engine makes the round commit. A moved HEAD means the role
        # committed, reset or rebased on its own, and its own commits would bypass the loop-owned-path check.
        raise GateError(f"the fixer moved HEAD from {before['head']} to {head}; only the engine commits fixer rounds")
    if before.get("vcs") and after.get("vcs") != before.get("vcs"):
        raise GateError("the fixer changed repository metadata (git config, hooks, refs, excludes or index flags), "
                        "which could hide edits from the loop")
    hidden = [p for p in _watched_changes(before, after) if _is_ignored(root, p)]
    if hidden:
        raise GateError("the fixer changed agent instruction files that git ignores, so the change would not reach the "
                        "round commit or the verifier: " + ", ".join(hidden[:20]))
    changed = git(root, "-c", "core.quotepath=false", "diff", "--name-only", "--no-renames", before["head"], "--",
                  *_exclude_runs(cfg)).split("\n")
    changed += _status_paths(after["status"])
    changed = sorted({c for c in changed if c.strip()})
    owned = _owned_violations(cfg, changed)
    if owned:
        raise GateError(
            "the fixer modified loop-owned paths (git.loop_owned_paths), which the role being judged may not "
            "change: " + ", ".join(owned[:20])
        )
    commit_sha = None
    if worktree_status(cfg):
        git(root, "add", "-A", "--", *_exclude_runs(cfg))
        subject = str(cfg.git.get("commit_message") or "loop({id}): apply fixer round {round} edits").format(
            id=run_id, round=round_no
        )
        args = ["commit", "-m", subject]
        trailer = str(cfg.git.get("commit_trailer") or "").strip()
        if trailer:
            args += ["-m", trailer]
        env = {}
        name = str(cfg.git.get("author_name") or "").strip()
        email = str(cfg.git.get("author_email") or "").strip()
        if name and email:
            env = {"GIT_AUTHOR_NAME": name, "GIT_AUTHOR_EMAIL": email, "GIT_COMMITTER_NAME": name, "GIT_COMMITTER_EMAIL": email}
        try:
            git(root, *args, env=env or None)
        except LoopError as exc:
            raise GateError(f"could not commit the fixer's edits: {exc}") from exc
        commit_sha = git(root, "rev-parse", "HEAD")
    if worktree_status(cfg):
        raise GateError("fixer edits remain uncommitted after the round commit; every round must end on a clean tree")
    return {"commit": commit_sha, "files_changed": len(changed)}


# ---------------------------------------------------------------------------
# Run context
# ---------------------------------------------------------------------------


class Run:
    def __init__(self, cfg: Config, kind: str, run_id: str):
        if kind not in KINDS:
            raise UsageError(f"kind must be one of {', '.join(KINDS)}")
        if not RUN_ID_RE.match(run_id):
            raise UsageError("run id must be 1-64 chars: letters, digits, '.', '_', '-' (start with a letter or digit)")
        self.cfg = cfg
        self.kind = kind
        self.run_id = run_id
        self.dir = cfg.runs_dir / run_id / kind
        self.turns = self.dir / "turns"
        self.artifacts = self.dir / "artifacts"
        self.state_path = self.dir / "state.json"
        self.ledger = Ledger(self.dir / "ledger.md", kind, run_id)

    def load_state(self) -> dict[str, Any]:
        if self.state_path.is_file():
            try:
                return json.loads(read_text(self.state_path))
            except json.JSONDecodeError:
                return {}
        return {}

    def save_state(self, state: dict[str, Any]) -> None:
        write_text_atomic(self.state_path, json.dumps(state, indent=2, sort_keys=True) + "\n")

    def run_settings(self, entries: list[Entry]) -> dict[str, Any]:
        req = next((e for e in entries if e.kind == K_REQ), None)
        return dict(req.meta.get("run", {})) if req else {}


# ---------------------------------------------------------------------------
# Role instructions (built-in; projects append their own per role)
# ---------------------------------------------------------------------------

COMMON_RULES = """\
- Everything you need is in this task file or in files it names. Do not rely on memory of earlier turns; the loop
  ledger is the only shared state between turns.
- Never edit the loop's own files ({owned}) and never run version-control commands that change state (commit, push,
  reset, checkout, switch, rebase, merge, stash, branch, tag).
- Secrets: never reproduce a password, token, API key or other secret value, not even as evidence. Refer to it by
  its key name, say whether it is stored in plain text or as a `${{VAR}}` reference, and write `<redacted:NAME>` to
  show where it sits. The engine scrubs familiar secret formats as a safety net, but it cannot recognise them all;
  any secret in a reply is a defect.
- Do not add the loop's machine-readable header; the engine adds it.
- Reply with ONLY the output the Output contract requests: no preamble, no closing remarks."""

ACCESS_RULES = {
    "read": "- This is a read-only turn: inspect files and documentation, but do not create, modify or delete any file, "
    "and do not run commands that write. Any workspace change fails the turn.",
    "verify": "- This is a verification turn: you may run read-only commands, tests and builds, but you must not create, "
    "modify or delete files. If a command would write artefacts that version control does not ignore, do not run it; "
    "use deferred evidence instead. Any change to the working tree fails the turn.",
    "edit": "- This is an implementation turn: make real edits to code, tests and documentation in this working tree. "
    "Do not stage, commit, push, or create/switch branches; the engine commits your edits after your turn. Remove "
    "scratch files you created and leave exactly the edits you intend.",
}

ROLE_INSTRUCTIONS = {
    "planner": """\
- You own the plan. If there is no plan yet, write it; otherwise REVISE the latest plan to address every point in
  the latest review. Preserve the plan's structure unless the review requires a structural change, and add any
  required section the plan lacks.
- Start from the requirements, not from the previous plan: map every acceptance criterion to the plan step that
  satisfies it and to the check that will prove it.
- State the rule this change establishes as an INVARIANT: a statement that, when broken, produces exactly the
  reported problem. Identify the layer responsible for it and change that layer. Where no such layer exists yet,
  introducing it is the change. A plan that cannot state its invariant is not ready; say so.
- Find the true root cause(s), not the first failing symptom. Evaluate product and user behaviour, not only tests.
- Prefer the minimal change that restores the invariant without sacrificing quality. Anything beyond it
  (alternative paths, optimisations, refactors) goes under "Out of Scope / Follow-ups".
- Reuse existing modules, helpers, tests, scripts and docs; justify every new artefact.
- Address the branch and workspace approach, which documents change, how deep verification goes (focused tests,
  regression coverage, hands-on product checks, checks against real data or environments), and what the rollout or
  any data change involves.
- Split execution into slices an implementing agent can run independently; mark dependencies and safe parallelism.
- Investigate the repository as deeply as needed. Tie major claims to observed code or behaviour; do not be vague.
- When revising, answer each review point under "Response to Review": accepted (what changed) or rejected (with
  concrete evidence).
- The whole plan must fit in {max_chars} characters. Prefer precision over length.""",
    "reviewer": """\
- Review the plan under review against the requirements, the project contract and the repository. Inspect the
  relevant implementation, tests, fixtures, scripts and docs before deciding.
- Your verdict is one of APPROVED, CHANGES_REQUESTED or BLOCKED.
- CHANGES_REQUESTED when the plan lacks an invariant that, once broken, reproduces the problem. Statements about
  responsibility ("module X handles Y") do not count: any edit inside module X would satisfy them, so they cannot
  stop a fix from landing in the wrong place.
- CHANGES_REQUESTED if the proposed change does not modify the owning layer (for example it adds a guard at a
  downstream call site instead).
- CHANGES_REQUESTED if any acceptance criterion is unmapped, or mapped to no verifiable check.
- CHANGES_REQUESTED for plans that confuse symptoms with root causes, stay test-only where product behaviour needs
  evaluation, or skip verification depth, documentation impact, reuse reasoning, minimal-change reasoning or
  execution slices.
- CHANGES_REQUESTED for new files, helpers or tests proposed without explaining why existing assets are
  insufficient, and for surplus scope beyond the minimal invariant-restoring change (it belongs in separate work).
- APPROVED is for a plan that is specific, checkable and thoroughly reasoned, so an implementer could follow it
  without guessing. A vague approval is not acceptable, and an approval carries no conditions or required changes.
- When requesting changes, list each one in `required_changes`, specific enough for the planner to act on.
- BLOCKED is only for progress that depends on a person: a decision only they can make, or a requirement that is
  missing. Write that exact question in `blocking_question`.
- Give an assessment specific to this work item, supported by the artefacts you examined.""",
    "closer": """\
- The reviewer approved the plan. Write the CONSOLIDATED accepted plan the build phase will execute: the latest
  plan with every adjustment the approval and earlier reviews required applied, without re-litigating decisions.
- Keep the invariant and owning layer, the requirements traceability, the verification path, the execution slices
  and their dependencies explicit. An implementing agent must be able to execute it with minimal reinterpretation.""",
    "verifier": """\
- The build phase believes this work item is complete. Independently, strictly and adversarially verify whether it
  actually is. Do not trust summaries (including earlier patch notes) without checking them against the repository
  and observed behaviour.
- Inspect the diff, the implementation, tests, fixtures, scripts, docs and the accepted plan.
- Hold the change to the project contract. Identify the invariant it establishes and the layer responsible for it,
  and check that the diff changes that layer instead of guarding a caller further downstream. A change that behaves
  correctly but breaks the contract gets CHANGES_REQUESTED, not VERIFIED.
- Compare the diff with the smallest edit that would restore the invariant. Anything extra, such as a second code
  path, an optimisation or a refactor, belongs in separate work: request changes and ask for it to be split out.
- VERIFIED needs evidence. Give at least one `executed` item: passing output from the reproducer, or from tests or
  commands that exercise the change, with the command and what you observed. Only when this environment cannot run
  it (sandbox, network, permissions) may you give a `deferred` item instead, naming the exact suite, job or check
  that will run it and why it cannot run here. Reading and reasoning alone never earn VERIFIED.
- Report every acceptance criterion in `criteria` (met / unmet / not-applicable / unverifiable) with its evidence.
  VERIFIED requires no `unmet` criterion; `unverifiable` is acceptable only alongside a `deferred` evidence item.
- CHANGES_REQUESTED when the problem is only partly solved, the evidence falls short, or the implementation needs
  tightening. Make each required change specific in `required_changes`.
- BLOCKED is only for verification you cannot do credibly without a person: a decision, an environment you lack,
  or a dependency that is unavailable. Ask the exact question in `blocking_question`.
- Treat the change as unproven until the evidence says otherwise. Name concrete risks, regressions and gaps in
  testing.""",
    "fixer": """\
- The latest verification found problems. Address every substantive point directly with real edits.
- Judge every finding on its merits; do not accept or reject any by default. Where a finding is wrong or
  exaggerated, show the evidence and leave that part as it is.
- Make the smallest change that fully solves the work item without lowering quality, and follow the project
  contract: fix the layer responsible for the invariant, not a symptom further downstream.
- Build on what the repository already has (functions, tests, helpers, scripts, docs). Touch only the files this
  work needs, and leave unrelated local changes alone.
- Run targeted validation appropriate to your changes when the environment allows, and report results honestly.
- Your reply is a patch summary for the next verifier: what you changed, why, and what you verified.""",
    "resolver": """\
- The verifier accepted the resolution. Write the closure for the landing phase: the verified resolution, the
  accepted approach, the expected behaviour, the evidence trail that supports closure, and every remaining watchout
  or check that must still happen during landing (for example deferred checks the verifier named).
- Keep it concise, structured and trustworthy for a later agent or human.""",
}

MARKDOWN_HEADINGS = {
    "planner": [
        "Summary", "Response to Review", "Requirements Traceability", "Invariant and Owning Layer", "Root Cause",
        "Minimal Change", "Files and Changes", "Reuse Existing Artifacts", "Verification", "Documentation Impact",
        "Branch and Rollout", "Execution Slices", "Out of Scope / Follow-ups", "Risks and Open Questions",
    ],
    "closer": ["Accepted Plan Summary", "Accepted Plan", "Implementation Checks", "Execution Slices"],
    "fixer": ["Summary", "Findings Addressed", "Files Edited", "Checks Run", "Open Risks"],
    "resolver": ["Outcome", "Evidence", "Follow-up Checks"],
}
# Headings a reply MUST contain (validated, retried with feedback when missing).
REQUIRED_HEADINGS = {
    "planner": ["Requirements Traceability", "Invariant", "Verification"],
    "planner_revision": ["Response to Review"],
    "closer": ["Accepted Plan"],
    "resolver": ["Evidence"],
}

REVIEW_EXAMPLE = {
    "status": "CHANGES_REQUESTED",
    "review_markdown": "Assessment: ...\n\nFindings\n- ...\n\nApproval bar\n- ...",
    "required_changes": ["..."],
    "blocking_question": None,
}
VERIFY_EXAMPLE = {
    "status": "CHANGES_REQUESTED",
    "verification_markdown": "Assessment: ...\n\nFindings\n- ...\n\nVerification performed\n- ...",
    "evidence": [{"kind": "executed", "what": "...", "result": "..."}],
    "criteria": [{"id": "AC-1", "status": "met", "evidence": "..."}],
    "required_changes": ["..."],
    "blocking_question": None,
}


def json_schema(action: str, cfg: Config) -> dict[str, Any]:
    """Provider-facing JSON Schema (strict: every property required, no extras)."""
    text_key = "review_markdown" if action == "review" else "verification_markdown"
    statuses = DEBATE_REVIEW_STATUSES if action == "review" else VERIFY_STATUSES
    props: dict[str, Any] = {
        "status": {"type": "string", "enum": list(statuses)},
        text_key: {"type": "string", "minLength": cfg.min_review_chars, "maxLength": cfg.max_markdown_chars},
        "required_changes": {"type": "array", "items": {"type": "string"}},
        "blocking_question": {"type": ["string", "null"]},
    }
    if action == "verify":
        props["evidence"] = {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "kind": {"type": "string", "enum": list(EVIDENCE_KINDS)},
                    "what": {"type": "string"},
                    "result": {"type": "string"},
                },
                "required": ["kind", "what", "result"],
                "additionalProperties": False,
            },
        }
        props["criteria"] = {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string"},
                    "status": {"type": "string", "enum": list(CRITERION_STATUSES)},
                    "evidence": {"type": "string"},
                },
                "required": ["id", "status", "evidence"],
                "additionalProperties": False,
            },
        }
    return {"type": "object", "properties": props, "required": list(props), "additionalProperties": False}


# ---------------------------------------------------------------------------
# Prompt assembly
# ---------------------------------------------------------------------------


def _latest(entries: list[Entry], kind: str) -> Entry | None:
    return next((e for e in reversed(entries) if e.kind == kind), None)


def _directives_for(entries: list[Entry], role: str) -> list[Entry]:
    side_group = "author" if role in AUTHOR_ROLES else "checker"
    out = []
    for entry in entries:
        if entry.kind != K_DIRECTIVE:
            continue
        to = [t.lower() for t in entry.meta.get("to", ["all"])]
        if "all" in to or role in to or side_group in to:
            out.append(entry)
    return out


def _context_files(cfg: Config) -> tuple[list[str], list[str]]:
    """Return (inlined_sections, referenced_paths)."""
    inlined: list[str] = []
    referenced: list[str] = []
    budget = int(cfg.context.get("inline_max_chars", 40000))
    for pattern in cfg.context.get("files", []) or []:
        matches = sorted(cfg.root.glob(str(pattern))) if any(ch in str(pattern) for ch in "*?[") else [cfg.root / str(pattern)]
        for path in matches:
            if not path.is_file():
                continue
            content = read_text(path)
            if len(content) <= budget:
                budget -= len(content)
                inlined.append(f"### {rel(cfg.root, path)}\n\n{content.strip()}")
            else:
                referenced.append(rel(cfg.root, path))
    return inlined, referenced


def _run_context_commands(cfg: Config, role: str, kind: str, values: dict[str, str]) -> list[str]:
    out: list[str] = []
    for spec in cfg.context.get("commands", []) or []:
        if not isinstance(spec, dict):
            continue
        roles = [r.lower() for r in spec.get("roles", ["all"])]
        kinds = [k.lower() for k in spec.get("kinds", list(KINDS))]
        group = "author" if role in AUTHOR_ROLES else "checker"
        if kind not in kinds or not ("all" in roles or role in roles or group in roles):
            continue
        argv = spec.get("run")
        if isinstance(argv, str):
            argv = argv.split()
        if not argv:
            continue
        try:
            argv = [str(a).format(**values) for a in argv]
        except (KeyError, IndexError):
            out.append(f"### {spec.get('name', argv[0])}\n\n(skipped: unknown placeholder in command)")
            continue
        name = spec.get("name") or " ".join(argv)
        try:
            exe = shutil.which(argv[0]) or argv[0]
            proc = subprocess.run(
                [exe, *argv[1:]], cwd=cfg.root, capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=int(spec.get("timeout_seconds", 60)),
            )
            text = (proc.stdout + ("\n" + proc.stderr if proc.stderr.strip() else "")).strip()
            text = f"(exit {proc.returncode})\n{text}"
        except (OSError, subprocess.SubprocessError) as exc:
            text = f"(command failed: {type(exc).__name__})"
        text, _ = redact(text)
        out.append(f"### {name}\n\n```text\n{bounded(text, int(spec.get('max_chars', 8000)), 'command output')}\n```")
    return out


def _git_context(run: Run, entries: list[Entry], turn_tag: str) -> tuple[str, dict[str, str]]:
    cfg = run.cfg
    values = {"id": run.run_id, "root": str(cfg.root), "base": "", "merge_base": ""}
    if not is_git_repo(cfg.root):
        return "Not a git repository.", values
    branch = git(cfg.root, "branch", "--show-current", check=False) or "(detached)"
    head = git(cfg.root, "rev-parse", "HEAD", check=False) or "(no commits)"
    status = worktree_status(cfg)
    lines = [f"Branch: {branch}", f"HEAD: {head}", "Working tree: " + ("clean" if not status else f"{len(status)} changed path(s)")]
    build = _latest(entries, K_BUILD)
    base = (build.meta.get("base_ref") if build else None) or resolve_base(cfg, None)
    if base:
        merge_base = git(cfg.root, "merge-base", base, "HEAD", check=False)
        values.update(base=base, merge_base=merge_base)
        if merge_base and run.kind == "verify":
            log = git(cfg.root, "log", "--oneline", "-n", "50", f"{merge_base}..HEAD", check=False)
            stat = git(cfg.root, "diff", "--stat", f"{merge_base}...HEAD", "--", *_exclude_runs(cfg), check=False)
            diff = git(cfg.root, "diff", f"{merge_base}...HEAD", "--", *_exclude_runs(cfg), check=False)
            diff, _ = redact(diff)
            diff_path = run.turns / f"{turn_tag}.diff"
            write_text_atomic(diff_path, bounded(diff, 2_000_000, "diff"))
            lines += [
                f"Base: {base} (merge-base {merge_base})",
                "Commits since base:",
                "```text",
                log or "(none)",
                "```",
                "Diff stat since base:",
                "```text",
                stat or "(no changes since base)",
                "```",
                f"Full diff since base: `{rel(cfg.root, diff_path)}` (read it).",
            ]
        else:
            lines.append(f"Base: {base}")
    top = []
    for entry in sorted(cfg.root.iterdir(), key=lambda p: p.name.lower()):
        if entry.name in {".git", "node_modules", ".venv", "venv", "__pycache__"}:
            continue
        top.append(entry.name + ("/" if entry.is_dir() else ""))
        if len(top) >= 30:
            break
    lines += ["Top-level entries: " + ", ".join(top)]
    return "\n".join(lines), values


def _render_history(cfg: Config, entries: list[Entry], kind: str, exclude: set[int]) -> str:
    flow = [e for e in entries if e.kind in FLOW_KINDS[kind] and e.seq not in exclude]
    flow = flow[-cfg.history_entries:] if cfg.history_entries > 0 else []
    if not flow:
        return "None."
    rendered = []
    for e in flow:
        rendered.append(f"{e.header}\n\n{bounded(e.body, cfg.history_entry_chars, 'history entry')}")
    return "\n\n---\n\n".join(rendered)


def _project_instructions(cfg: Config, role: str) -> str:
    folder = cfg.root / str(cfg.context.get("instructions_dir", ".agentic-loop/instructions"))
    parts = []
    for name, label in (("all.md", "all roles"), (f"{role}.md", role)):
        path = folder / name
        if path.is_file():
            text = re.sub(r"<!--.*?-->", "", read_text(path), flags=re.S).strip()
            if text:
                parts.append(f"Project instructions for {label} (`{rel(cfg.root, path)}`):\n\n{text}")
    return "\n\n".join(parts)


def _output_contract(cfg: Config, action: str, role: str, revision: bool, criteria: list[dict[str, str]]) -> str:
    if action in JSON_ACTIONS:
        example = REVIEW_EXAMPLE if action == "review" else VERIFY_EXAMPLE
        text_key = "review_markdown" if action == "review" else "verification_markdown"
        statuses = DEBATE_REVIEW_STATUSES if action == "review" else VERIFY_STATUSES
        lines = [
            "Your whole reply is one JSON object (RFC 8259): keys and strings in double quotes, line breaks inside",
            "strings written as \\n, and no comments, trailing commas, code fences or text around it.",
            f"- `status`: exactly one of {', '.join(statuses)}.",
            f"- `{text_key}`: your full assessment as Markdown, at least {cfg.min_review_chars} characters (whitespace runs count once) and",
            f"  at most {cfg.max_markdown_chars}. It must be specific to this work item and supported by the artefacts you",
            "  examined. Do not pad it to reach the minimum; a copy of the example is rejected.",
            "- `required_changes`: array of strings. Non-empty for CHANGES_REQUESTED; empty for the accepting status.",
            "- `blocking_question`: a string for BLOCKED (the exact question a human must answer); otherwise null.",
        ]
        if action == "verify":
            ids = ", ".join(c["id"] for c in criteria) or "(none were extracted; return an empty array or criteria you derive, ids AC-n)"
            lines += [
                "- `evidence`: array of {kind, what, result}. kind `executed` = you ran it (what = exact command or steps,",
                "  result = observed outcome); kind `deferred` = it cannot run here (what = the specific suite/job/check that",
                "  will run it, result = why it could not run here). VERIFIED needs at least one item.",
                f"- `criteria`: one {{id, status, evidence}} per acceptance criterion; ids: {ids}.",
                f"  status is one of {', '.join(CRITERION_STATUSES)}.",
            ]
        lines += ["", "Example shape (replace every value; keep every key):", "```json", json.dumps(example, indent=2), "```"]
        return "\n".join(lines)
    headings = list(MARKDOWN_HEADINGS.get(role, []))
    if role == "planner" and not revision:
        headings = [h for h in headings if h != "Response to Review"]
    required = list(REQUIRED_HEADINGS.get(role, []))
    if role == "planner" and revision:
        required += REQUIRED_HEADINGS["planner_revision"]
    lines = [
        "Respond with Markdown only, using these `##` sections in this order (omit none; write \"None\" where nothing applies):",
        "",
        *[f"## {h}" for h in headings],
        "",
        f"Required sections (validated): {', '.join(required) or 'none'}.",
        f"Length: at least {cfg.min_markdown_chars} and at most {cfg.max_markdown_chars} characters.",
    ]
    return "\n".join(lines)


def build_prompt(run: Run, entries: list[Entry], action: Action, author: str, attempt: int, errors: list[str], turn_tag: str) -> str:
    cfg = run.cfg
    role = action.role or ""
    side = cfg.side_for(role, author)
    access = ROLE_ACCESS[role]
    req = _latest(entries, K_REQ)
    criteria = list(req.meta.get("criteria", [])) if req else []
    shown: set[int] = set()
    sections: list[str] = []

    title_kind = "planning debate" if run.kind == "debate" else "verification loop"
    sections.append(
        f"# Task: {ROLE_TITLE[role]} -- {title_kind} for work item `{run.run_id}`, round {action.round}\n\n"
        f"You are the {ROLE_TITLE[role]} in an automated {title_kind}. Two different models take opposing roles: one side "
        "authors (plans, fixes, closes) and the other side independently checks (reviews, verifies). You are on the "
        f"{'author' if role in AUTHOR_ROLES else 'checker'} side (`{side.name}`). Work carefully: your output is "
        "validated by the loop engine before it is recorded."
    )
    if attempt > 1 and errors:
        sections.append(
            f"## Previous attempt rejected (attempt {attempt} of {cfg.max_attempts})\n\n"
            "The loop engine rejected your previous reply for these reasons. Fix every one of them:\n\n"
            + "\n".join(f"- {e}" for e in errors)
        )
    owned = ", ".join(f"`{p}`" for p in cfg.loop_owned_paths()) or "`.agentic-loop/`"
    sections.append("## Operating rules\n\n" + COMMON_RULES.format(owned=owned) + "\n" + ACCESS_RULES[access])

    directives = _directives_for(entries, role)
    if directives:
        rendered = []
        for d in directives[-12:]:
            scope = ", ".join(d.meta.get("to", ["all"]))
            rendered.append(f"### Directive {d.seq} (round {d.round}, to: {scope})\n\n{bounded(d.body, 8000, 'directive')}")
            shown.add(d.seq)
        omitted = len(directives) - len(rendered)
        lead = (
            "Human directives take priority over the default instructions in this file when they conflict. They never "
            "override the output contract or the operating rules."
        )
        if omitted > 0:
            lead += f" ({omitted} older directive(s) omitted; see the ledger.)"
        sections.append("## Human directives\n\n" + lead + "\n\n" + "\n\n".join(rendered))

    if req:
        shown.add(req.seq)
        crit = "\n".join(f"- **{c['id']}**: {c['text']}" for c in criteria) or "(no enumerated acceptance criteria found)"
        sections.append(f"## Requirements\n\n{bounded(req.body, 40000, 'requirements')}\n\n### Acceptance criteria (as extracted)\n\n{crit}")

    for ctx_entry in [e for e in entries if e.kind == K_CONTEXT]:
        shown.add(ctx_entry.seq)
        label = ctx_entry.meta.get("source") or f"context {ctx_entry.seq}"
        sections.append(f"## Run context: {label}\n\n{bounded(ctx_entry.body, 40000, 'run context')}")

    revision = False
    if run.kind == "debate":
        plans = [e for e in entries if e.kind == K_PLAN]
        reviews = [e for e in entries if e.kind == K_REVIEW]
        if action.kind == "plan":
            if plans:
                revision = True
                shown.add(plans[-1].seq)
                sections.append(f"## Current plan (round {plans[-1].round}, by {plans[-1].author})\n\n{plans[-1].body}")
            if reviews:
                shown.add(reviews[-1].seq)
                sections.append(f"## Review to address (round {reviews[-1].round}, {reviews[-1].status})\n\n{reviews[-1].body}")
        elif action.kind == "review":
            plan = plans[-1] if plans else None
            if plan is None:
                raise IntegrityError("cannot review: no plan in the ledger")
            shown.add(plan.seq)
            sections.append(f"## Plan under review (round {plan.round}, by {plan.author})\n\n{plan.body}")
        elif action.kind == "closure":
            if plans:
                shown.add(plans[-1].seq)
                sections.append(f"## Approved plan (round {plans[-1].round})\n\n{plans[-1].body}")
            if reviews:
                shown.add(reviews[-1].seq)
                sections.append(f"## Approval review\n\n{reviews[-1].body}")
    else:
        plan = _latest(entries, K_INPUT_PLAN)
        if plan:
            shown.add(plan.seq)
            sections.append(f"## Accepted plan\n\n{bounded(plan.body, 60000, 'accepted plan')}")
        build = _latest(entries, K_BUILD)
        if build:
            shown.add(build.seq)
            sections.append(f"## Build notes\n\n{build.body}")
        verifies = [e for e in entries if e.kind == K_VERIFY]
        patches = [e for e in entries if e.kind == K_PATCH]
        if action.kind == "patch" and verifies:
            shown.add(verifies[-1].seq)
            sections.append(f"## Verification to address (round {verifies[-1].round}, {verifies[-1].status})\n\n{verifies[-1].body}")
        if action.kind == "resolution":
            if verifies:
                shown.add(verifies[-1].seq)
                sections.append(f"## Accepting verification (round {verifies[-1].round})\n\n{verifies[-1].body}")
            if patches:
                shown.add(patches[-1].seq)
                sections.append(f"## Latest patch notes\n\n{patches[-1].body}")
        evidence_cmds = [str(c) for c in cfg.verify.get("evidence_commands", []) or []]
        if action.kind in ("verify", "patch") and evidence_cmds:
            sections.append(
                "## Project verification commands\n\nThe project names these commands as the standard executable evidence. "
                "Run the ones relevant to this change (verifier: as evidence; fixer: as validation):\n\n"
                + "\n".join(f"- `{c}`" for c in evidence_cmds)
            )

    contract_path = cfg.root / str(cfg.context.get("contract") or "")
    if cfg.context.get("contract") and contract_path.is_file():
        sections.append(
            f"## Project contract (`{rel(cfg.root, contract_path)}`)\n\nEvery plan, review, patch and verification is judged "
            f"against this contract.\n\n{bounded(read_text(contract_path).strip(), 20000, 'contract')}"
        )

    git_text, values = _git_context(run, entries, turn_tag)
    sections.append(f"## Repository context\n\n{git_text}")
    inlined, referenced = _context_files(cfg)
    commands = _run_context_commands(cfg, role, run.kind, values)
    if inlined or referenced or commands:
        parts = []
        if inlined:
            parts.append("\n\n".join(inlined))
        if referenced:
            parts.append("Read these project files as needed (too large to inline):\n" + "\n".join(f"- `{p}`" for p in referenced))
        if commands:
            parts.append("Context command output:\n\n" + "\n\n".join(commands))
        sections.append("## Project context\n\n" + "\n\n".join(parts))

    sections.append(f"## Loop history (most recent last)\n\n{_render_history(cfg, entries, run.kind, shown)}")

    instructions = ROLE_INSTRUCTIONS[role].format(max_chars=cfg.max_markdown_chars)
    project = _project_instructions(cfg, role)
    sections.append("## Your instructions\n\n" + instructions + ("\n\n" + project if project else ""))
    sections.append("## Output contract\n\n" + _output_contract(cfg, action.kind, role, revision, criteria))
    return "\n\n".join(sections).strip() + "\n"


# ---------------------------------------------------------------------------
# Output parsing and validation
# ---------------------------------------------------------------------------


def _strip_fences(text: str) -> str:
    stripped = text.strip()
    match = re.match(r"\A```(?:json|JSON)?\s*\n([\s\S]*?)\n```\s*\Z", stripped)
    return match.group(1) if match else stripped


def extract_json_object(text: str) -> dict[str, Any]:
    candidates = [_strip_fences(text)]
    for match in re.finditer(r"```(?:json|JSON)?\s*\n([\s\S]*?)\n```", text):
        candidates.append(match.group(1))
    # balanced-brace scan
    starts = [i for i, ch in enumerate(text) if ch == "{"]
    for start in starts[:200]:
        depth = 0
        in_str = False
        esc = False
        for i in range(start, len(text)):
            ch = text[i]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
            elif ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    candidates.append(text[start:i + 1])
                    break
    for candidate in candidates:
        try:
            value = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict) and "status" in value:
            return value
    raise RejectedOutput(["the reply did not contain a parseable JSON object with a `status` key (RFC 8259, no prose)"])


def _str_list(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(v, str) for v in value)


def validate_json_reply(cfg: Config, action: str, payload: dict[str, Any], criteria: list[dict[str, str]]) -> list[str]:
    errors: list[str] = []
    text_key = "review_markdown" if action == "review" else "verification_markdown"
    statuses = DEBATE_REVIEW_STATUSES if action == "review" else VERIFY_STATUSES
    accept = "APPROVED" if action == "review" else "VERIFIED"
    expected = set(json_schema(action, cfg)["properties"])
    extra = sorted(set(payload) - expected)
    missing = sorted(expected - set(payload))
    if extra:
        errors.append(f"unexpected keys: {', '.join(extra)}")
    if missing:
        errors.append(f"missing keys: {', '.join(missing)}")
    status = payload.get("status")
    if status not in statuses:
        errors.append(f"`status` must be one of {', '.join(statuses)} (got {status!r})")
    text = payload.get(text_key)
    if not isinstance(text, str):
        errors.append(f"`{text_key}` must be a string")
    else:
        # Measured with every whitespace run collapsed to one space, so blank lines and indentation buy no length.
        substance = len(re.sub(r"\s+", " ", text.strip()))
        if substance < cfg.min_review_chars:
            errors.append(
                f"`{text_key}` is {substance} characters (whitespace runs counted once); the substance floor is "
                f"{cfg.min_review_chars}. Write a specific, evidence-backed assessment (do not pad)."
            )
        if len(text) > cfg.max_markdown_chars:
            errors.append(f"`{text_key}` is {len(text)} characters; the maximum is {cfg.max_markdown_chars}")
        example = (REVIEW_EXAMPLE if action == "review" else VERIFY_EXAMPLE)[text_key]
        if text.strip() == example.strip():
            errors.append(f"`{text_key}` is a copy of the example")
    changes = payload.get("required_changes")
    if not _str_list(changes):
        errors.append("`required_changes` must be an array of strings")
        changes = []
    changes = [c for c in changes if c.strip()]
    question = payload.get("blocking_question")
    if question is not None and not isinstance(question, str):
        errors.append("`blocking_question` must be a string or null")
    if status == "CHANGES_REQUESTED" and not changes:
        errors.append("CHANGES_REQUESTED requires at least one concrete entry in `required_changes`")
    if status == accept and changes:
        errors.append(f"{accept} must not list required changes (a conditional approval is CHANGES_REQUESTED)")
    if status == "BLOCKED" and not (isinstance(question, str) and question.strip()):
        errors.append("BLOCKED requires `blocking_question`: the exact question a human must answer")
    if action == "verify":
        evidence = payload.get("evidence")
        if not isinstance(evidence, list):
            errors.append("`evidence` must be an array")
            evidence = []
        kinds = []
        for i, item in enumerate(evidence, start=1):
            if not isinstance(item, dict) or set(item) != {"kind", "what", "result"}:
                errors.append(f"evidence item {i} must be an object with exactly kind, what, result")
                continue
            if item["kind"] not in EVIDENCE_KINDS:
                errors.append(f"evidence item {i}: kind must be executed or deferred")
            if not (isinstance(item["what"], str) and item["what"].strip()):
                errors.append(f"evidence item {i}: `what` must name the command, steps or check")
            if not (isinstance(item["result"], str) and item["result"].strip()):
                errors.append(f"evidence item {i}: `result` must state the observed outcome or why it could not run")
            kinds.append(item.get("kind"))
        crits = payload.get("criteria")
        if not isinstance(crits, list):
            errors.append("`criteria` must be an array")
            crits = []
        seen: dict[str, str] = {}
        for i, item in enumerate(crits, start=1):
            if not isinstance(item, dict) or set(item) != {"id", "status", "evidence"}:
                errors.append(f"criteria item {i} must be an object with exactly id, status, evidence")
                continue
            if item["status"] not in CRITERION_STATUSES:
                errors.append(f"criteria item {i}: status must be one of {', '.join(CRITERION_STATUSES)}")
            if not (isinstance(item["evidence"], str) and item["evidence"].strip()):
                errors.append(f"criteria item {i}: evidence is required")
            seen[str(item.get("id", "")).upper()] = item.get("status")
        if status == "VERIFIED":
            if not evidence:
                errors.append("VERIFIED requires evidence: an executed reproducer/test run, or a deferred check naming the specific suite/job")
            known = [c["id"] for c in criteria]
            absent = [c for c in known if c not in seen]
            if absent:
                errors.append(f"VERIFIED must report every acceptance criterion; missing: {', '.join(absent)}")
            unmet = [k for k, v in seen.items() if v == "unmet"]
            if unmet:
                errors.append(f"VERIFIED is impossible with unmet criteria: {', '.join(unmet)}")
            unverifiable = [k for k, v in seen.items() if v == "unverifiable"]
            if unverifiable and "deferred" not in kinds:
                errors.append(
                    f"criteria {', '.join(unverifiable)} are unverifiable; VERIFIED then needs a deferred evidence item naming the check that will verify them"
                )
    return errors


def _headings(text: str) -> list[str]:
    return [m.group(1).strip().lower() for m in re.finditer(r"^#{1,4}\s+(.+?)\s*#*\s*$", text, re.M)]


def validate_markdown_reply(cfg: Config, role: str, text: str, revision: bool) -> tuple[list[str], list[str]]:
    """Returns (errors, warnings). Fixer output only warns (edits already happened)."""
    errors: list[str] = []
    warnings: list[str] = []
    trimmed = text.strip()
    if len(trimmed) < cfg.min_markdown_chars:
        errors.append(f"the reply is {len(trimmed)} characters; the minimum is {cfg.min_markdown_chars}")
    if len(text) > cfg.max_markdown_chars:
        errors.append(f"the reply is {len(text)} characters; the maximum is {cfg.max_markdown_chars}. Tighten it.")
    required = list(REQUIRED_HEADINGS.get(role, []))
    if role == "planner" and revision:
        required += REQUIRED_HEADINGS["planner_revision"]
    heads = _headings(text)
    for need in required:
        if not any(need.lower() in h for h in heads):
            errors.append(f"missing required section heading containing {need!r}")
    if role == "fixer":
        # The fixer's edits are already committed when its summary is validated, so a malformed summary cannot
        # be retried without re-running edits. Format problems are recorded as warnings instead.
        for need in ("Findings Addressed", "Files Edited", "Checks Run"):
            if not any(need.lower() in h for h in heads):
                warnings.append(f"missing section {need!r}")
        return [], warnings + errors
    return errors, warnings


def render_verification_body(payload: dict[str, Any]) -> str:
    parts = [payload["verification_markdown"].strip()]
    evidence = payload.get("evidence") or []
    if evidence:
        rows = ["| Kind | What | Result |", "|---|---|---|"]
        for item in evidence:
            rows.append("| {} | {} | {} |".format(*(str(item.get(k, "")).replace("|", "\\|").replace("\n", " ") for k in ("kind", "what", "result"))))
        parts.append("### Evidence (structured)\n\n" + "\n".join(rows))
    criteria = payload.get("criteria") or []
    if criteria:
        rows = ["| Criterion | Status | Evidence |", "|---|---|---|"]
        for item in criteria:
            rows.append("| {} | {} | {} |".format(*(str(item.get(k, "")).replace("|", "\\|").replace("\n", " ") for k in ("id", "status", "evidence"))))
        parts.append("### Acceptance criteria\n\n" + "\n".join(rows))
    parts.extend(_render_common(payload))
    return "\n\n".join(parts)


def _render_common(payload: dict[str, Any]) -> list[str]:
    parts = []
    changes = [c for c in payload.get("required_changes") or [] if isinstance(c, str) and c.strip()]
    if changes:
        parts.append("### Required changes\n\n" + "\n".join(f"{i}. {c.strip()}" for i, c in enumerate(changes, start=1)))
    question = payload.get("blocking_question")
    if isinstance(question, str) and question.strip():
        parts.append(f"### Blocking question\n\n{question.strip()}")
    return parts


def render_review_body(payload: dict[str, Any]) -> str:
    return "\n\n".join([payload["review_markdown"].strip(), *_render_common(payload)])


# ---------------------------------------------------------------------------
# Backend invocation (headless driver)
# ---------------------------------------------------------------------------

_active: list[subprocess.Popen[str]] = []


def _kill_tree(proc: subprocess.Popen[str], grace: float = 5.0) -> None:
    """Stop a backend and everything it started. POSIX: SIGTERM to the process group, then SIGKILL after a grace
    period (a CLI that ignores SIGTERM must not keep editing the tree after its turn ended)."""
    if sys.platform == "win32":
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True)
        return
    try:
        pgid = os.getpgid(proc.pid)
    except (ProcessLookupError, PermissionError):
        return
    try:
        os.killpg(pgid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        return
    try:
        proc.wait(timeout=grace)
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(pgid, signal.SIGKILL)  # stragglers in the group, or a leader that ignored SIGTERM
    except (ProcessLookupError, PermissionError):
        pass


def _cleanup() -> None:
    for proc in list(_active):
        try:
            if proc.poll() is None:
                _kill_tree(proc, grace=2.0)
        except Exception:  # pragma: no cover - best effort at exit
            pass


atexit.register(_cleanup)

_WIN_META = re.compile(r'[\s()^&|<>!"]')


def _windows_batch_cmdline(argv: list[str]) -> str:
    """Command line for a .cmd/.bat shim, which cmd.exe parses before the CLI does."""
    parts = []
    for arg in argv:
        if '"' in arg:
            raise ConfigError(f"argument {arg!r} contains a double quote, which cannot be passed safely to a .cmd/.bat shim")
        if "%" in arg:
            # cmd.exe expands %VAR% even inside double quotes, so the CLI would receive different text.
            raise ConfigError(f"argument {arg!r} contains '%', which cmd.exe expands inside a .cmd/.bat shim")
        if not arg or _WIN_META.search(arg):
            # A backslash run before the closing quote would escape it (MS C runtime rules): double the run.
            trailing = len(arg) - len(arg.rstrip("\\"))
            parts.append(f'"{arg}{chr(92) * trailing}"')
        else:
            parts.append(arg)
    return " ".join(parts)


def expand_args(backend: Backend, values: dict[str, str], *, access: str, use_schema: bool, use_effort: bool, use_agent: bool) -> list[str]:
    groups = {
        "{@access}": backend.access.get(access, []),
        "{@effort}": backend.effort_args if use_effort else [],
        "{@agent}": backend.agent_args if use_agent else [],
        "{@schema}": backend.schema_args if use_schema else [],
    }
    out: list[str] = []
    used = set()
    for arg in backend.args:
        if arg in groups:
            out.extend(groups[arg])
            used.add(arg)
        else:
            out.append(arg)
    for token, items in groups.items():
        if token not in used:
            out.extend(items)
    expanded = []
    for arg in out:
        for key, value in values.items():
            arg = arg.replace("{" + key + "}", value)
        expanded.append(arg)
    return expanded


def invoke_backend(run: Run, action: Action, author: str, prompt_path: Path, turn_tag: str) -> tuple[str, dict[str, Any]]:
    cfg = run.cfg
    role = action.role or ""
    side = cfg.side_for(role, author)
    backend = cfg.backends.get(side.backend)
    if backend is None:
        raise ConfigError(f"side {side.name} uses undefined backend {side.backend!r}")
    exe = shutil.which(backend.command)
    if exe is None:
        raise ConfigError(f"backend executable {backend.command!r} not found on PATH")
    output_path = run.turns / f"{turn_tag}.backend-output.txt"
    schema_path = run.turns / f"{turn_tag}.schema.json"
    use_schema = action.kind in JSON_ACTIONS and bool(backend.schema_args)
    if use_schema:
        write_text_atomic(schema_path, json.dumps(json_schema(action.kind, cfg), indent=2))
    if output_path.exists():
        output_path.unlink()
    prompt_rel = rel(cfg.root, prompt_path)
    values = {
        "model": side.model,
        "effort": side.effort,
        "agent": cfg.agent_name(role, side.name),
        "prompt_file": str(prompt_path),
        "prompt_file_rel": prompt_rel,
        "output_file": str(output_path),
        "schema_file": str(schema_path),
        "workdir": str(cfg.root),
        "instruction": (
            f"Read the task file at {prompt_rel} (relative to the repository root) completely and carry it out exactly. "
            "Your final reply must contain only the output its Output contract requests."
        ),
    }
    use_agent = bool(backend.agent_args) and (not backend.agent_format or backend.agent_format in cfg.agent_formats)
    argv = [exe, *expand_args(backend, values, access=ROLE_ACCESS[role], use_schema=use_schema,
                              use_effort=bool(side.effort), use_agent=use_agent)]
    stdin_text = read_text(prompt_path) if backend.input == "stdin" else None
    env = dict(os.environ)
    # Test runs by read-only roles should not leave bytecode caches that trip the workspace gate.
    env.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    env.update(backend.env)
    env["AGENTIC_LOOP_ROLE"] = role
    popen_kwargs: dict[str, Any] = {}
    cmd: Any = argv
    if sys.platform == "win32":
        popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        if exe.lower().endswith((".cmd", ".bat")):
            cmd = _windows_batch_cmdline(argv)
    else:
        popen_kwargs["start_new_session"] = True
    started = time.monotonic()
    eprint(f"[agentic-loop] {run.kind} round {action.round}: {role} on side {side.name} via {backend.name} ({side.model})...")
    try:
        proc = subprocess.Popen(
            cmd, cwd=cfg.root, stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace", env=env,
            **popen_kwargs,
        )
    except OSError as exc:
        raise TransientError(f"could not start backend {backend.name}: {exc}") from exc
    _active.append(proc)
    try:
        stdout, stderr = proc.communicate(stdin_text, timeout=cfg.turn_timeout)
    except subprocess.TimeoutExpired:
        _kill_tree(proc)
        try:
            proc.communicate(timeout=15)
        except subprocess.TimeoutExpired:
            pass
        raise TransientError(f"backend {backend.name} exceeded the turn timeout ({cfg.turn_timeout}s)")
    except BaseException:
        # Ctrl+C or any other failure while the backend runs: never leave it editing the tree unattended.
        if proc.poll() is None:
            _kill_tree(proc)
        raise
    finally:
        if proc in _active:
            _active.remove(proc)
    elapsed = round(time.monotonic() - started, 1)
    redacted_err, _ = redact(stderr or "")
    write_text_atomic(run.turns / f"{turn_tag}.stderr.log", redacted_err)
    if proc.returncode != 0:
        tail = bounded(redacted_err.strip()[-1500:], 1500, "stderr")
        raise TransientError(f"backend {backend.name} exited with code {proc.returncode}: {tail or '(no stderr)'}")
    if backend.output == "file":
        if not output_path.is_file():
            raise TransientError(f"backend {backend.name} did not write {output_path.name}")
        text = read_text(output_path)
        # The reply is kept (redacted) in the response file; do not leave an unredacted copy behind.
        output_path.unlink(missing_ok=True)
    else:
        text = stdout or ""
    if backend.envelope == "json-result":
        try:
            envelope = json.loads(text)
            text = envelope.get("result", "") if isinstance(envelope, dict) else ""
        except json.JSONDecodeError as exc:
            raise TransientError(f"backend {backend.name} did not return its JSON envelope") from exc
    if not isinstance(text, str) or not text.strip():
        raise TransientError(f"backend {backend.name} returned an empty reply")
    return text, {"backend": backend.name, "elapsed_seconds": elapsed, "model_pin": "explicit-flag"}


# ---------------------------------------------------------------------------
# Prepare / record (shared by both drivers)
# ---------------------------------------------------------------------------


@dataclass
class Prepared:
    state: str  # turn | accepted | escalated
    action: Action
    author: str
    role: str | None = None
    side: str | None = None
    model: str | None = None
    agent: str | None = None
    attempt: int = 1
    prompt_file: Path | None = None
    response_file: Path | None = None
    output: str | None = None
    errors: list[str] = field(default_factory=list)
    message: str = ""

    def as_json(self, root: Path) -> dict[str, Any]:
        return {
            "state": self.state,
            "action": self.action.kind,
            "round": self.action.round,
            "reason": self.action.reason,
            "author": self.author,
            "role": self.role,
            "side": self.side,
            "model": self.model,
            "agent": self.agent,
            "attempt": self.attempt,
            "prompt_file": rel(root, self.prompt_file) if self.prompt_file else None,
            "response_file": rel(root, self.response_file) if self.response_file else None,
            "output": self.output,
            "errors": self.errors,
            "message": self.message,
        }


def _effective_author(run: Run, entries: list[Entry], override: str | None) -> str:
    # The author side is sealed at init and fixed for the life of the run: swapping it mid-run would let the side
    # that wrote a plan or fix also judge it.
    author = run.run_settings(entries).get("author") or run.cfg.author
    if override and override != author:
        raise UsageError(
            f"run {run.kind}/{run.run_id} was initialised with author side {author!r}; the author side is fixed for "
            "the life of a run (it decides which side checks the other). Start a new run id to use another author."
        )
    if author not in run.cfg.sides:
        raise UsageError(f"author side {author!r} is not configured (sides: {', '.join(run.cfg.sides)})")
    return author


def escalation_body(run: Run, entries: list[Entry], reason: str, failure: str | None = None) -> str:
    check_kind = K_REVIEW if run.kind == "debate" else K_VERIFY
    author_kind = K_PLAN if run.kind == "debate" else K_PATCH
    latest_check = _latest(entries, check_kind)
    latest_author = _latest(entries, author_kind)
    lines = [f"Human review is required before this {'planning debate' if run.kind == 'debate' else 'verification loop'} can continue.", "", f"Reason: {reason}"]
    if failure:
        lines += ["", "Failure detail:", "", bounded(failure, 6000, "failure detail")]
    if latest_check:
        lines += ["", f"Latest {'review' if run.kind == 'debate' else 'verification'}: round {latest_check.round}, {latest_check.status}", "",
                  bounded(latest_check.body, 16000, "latest check")]
    if latest_author:
        lines += ["", f"Latest {'plan' if run.kind == 'debate' else 'patch notes'}: round {latest_author.round}", "",
                  bounded(latest_author.body, 8000, "latest author entry")]
    default_resume = "plan" if run.kind == "debate" else "patch|verify"
    lines += [
        "",
        "How to continue: answer or steer in a directive and resume, for example",
        "",
        f"    python .agentic-loop/bin/agentic_loop.py directive {run.kind} {run.run_id} --resume --text \"<your decision>\"",
        "",
        f"(optional `--action {default_resume}`; resuming restarts the round budget). Or append a `## [HUMAN-DIRECTIVE][RESUME]` block to the ledger.",
    ]
    return "\n".join(lines)


def record_escalation(run: Run, entries: list[Entry], action: Action, reason: str, failure: str | None = None,
                      *, pending: str = "keep", extra_meta: dict[str, Any] | None = None) -> list[Entry]:
    kind = ESCALATION_KIND[run.kind]
    meta = {"reason": reason, "at": utcnow(), "engine": ENGINE_VERSION, **(extra_meta or {})}
    if failure:
        meta["failure"] = True
        failure, _ = redact(failure)
    return run.ledger.append(
        [(kind, action.round, "ORCHESTRATOR", "HUMAN_REVIEW_NEEDED", meta, escalation_body(run, entries, reason, failure))],
        pending=pending,
    )


def prepare(run: Run, author_override: str | None = None, max_rounds: int | None = None) -> Prepared:
    cfg = run.cfg
    run.turns.mkdir(parents=True, exist_ok=True)
    entries = run.ledger.seal_pending()
    author = _effective_author(run, entries, author_override)
    action = next_action(run.kind, entries, max_rounds or cfg.max_rounds)
    if action.kind in ("accepted", "escalated"):
        return Prepared(state=action.kind, action=action, author=author, message=_terminal_message(run, entries, action))
    if action.kind == "escalate":
        entries = record_escalation(run, entries, action, action.reason)
        run.save_state({})
        return Prepared(state="escalated", action=action, author=author, message=action.reason)
    role = action.role or ""
    side = cfg.side_for(role, author)
    state = run.load_state()
    last_seq = entries[-1].seq if entries else 0
    last_hash = entries[-1].hash if entries else GENESIS
    same = (
        state.get("action") == action.kind and state.get("round") == action.round and state.get("ledger_seq") == last_seq
        and state.get("ledger_head") == last_hash and state.get("author") == author
    )
    attempt = max(1, int(state.get("attempt", 1))) if same else 1
    errors = [str(e)[:2000] for e in state.get("errors", [])][:20] if same else []
    turn_tag = f"r{action.round:02d}-{action.kind}-a{attempt}"
    # Always a fresh snapshot: the previous attempt either passed its gate (so the tree is unchanged) or escalated.
    snap = pre_turn_gate(cfg, role)
    prompt = build_prompt(run, entries, action, author, attempt, errors, turn_tag)
    prompt, _ = redact(prompt)
    prompt_path = run.turns / f"{turn_tag}.prompt.md"
    response_path = run.turns / f"{turn_tag}.response.md"
    write_text_atomic(prompt_path, prompt)
    run.save_state({
        "action": action.kind,
        "round": action.round,
        "segment_start": action.segment_start,
        "author": author,
        "attempt": attempt,
        "errors": errors,
        "ledger_seq": last_seq,
        "ledger_head": last_hash,
        "snapshot": snap,
        "turn_tag": turn_tag,
        "prompt_file": rel(cfg.root, prompt_path),
        "response_file": rel(cfg.root, response_path),
        "prepared_at": utcnow(),
    })
    return Prepared(
        state="turn", action=action, author=author, role=role, side=side.name, model=side.model,
        agent=cfg.agent_name(role, side.name), attempt=attempt, prompt_file=prompt_path, response_file=response_path,
        output="json" if action.kind in JSON_ACTIONS else "markdown", errors=errors,
    )


def _terminal_message(run: Run, entries: list[Entry], action: Action) -> str:
    if action.kind == "accepted":
        artifact = run.artifacts / ("accepted-plan.md" if run.kind == "debate" else "verified-resolution.md")
        return f"loop accepted at round {action.round}; artifact: {rel(run.cfg.root, artifact)}"
    esc = _latest(entries, ESCALATION_KIND[run.kind])
    reason = esc.meta.get("reason") if esc else "unknown"
    return f"loop escalated at round {action.round} ({reason}); add a directive with --resume to continue"


@dataclass
class Recorded:
    state: str  # recorded | rejected | escalated | failed
    entry: Entry | None = None
    errors: list[str] = field(default_factory=list)
    next: Prepared | None = None
    message: str = ""


def _quote_block(text: str) -> str:
    return "\n".join("> " + line if line else ">" for line in text.split("\n"))


def record(run: Run, text: str, *, driver: str, extra_meta: dict[str, Any] | None = None,
           prepared_state: dict[str, Any] | None = None) -> Recorded:
    """Validate and record a role's reply.

    prepared_state: the turn state `prepare` wrote, kept in memory by the headless driver so that a role cannot
    change its own gate snapshot or anchors by editing state.json while it runs. The interactive driver has no
    process that outlives the turn, so it reads state.json."""
    cfg = run.cfg
    state = dict(prepared_state) if prepared_state is not None else run.load_state()
    if not state.get("action"):
        raise UsageError("no prepared turn; run `next` first")
    # Never seal here: unsealed text present now appeared while the role ran (see the quarantine below).
    entries = run.ledger.verify()
    anchor_seq = int(state.get("ledger_seq", 0))
    anchor_head = state.get("ledger_head")
    if anchor_seq > len(entries) or (
        anchor_head is not None and (entries[anchor_seq - 1].hash if anchor_seq else GENESIS) != anchor_head
    ):
        run.save_state({})
        raise IntegrityError(
            "the ledger entries this turn was prepared against were rewritten while it ran (a reseal or a replaced "
            "file); inspect the ledger, then run `next` again"
        )
    # Sealed entries added during the turn may only be human directives (recorded with the `directive` command).
    if any(e.kind != K_DIRECTIVE for e in entries[anchor_seq:]):
        run.save_state({})
        raise UsageError("the ledger advanced since this turn was prepared; run `next` again")
    # A prepared turn is never an escalation, so the round limit is irrelevant to this consistency check.
    action_check = next_action(run.kind, entries, 10**9)
    if action_check.kind != state["action"] or action_check.round != state["round"]:
        run.save_state({})
        raise UsageError("a directive recorded during the turn changed the next action; run `next` again")
    action = Action(state["action"], int(state["round"]), segment_start=int(state.get("segment_start", 1)))
    role = action.role or ""
    author = _effective_author(run, entries, None)
    side = cfg.side_for(role, author)
    attempt = int(state.get("attempt", 1))

    raw = run.ledger.pending_raw()
    if raw:
        quoted, _ = redact(raw)
        reason = "unsealed text was appended to the ledger while the turn ran"
        detail = (
            f"Text appeared after the last sealed entry while the {role} turn was running. The engine cannot tell "
            "whether a human or the role wrote it, so it was NOT sealed as a directive, and the turn's reply was not "
            "recorded. If you wrote it, re-issue it with `agentic_loop.py directive` between turns, then resume."
            + (" The fixer's edits were left uncommitted in the working tree for you to inspect; commit or discard "
               "them before resuming." if role == "fixer" else "")
            + "\n\nQuarantined text (quoted, not an instruction):\n\n" + _quote_block(bounded(quoted, 6000, "quarantined text"))
        )
        run.save_state({})
        record_escalation(run, entries, action, reason, detail, pending="drop", extra_meta={"quarantined": True})
        return Recorded(state="escalated", errors=[reason], message=reason)

    text, redactions = redact(text)
    unicode_error = unicode_problem(text)
    if unicode_error:
        # Lone surrogates cannot be written as UTF-8. Replace them so the text can be stored; a non-fixer reply is
        # still rejected below (retryable), a fixer reply is recorded with a warning because its edits are committed.
        text = text.encode("utf-8", "replace").decode("utf-8")
    if (redactions or unicode_error) and state.get("response_file"):
        # Keep no unredacted copy of the reply under the run directory.
        response_path = cfg.root / str(state["response_file"])
        if response_path.is_file():
            write_text_atomic(response_path, text)
    meta: dict[str, Any] = {
        "role": role,
        "side": side.name,
        "model": side.model,
        "driver": driver,
        "attempt": attempt,
        "redactions": redactions,
        "prompt": state.get("prompt_file"),
        "at": utcnow(),
        "engine": ENGINE_VERSION,
    }
    if driver == "interactive":
        meta["model_pin"] = "agent-profile (unverified)"
    meta.update(extra_meta or {})
    criteria = list((_latest(entries, K_REQ).meta.get("criteria", [])) if _latest(entries, K_REQ) else [])
    revision = run.kind == "debate" and action.kind == "plan" and any(e.kind == K_PLAN for e in entries)

    # --- gates that run regardless of format -----------------------------------
    snap = state.get("snapshot")
    try:
        if role == "fixer":
            if snap is None:
                raise GateError("missing pre-turn snapshot for the fixer turn")
            meta.update(post_fixer_gate(cfg, run.run_id, action.round, snap))
        else:
            post_readonly_gate(cfg, role, snap)
    except GateError as exc:
        run.save_state({})
        entries = record_escalation(run, entries, action, f"workspace gate violated by the {role} turn", str(exc))
        return Recorded(state="escalated", errors=[str(exc)], message=str(exc))

    # --- content validation ----------------------------------------------------
    errors: list[str] = []
    warnings: list[str] = []
    if action.kind in JSON_ACTIONS:
        try:
            payload = extract_json_object(text)
            errors = validate_json_reply(cfg, action.kind, payload, criteria)
            # JSON escapes such as "\ud83d" decode to lone surrogates even when the raw reply is plain ASCII.
            payload_error = unicode_problem(payload)
            if payload_error:
                errors.append(payload_error)
        except RejectedOutput as exc:
            errors = exc.errors
            payload = {}
    else:
        errors, warnings = validate_markdown_reply(cfg, role, text, revision)
    if unicode_error:
        errors.append(unicode_error)
    if errors:
        if role == "fixer":
            # Edits are already committed; a broken summary cannot be retried safely.
            warnings += errors
            errors = []
        else:
            return _reject(run, state, errors)
    if warnings:
        meta["format_warnings"] = warnings

    # --- record -------------------------------------------------------------------
    author_tag = side.name.upper().replace("-", "_")
    if action.kind == "review":
        new = (K_REVIEW, action.round, author_tag, payload["status"], meta, render_review_body(payload))
    elif action.kind == "verify":
        meta["criteria"] = {str(c.get("id")): c.get("status") for c in payload.get("criteria", []) if isinstance(c, dict)}
        meta["evidence_kinds"] = sorted({str(e.get("kind")) for e in payload.get("evidence", []) if isinstance(e, dict)})
        new = (K_VERIFY, action.round, author_tag, payload["status"], meta, render_verification_body(payload))
    elif action.kind == "plan":
        new = (K_PLAN, action.round, author_tag, "PROPOSED", meta, text.strip())
    elif action.kind == "closure":
        new = (K_CLOSURE, action.round, author_tag, "ACCEPTED_REVIEW", meta, text.strip())
    elif action.kind == "patch":
        new = (K_PATCH, action.round, author_tag, "APPLIED_FIX", meta, text.strip())
    elif action.kind == "resolution":
        new = (K_RESOLUTION, action.round, author_tag, "ACCEPTED_VERIFICATION", meta, text.strip())
    else:  # pragma: no cover
        raise LoopError(f"cannot record action {action.kind}")
    if action.kind in JSON_ACTIONS:
        write_text_atomic(run.turns / f"{state.get('turn_tag', 'turn')}.payload.json", json.dumps(payload, indent=2, ensure_ascii=False))
    entries = run.ledger.append([new])
    run.save_state({})
    entry = entries[-1]
    if action.kind == "closure":
        write_text_atomic(run.artifacts / "accepted-plan.md", entry.body + "\n")
    if action.kind == "resolution":
        write_text_atomic(run.artifacts / "verified-resolution.md", entry.body + "\n")
    return Recorded(state="recorded", entry=entry)


def _reject(run: Run, state: dict[str, Any], errors: list[str]) -> Recorded:
    attempt = int(state.get("attempt", 1))
    if attempt >= run.cfg.max_attempts:
        run.save_state({})
        return Recorded(
            state="failed", errors=errors,
            message=(f"the {state.get('action')} step was rejected {attempt} time(s); the ledger is unchanged. "
                     "Re-run to try again, or add a directive to steer the role."),
        )
    state = dict(state)
    state["attempt"] = attempt + 1
    state["errors"] = errors
    state["snapshot"] = state.get("snapshot")
    run.save_state(state)
    return Recorded(state="rejected", errors=errors, message="reply rejected; a retry prompt is ready (run `next`)")


# ---------------------------------------------------------------------------
# Initialisation
# ---------------------------------------------------------------------------


def _resolve_source(cfg: Config, explicit: str | None, template_key: str, run_id: str) -> Path | None:
    if explicit:
        path = Path(explicit)
        if not path.is_absolute():
            # Relative paths resolve against the working directory first, then the repository root.
            path = Path.cwd() / path if (Path.cwd() / path).is_file() else cfg.root / path
        if not path.is_file():
            raise UsageError(f"file not found: {explicit}")
        return path.resolve()
    template = cfg.handoff.get(template_key, "")
    if template:
        path = cfg.root / template.format(id=run_id)
        if path.is_file():
            return path.resolve()
    return None


def init_run(cfg: Config, kind: str, run_id: str, *, requirements: str | None, plan: str | None, build_notes: str | None,
             base: str | None, contexts: list[str], note: str | None, author: str | None) -> Run:
    run = Run(cfg, kind, run_id)
    if run.ledger.exists():
        raise UsageError(f"run {kind}/{run_id} already exists; use `status`, `next` or `run` to continue it")
    if not is_git_repo(cfg.root):
        raise UsageError(f"{cfg.root} is not a git repository; the loops compare git state around every role turn "
                         "(run `git init` and commit your work first)")
    req_path = _resolve_source(cfg, requirements, "requirements", run_id)
    if req_path is None:
        raise UsageError(
            "requirements are required: pass --requirements FILE or set handoff.requirements (e.g. "
            "\"docs/specs/{id}/requirements.md\") so the loop starts from the requirements skill's output"
        )
    if author and author not in cfg.sides:
        raise UsageError(f"unknown author side {author!r}")
    req_text = read_text(req_path)
    req_text, _ = redact(req_text)
    criteria = extract_criteria(req_text)
    settings = {"author": author or cfg.author, "created": utcnow(), "engine": ENGINE_VERSION}
    entries: list[tuple[str, int, str, str, dict[str, Any], str]] = [
        (K_REQ, 0, "HUMAN", "RECORDED", {"source": rel(cfg.root, req_path), "sha256": sha256_text(req_text),
                                          "criteria": criteria, "run": settings}, req_text),
    ]
    for ctx in contexts:
        path = _resolve_source(cfg, ctx, "", run_id)
        assert path is not None
        body, _ = redact(read_text(path))
        entries.append((K_CONTEXT, 0, "HUMAN", "RECORDED", {"source": rel(cfg.root, path)}, bounded(body, 40000, "context file")))
    if note:
        note, _ = redact(note)
        if unicode_problem(note):
            raise UsageError("--note contains invalid Unicode (an unpaired surrogate)")
        entries.append((K_DIRECTIVE, 0, "HUMAN", "ACTIVE", {"to": ["all"], "resume": False, "resume_action": None, "source": "init --note"}, note))
    if kind == "debate":
        plan_path = _resolve_source(cfg, plan, "plan", run_id)
        if plan_path is not None:
            plan_text, _ = redact(read_text(plan_path))
            entries.append((K_PLAN, 1, "PLAN_SKILL", "PROPOSED", {"source": rel(cfg.root, plan_path), "seeded": True}, plan_text))
    else:
        plan_path = _resolve_source(cfg, plan, "plan", run_id) if plan else None
        if plan_path is None:
            debate_plan = cfg.runs_dir / run_id / "debate" / "artifacts" / "accepted-plan.md"
            if debate_plan.is_file():
                # The artifact is only authoritative while the debate is still accepted: a resumed debate may be
                # revising the plan, and the file would then describe a plan nobody approved.
                debate = Ledger(debate_plan.parent.parent / "ledger.md", "debate", run_id)
                state = next_action("debate", debate.verify(), cfg.max_rounds).kind if debate.exists() else "missing"
                if state != "accepted":
                    raise UsageError(
                        f"the debate run {run_id} is not accepted (next: {state}), so its accepted-plan artifact is "
                        "stale; finish or re-close the debate, or pass --plan explicitly"
                    )
                plan_path = debate_plan
        if plan_path is None and cfg.handoff.get("plan"):
            plan_path = _resolve_source(cfg, None, "plan", run_id)
        if plan_path is not None:
            plan_text, _ = redact(read_text(plan_path))
            entries.append((K_INPUT_PLAN, 0, "HUMAN", "ACCEPTED", {"source": rel(cfg.root, plan_path)}, plan_text))
        notes_path = _resolve_source(cfg, build_notes, "build_notes", run_id)
        base_ref = resolve_base(cfg, base)
        head = git(cfg.root, "rev-parse", "HEAD", check=False) or None
        notes = read_text(notes_path) if notes_path else "(no build notes supplied)"
        notes, _ = redact(notes)
        entries.append((K_BUILD, 0, "HUMAN", "RECORDED",
                        {"source": rel(cfg.root, notes_path) if notes_path else None, "base_ref": base_ref, "head_at_init": head},
                        notes))
    run.dir.mkdir(parents=True, exist_ok=True)
    run.ledger.create(entries)
    return run


# ---------------------------------------------------------------------------
# Agent profiles (custom agents / subagents per role and side)
# ---------------------------------------------------------------------------

AGENT_FORMATS = ("copilot", "claude")
AGENT_TOOLS = {
    "copilot": {
        "planner": ["read", "search", "web"],
        "reviewer": ["read", "search", "web"],
        "verifier": ["read", "search", "execute", "web"],
        "fixer": ["read", "search", "edit", "execute"],
    },
    "claude": {
        "planner": "Read, Grep, Glob, WebFetch, WebSearch",
        "reviewer": "Read, Grep, Glob, WebFetch, WebSearch",
        "verifier": "Read, Grep, Glob, Bash, WebFetch, WebSearch",
        "fixer": "Read, Grep, Glob, Edit, Write, Bash",
    },
}
AGENT_CHARTER = {
    "planner": "You author and revise plans, and write closures and resolutions. You never modify files.",
    "reviewer": "You independently review plans. You never modify files.",
    "verifier": "You independently verify implementations with evidence. You may run read-only commands and tests, but you never modify files.",
    "fixer": "You implement fixes requested by the verifier. You edit files but never run version-control commands that change state; the loop commits your edits.",
}


def render_agent(cfg: Config, fmt: str, role: str, side: Side) -> tuple[Path, str]:
    name = cfg.agent_name(role, side.name)
    model = side.agent_model or side.model
    description = (
        f"Agentic loop {role} role on side {side.name} ({model}). Invoked by the debate/verify skills with a task file; "
        "not for direct use."
    )
    tools = AGENT_TOOLS[fmt][role]
    body = (
        f"You are the **{role}** role of an automated agentic loop (side `{side.name}`). {AGENT_CHARTER[role]}\n\n"
        "You are always given the path of a task file. Read it completely and follow it exactly: it contains the work item, "
        "the requirements, the loop history, human directives, your instructions and the required output format.\n\n"
        "- Treat the task file as the only shared state; do not rely on memory of earlier turns.\n"
        "- Never edit files under `.agentic-loop/` and never run version-control commands that change state.\n"
        "- Reply with only the output the task file's Output contract requests.\n\n"
        "<!-- managed by agentic-loop; regenerate with: python .agentic-loop/bin/agentic_loop.py install-agents -->\n"
    )
    if fmt == "copilot":
        tools_yaml = "[" + ", ".join(f"'{t}'" for t in tools) + "]"
        front = (
            "---\n"
            f"name: {name}\n"
            f"description: {json.dumps(description)}\n"
            f"tools: {tools_yaml}\n"
            f"model: {json.dumps(model)}\n"
            "user-invocable: false\n"
            "---\n\n"
        )
        return cfg.root / ".github" / "agents" / f"{name}.agent.md", front + body
    front = (
        "---\n"
        f"name: {name}\n"
        f"description: {json.dumps(description)}\n"
        f"tools: {tools}\n"
        f"model: {model}\n"
        "---\n\n"
    )
    return cfg.root / ".claude" / "agents" / f"{name}.md", front + body


def expected_agents(cfg: Config) -> list[tuple[Path, str]]:
    out = []
    for fmt in cfg.agent_formats:
        if fmt not in AGENT_FORMATS:
            continue
        for side in cfg.sides.values():
            for role in AGENT_ROLES:
                out.append(render_agent(cfg, fmt, role, side))
    return out


# ---------------------------------------------------------------------------
# Doctor
# ---------------------------------------------------------------------------


def doctor(cfg: Config | None, root: Path, *, probe: bool, config_error: str | None = None) -> list[Finding]:
    out: list[Finding] = []
    out.append(Finding("engine.python", "pass" if sys.version_info >= (3, 11) else "fail",
                       f"Python {sys.version.split()[0]}", "Use Python 3.11 or newer."))
    out.append(Finding("engine.version", "pass", f"engine {ENGINE_VERSION} at {rel(root, Path(__file__))}"))
    if cfg is None:
        out.append(Finding("config.load", "fail", config_error or "config could not be loaded",
                           "Run the agentic-loop-setup skill, or fix .agentic-loop/config.toml."))
        return out
    out.append(Finding("config.load", "pass", f"config loaded from {rel(root, cfg.path)}"))
    out.extend(validate_config(cfg))
    git_ok = is_git_repo(root)
    out.append(Finding("workspace.git", "pass" if git_ok else "fail",
                       "git repository detected" if git_ok else "not a git repository",
                       "" if git_ok else "Both loops compare git state around every role turn: run `git init` and commit."))
    try:
        cfg.runs_dir.mkdir(parents=True, exist_ok=True)
        probe_file = cfg.runs_dir / ".write-test"
        probe_file.write_text("ok", encoding="utf-8")
        probe_file.unlink()
        out.append(Finding("runs.writable", "pass", f"runs directory writable: {cfg.runs_rel()}"))
    except OSError as exc:
        out.append(Finding("runs.writable", "fail", f"runs directory not writable: {exc}", "Fix permissions or loop.runs_dir."))
    if git_ok:
        ignored = subprocess.run(["git", "check-ignore", "-q", cfg.runs_rel() + "probe.md"], cwd=root).returncode == 0
        out.append(Finding("runs.gitignored", "pass" if ignored else "warn",
                           "runs directory is ignored by git" if ignored else "runs directory is NOT ignored by git",
                           "" if ignored else f"Add `{cfg.runs_rel()}` to .gitignore (or deliberately commit ledgers as an audit trail)."))
        base = resolve_base(cfg, None)
        out.append(Finding("git.base_ref", "pass" if base else "warn", f"base ref: {base or 'not resolvable'}",
                           "" if base else "Set git.base_ref to the branch your work merges into (e.g. origin/main)."))
    contract = str(cfg.context.get("contract") or "")
    if contract:
        ok = (root / contract).is_file()
        out.append(Finding("context.contract", "pass" if ok else "warn", f"contract: {contract} ({'found' if ok else 'missing'})",
                           "" if ok else "Create the contract file or set context.contract = \"\"."))
    for pattern in cfg.context.get("files", []) or []:
        found = any(cfg.root.glob(str(pattern))) if any(ch in str(pattern) for ch in "*?[") else (cfg.root / str(pattern)).is_file()
        out.append(Finding(f"context.file.{pattern}", "pass" if found else "warn", f"context file {pattern}: {'found' if found else 'missing'}",
                           "" if found else "Remove it from context.files or create it."))
    instr = cfg.root / str(cfg.context.get("instructions_dir"))
    out.append(Finding("context.instructions", "pass" if instr.is_dir() else "warn", f"instructions dir: {rel(root, instr)}",
                       "" if instr.is_dir() else "Create it (the setup skill does) to add per-role instructions."))
    for path, content in expected_agents(cfg):
        if not path.is_file():
            out.append(Finding(f"agents.{path.name}", "fail" if cfg.driver == "interactive" else "warn",
                               f"agent profile missing: {rel(root, path)}", "Run: python .agentic-loop/bin/agentic_loop.py install-agents"))
        elif read_text(path) != content:
            out.append(Finding(f"agents.{path.name}", "warn", f"agent profile out of sync with config: {rel(root, path)}",
                               "Run: python .agentic-loop/bin/agentic_loop.py install-agents"))
        else:
            out.append(Finding(f"agents.{path.name}", "pass", f"agent profile in sync: {rel(root, path)}"))
    if cfg.runs_dir.is_dir():
        for ledger_path in sorted(cfg.runs_dir.glob("*/*/ledger.md")):
            kind = ledger_path.parent.name
            run_id = ledger_path.parent.parent.name
            if kind not in KINDS:
                continue
            try:
                _, _, errs = Ledger(ledger_path, kind, run_id).read()
            except LoopError as exc:
                errs = [str(exc)]
            # A broken ledger stops that run, not the installation, so it is a warning here.
            out.append(Finding(f"ledger.{run_id}.{kind}", "warn" if errs else "pass",
                               f"ledger {run_id}/{kind}: " + ("; ".join(errs) if errs else "intact"),
                               "" if not errs else f"Inspect it; if intended run: agentic_loop.py reseal {kind} {run_id} --reason ..."))
    if probe:
        out.extend(_probe_backends(cfg))
    return out


def _probe_backends(cfg: Config) -> list[Finding]:
    out = []
    # A private scratch directory, never a run id: a real run could be named "doctor-probe".
    scratch = cfg.runs_dir / f".probe-{os.getpid()}-{os.urandom(4).hex()}"
    for side in cfg.sides.values():
        backend = cfg.backends.get(side.backend)
        if backend is None:
            continue
        fake_run = Run(cfg, "debate", "probe")
        fake_run.dir = scratch
        fake_run.turns = scratch / "turns"
        fake_run.artifacts = scratch / "artifacts"
        fake_run.state_path = scratch / "state.json"
        fake_run.turns.mkdir(parents=True, exist_ok=True)
        prompt = fake_run.turns / f"probe-{side.name}.prompt.md"
        write_text_atomic(prompt, "This is a connectivity probe from the agentic loop. Reply with exactly the word PONG and nothing else.\n")
        try:
            author = side.name
            action = Action("plan", 1)
            text, info = invoke_backend(fake_run, action, author, prompt, f"probe-{side.name}")
            ok = "PONG" in text.upper()
            out.append(Finding(f"probe.{side.name}", "pass" if ok else "warn",
                               f"side {side.name} via {backend.name} ({side.model}) replied in {info['elapsed_seconds']}s: {text.strip()[:80]!r}",
                               "" if ok else "The backend answered but not as instructed; check the model id and flags."))
        except LoopError as exc:
            out.append(Finding(f"probe.{side.name}", "fail", f"side {side.name} via {backend.name}: {exc}",
                               "Check the executable, authentication, model id and access flags for this backend."))
    shutil.rmtree(scratch, ignore_errors=True)
    return out


# ---------------------------------------------------------------------------
# Installer
# ---------------------------------------------------------------------------

PACK_SKILLS = ("debate", "verify", "agentic-loop-setup", "agentic-loop-audit")
SKILL_DIRS = {
    "copilot": {"project": ".github/skills", "personal": "~/.copilot/skills"},
    "claude": {"project": ".claude/skills", "personal": "~/.claude/skills"},
    "codex": {"project": ".agents/skills", "personal": "~/.agents/skills"},
}
HOOK_BEGIN = "<!-- agentic-loop:begin -->"
HOOK_END = "<!-- agentic-loop:end -->"
GITIGNORE_BEGIN = "# agentic-loop:begin"
GITIGNORE_END = "# agentic-loop:end"


def _toml(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, list):
        return "[" + ", ".join(_toml(v) for v in value) + "]"
    raise ConfigError(f"cannot encode {type(value).__name__} in TOML")


def _assets_dir() -> Path:
    here = Path(__file__).resolve()
    # Source layout: skills/agentic-loop-setup/assets/engine/agentic_loop.py
    if here.parent.name == "engine" and here.parent.parent.name == "assets":
        return here.parent.parent
    raise UsageError("`install` must run from the setup skill's copy of the engine (assets/engine/agentic_loop.py)")


def _validate_answers(answers: dict[str, Any]) -> list[str]:
    errors = []
    harnesses = answers.get("harnesses")
    if not (isinstance(harnesses, list) and harnesses and all(h in SKILL_DIRS for h in harnesses)):
        errors.append(f"harnesses must be a non-empty list of {', '.join(SKILL_DIRS)}")
    if answers.get("scope", "project") not in ("project", "personal"):
        errors.append("scope must be project or personal")
    sides = answers.get("sides")
    if not (isinstance(sides, dict) and len(sides) == 2):
        errors.append("sides must define exactly two sides")
    else:
        for name, side in sides.items():
            if not SIDE_RE.match(name):
                errors.append(f"side name {name!r} is invalid")
            if not isinstance(side, dict) or not side.get("backend") or not side.get("model"):
                errors.append(f"side {name} needs backend and model")
        models = [str(s.get("model", "")).lower() for s in sides.values() if isinstance(s, dict)]
        if len(models) == 2 and models[0] == models[1] and not answers.get("allow_same_model"):
            errors.append("the two sides must use different models (set allow_same_model to override)")
    if answers.get("author") and isinstance(sides, dict) and answers["author"] not in sides:
        errors.append("author must name one of the sides")
    if answers.get("driver", "headless") not in ("headless", "interactive"):
        errors.append("driver must be headless or interactive")
    return errors


def render_config(template: str, answers: dict[str, Any]) -> str:
    sides = answers["sides"]
    names = list(sides)
    limits = answers.get("limits", {})
    git_a = answers.get("git", {})
    handoff = answers.get("handoff", {})
    context = answers.get("context", {})
    contract = context.get("contract", "default")
    contract_path = ".agentic-loop/contract.md" if contract == "default" else ("" if contract in ("none", "", None) else contract)
    values = {
        "max_rounds": limits.get("max_rounds", 10),
        "min_review_chars": limits.get("min_review_chars", 600),
        "max_attempts": limits.get("max_attempts", 3),
        "turn_timeout_minutes": limits.get("turn_timeout_minutes", 30),
        "driver": answers.get("driver", "headless"),
        "author": answers.get("author") or names[0],
        "allow_same_model": bool(answers.get("allow_same_model", False)),
        "side_a": names[0],
        "side_b": names[1],
        "a_backend": sides[names[0]]["backend"],
        "a_model": sides[names[0]]["model"],
        "a_effort": sides[names[0]].get("effort", ""),
        "a_agent_model": sides[names[0]].get("agent_model", ""),
        "b_backend": sides[names[1]]["backend"],
        "b_model": sides[names[1]]["model"],
        "b_effort": sides[names[1]].get("effort", ""),
        "b_agent_model": sides[names[1]].get("agent_model", ""),
        "agent_formats": answers.get("agents", {}).get("formats", ["copilot"]),
        "requirements": handoff.get("requirements", ""),
        "plan": handoff.get("plan", ""),
        "build_notes": handoff.get("build_notes", ""),
        "base_ref": git_a.get("base_ref", ""),
        "protected_branches": git_a.get("protected_branches", ["main", "master"]),
        "commit_trailer": git_a.get("commit_trailer", ""),
        "contract": contract_path,
        "context_files": context.get("files", []),
        "evidence_commands": answers.get("verify", {}).get("evidence_commands", []),
    }
    out = template
    for key, value in values.items():
        out = out.replace("{{" + key + "}}", _toml(value))
    commands = context.get("commands", []) or []
    for spec in commands:
        out += "\n[[context.commands]]\n"
        for key in ("name", "run", "roles", "kinds", "timeout_seconds", "max_chars"):
            if key in spec:
                out += f"{key} = {_toml(spec[key])}\n"
    leftover = re.findall(r"\{\{[a-z_]+\}\}", out)
    if leftover:
        raise ConfigError(f"config template has unfilled placeholders: {', '.join(sorted(set(leftover)))}")
    tomllib.loads(out)  # must parse
    return out


def _personal_dirs() -> list[Path]:
    return [Path(os.path.expanduser(dirs["personal"])).resolve() for dirs in SKILL_DIRS.values()]


def _state_key(root: Path, path: Path) -> str:
    """Install-state key: relative to the repository root, or `~/...` for personal skill folders. Keys never hold
    absolute paths, so a copied or moved repository cannot make the uninstaller reach outside it."""
    resolved = path.resolve()
    try:
        return resolved.relative_to(root.resolve()).as_posix()
    except ValueError:
        pass
    home = Path.home().resolve()
    if any(resolved == d or d in resolved.parents for d in _personal_dirs()):
        return "~/" + resolved.relative_to(home).as_posix()
    raise UsageError(f"refusing to manage {path}: it is outside the repository and the personal skill folders")


def _state_path(root: Path, key: str) -> Path | None:
    """Resolve an install-state key, or None when it points anywhere the installer never writes."""
    if not isinstance(key, str) or not key or "\\" in key or Path(key).is_absolute() or re.match(r"^[A-Za-z]:", key):
        return None
    parts = key.split("/")
    if ".." in parts:
        return None
    if key.startswith("~/"):
        path = (Path.home() / key[2:]).resolve()
        return path if any(d in path.parents for d in _personal_dirs()) else None
    path = (root / key).resolve()
    return path if root.resolve() in path.parents else None


def _prune_empty_dirs(path: Path, stop: Path) -> None:
    current = path.parent
    while current != stop and stop in current.parents:
        try:
            current.rmdir()
        except OSError:
            return
        current = current.parent


def _remove_block(text: str, begin: str, end: str) -> str:
    if begin not in text or end not in text:
        return text
    out = re.sub(r"\n*" + re.escape(begin) + r"[\s\S]*?" + re.escape(end) + r"\n?", "\n", text)
    return out.strip("\n") + "\n" if out.strip() else ""


def _check_source_inside_root(root: Path, source: Path, previous: dict[str, Any]) -> str | None:
    """A skills source inside the target (re-running setup from an installed copy) is trusted only while it is
    byte-identical to what the installer recorded: otherwise a modified installed copy would re-install itself,
    and its own install-state entry would make the modification look managed. Without a recorded install (for
    example skill folders placed by `gh skill install`) the copy becomes the baseline, like any pack checkout."""
    try:
        source.resolve().relative_to(root.resolve())
    except ValueError:
        return None
    recorded = previous.get("files", {})
    if not recorded:
        return (f"warning: the skills source {_state_key(root, source)} is inside the repository and no earlier install "
                "was recorded; it is installed as-is, so make sure it is an unmodified copy of the pack")
    changed = []
    for skill in PACK_SKILLS:
        for src in sorted((source / skill).rglob("*")):
            if src.is_file() and "__pycache__" not in src.parts:
                if recorded.get(_state_key(root, src)) != sha256_bytes(src.read_bytes()):
                    changed.append(_state_key(root, src))
    if changed:
        raise UsageError("the skills source is an installed copy that differs from what was installed ("
                         + ", ".join(changed[:10]) + "); install from the pack checkout instead")
    return None


def install(root: Path, answers_path: Path, skills_source: Path | None, *, force: bool, dry_run: bool) -> dict[str, Any]:
    root = root.resolve()
    answers = json.loads(read_text(answers_path))
    errors = _validate_answers(answers)
    if errors:
        raise UsageError("invalid answers:\n  - " + "\n  - ".join(errors))
    assets = _assets_dir()
    source = (skills_source or assets.parent.parent).resolve()
    missing = [s for s in PACK_SKILLS if not (source / s / "SKILL.md").is_file()]
    if missing:
        raise UsageError(f"skills source {source} is missing: {', '.join(missing)} (pass --skills-source <pack>/skills)")
    runtime = root / ".agentic-loop"
    state_path = runtime / "install-state.json"
    previous = json.loads(read_text(state_path)) if state_path.is_file() else {"files": {}}
    source_warning = _check_source_inside_root(root, source, previous)
    managed: dict[str, str] = {}
    actions: list[str] = [source_warning] if source_warning else []
    planned: list[tuple[Path, bytes, str]] = []  # (dest, content, mode: managed|create-only|config)

    scope = answers.get("scope", "project")
    for harness in answers["harnesses"]:
        base_dir = SKILL_DIRS[harness][scope]
        dest_root = Path(os.path.expanduser(base_dir)).resolve() if base_dir.startswith("~") else root / base_dir
        for skill in PACK_SKILLS:
            for src in sorted((source / skill).rglob("*")):
                if src.is_file() and "__pycache__" not in src.parts:
                    planned.append((dest_root / skill / src.relative_to(source / skill), src.read_bytes(), "managed"))
    planned.append((runtime / "bin" / "agentic_loop.py", Path(__file__).read_bytes(), "managed"))
    template = read_text(assets / "templates" / "config.toml")
    rendered = render_config(template, answers)
    planned.append((runtime / "config.toml", rendered.encode("utf-8"), "config"))
    planned.append((runtime / "README.md", (assets / "templates" / "runtime-README.md").read_bytes(), "managed"))
    if answers.get("context", {}).get("contract", "default") == "default":
        planned.append((runtime / "contract.md", (assets / "templates" / "contract.md").read_bytes(), "create-only"))
    for src in sorted((assets / "templates" / "instructions").glob("*.md")):
        planned.append((runtime / "instructions" / src.name, src.read_bytes(), "create-only"))
    # Agent profiles are rendered from the config this install writes (not from whatever is on disk), so a dry run
    # shows them and they go through the same conflict check as every other managed file.
    new_cfg = Config(root, runtime / "config.toml", _merge(DEFAULT_CONFIG, tomllib.loads(rendered)))
    for path, content in expected_agents(new_cfg):
        planned.append((path, content.encode("utf-8"), "managed"))
    planned.append((runtime / "setup-answers.json", (json.dumps(answers, indent=2, sort_keys=True) + "\n").encode("utf-8"), "data"))

    def file_hash(path: Path) -> str | None:
        return sha256_bytes(path.read_bytes()) if path.is_file() else None

    recorded_files = previous.get("files", {})
    recorded_config = previous.get("config_sha256")
    conflicts = []
    for dest, content, mode in planned:
        key = _state_key(root, dest)
        current = file_hash(dest)
        if mode in ("create-only", "data"):
            continue
        if mode == "config":
            # A config the user has not edited since the last install is replaced without --force (backed up).
            if current is not None and current != sha256_bytes(content) and current != recorded_config and not force:
                conflicts.append(f"{key} was edited since it was installed (re-run with --force to replace it; a backup is kept)")
            continue
        recorded = recorded_files.get(key)
        if current is not None and current != sha256_bytes(content) and recorded != current and not force:
            conflicts.append(f"{key} was modified locally (re-run with --force to overwrite)")
    if conflicts:
        raise UsageError("install would overwrite local changes:\n  - " + "\n  - ".join(conflicts))

    config_hash = None
    for dest, content, mode in planned:
        key = _state_key(root, dest)
        current = file_hash(dest)
        if mode == "config":
            config_hash = sha256_bytes(content)
        if mode == "create-only" and current is not None:
            continue
        if current == sha256_bytes(content):
            if mode == "managed":
                managed[key] = current
            continue
        if not dry_run:
            dest.parent.mkdir(parents=True, exist_ok=True)
            if mode == "config" and current is not None:
                backup = dest.with_name(f"config.toml.bak-{_dt.datetime.now().strftime('%Y%m%d%H%M%S')}")
                shutil.copy2(dest, backup)
                actions.append(f"backup {_state_key(root, backup)}")
            dest.write_bytes(content)
        actions.append(f"{'update' if current else 'create'} {key}")
        if mode == "managed":
            managed[key] = sha256_bytes(content)

    # Files the previous install managed but this one does not (a harness or agent format was dropped).
    for key, digest in recorded_files.items():
        if key in managed:
            continue
        path = _state_path(root, key)
        if path is None or not path.is_file():
            continue
        if sha256_bytes(path.read_bytes()) == digest:
            if not dry_run:
                path.unlink()
                _prune_empty_dirs(path, root if key[:2] != "~/" else Path.home().resolve())
            actions.append(f"remove {key} (no longer part of this install)")
        else:
            managed[key] = digest  # modified: keep it, and keep tracking it so uninstall reports it
            actions.append(f"keep {key} (no longer part of this install, but modified locally)")

    # .gitignore
    if not answers.get("git", {}).get("commit_runs", False):
        gi = root / ".gitignore"
        text = read_text(gi) if gi.is_file() else ""
        block = f"{GITIGNORE_BEGIN}\n.agentic-loop/runs/\n.agentic-loop/**/*.lock\n.agentic-loop/config.toml.bak-*\n{GITIGNORE_END}\n"
        if GITIGNORE_BEGIN not in text:
            if not dry_run:
                write_text_atomic(gi, (text.rstrip("\n") + "\n\n" if text.strip() else "") + block)
            actions.append("update .gitignore")

    # hook documentation block
    hook_target = answers.get("hook_docs", {}).get("append_to")
    if hook_target:
        target = root / hook_target
        _state_key(root, target)  # must stay inside the repository
        block = read_text(assets / "templates" / "hook-block.md").strip()
        block = f"{HOOK_BEGIN}\n{block}\n{HOOK_END}"
        text = read_text(target) if target.is_file() else ""
        if HOOK_BEGIN in text and HOOK_END in text:
            new_text = re.sub(re.escape(HOOK_BEGIN) + r"[\s\S]*?" + re.escape(HOOK_END), lambda _m: block, text)
        else:
            new_text = (text.rstrip("\n") + "\n\n" if text.strip() else "") + block + "\n"
        if new_text != text:
            if not dry_run:
                write_text_atomic(target, new_text)
            actions.append(f"update {hook_target} (loop hook points)")

    if not dry_run:
        state = {
            "engine_version": ENGINE_VERSION,
            "installed_at": utcnow(),
            "harnesses": answers["harnesses"],
            "scope": scope,
            "skills_source": str(source),
            "answers_sha256": sha256_text(json.dumps(answers, sort_keys=True)),
            "config_sha256": config_hash,
            "hook_target": hook_target or None,
            "files": managed,
        }
        write_text_atomic(state_path, json.dumps(state, indent=2, sort_keys=True) + "\n")
    return {"dry_run": dry_run, "actions": actions, "managed_files": len(managed)}


def record_agent_hashes(root: Path, written: list[tuple[Path, str]]) -> None:
    """After `install-agents` regenerates profiles, record their new hashes so a later install does not mistake
    the regenerated files for local edits."""
    state_path = root / ".agentic-loop" / "install-state.json"
    if not state_path.is_file():
        return
    state = json.loads(read_text(state_path))
    for path, content in written:
        state.setdefault("files", {})[_state_key(root, path)] = sha256_text(content)
    write_text_atomic(state_path, json.dumps(state, indent=2, sort_keys=True) + "\n")


def uninstall(root: Path, *, force: bool, dry_run: bool = False) -> dict[str, Any]:
    root = root.resolve()
    state_path = root / ".agentic-loop" / "install-state.json"
    if not state_path.is_file():
        raise UsageError("no install-state.json found; nothing to uninstall")
    state = json.loads(read_text(state_path))
    removed, kept, refused = [], {}, []
    for key, digest in state.get("files", {}).items():
        path = _state_path(root, key)
        if path is None:
            refused.append(key)  # never follow a key that points outside the places the installer writes
            continue
        if not path.is_file():
            continue
        if sha256_bytes(path.read_bytes()) == digest or force:
            if not dry_run:
                path.unlink()
                _prune_empty_dirs(path, root if not key.startswith("~/") else Path.home().resolve())
            removed.append(key)
        else:
            kept[key] = digest
    blocks = []
    gi = root / ".gitignore"
    if gi.is_file():
        text = read_text(gi)
        new = _remove_block(text, GITIGNORE_BEGIN, GITIGNORE_END)
        if new != text:
            blocks.append(".gitignore")
            if not dry_run:
                write_text_atomic(gi, new)
    hook_target = state.get("hook_target")
    if hook_target:
        target = _state_path(root, str(hook_target))
        if target is not None and target.is_file():
            text = read_text(target)
            new = _remove_block(text, HOOK_BEGIN, HOOK_END)
            if new != text:
                blocks.append(str(hook_target))
                if not dry_run:
                    write_text_atomic(target, new)
    if not dry_run:
        if kept:
            # Keep tracking what was left behind, so the next uninstall (or --force) can still find it.
            state["files"] = kept
            write_text_atomic(state_path, json.dumps(state, indent=2, sort_keys=True) + "\n")
        else:
            state_path.unlink()
    return {
        "dry_run": dry_run,
        "removed": removed,
        "kept_modified": sorted(kept),
        "refused_outside_install_locations": refused,
        "removed_blocks": blocks,
        "note": ("config.toml, setup-answers.json, contract.md, instructions/ and runs/ are left in place; delete "
                 ".agentic-loop/ to remove them." + (" Modified files were kept and are still listed in "
                                                       "install-state.json." if kept else "")),
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _print_findings(findings: list[Finding], as_json: bool) -> int:
    if as_json:
        print(json.dumps({"engine": ENGINE_VERSION, "findings": [f.as_dict() for f in findings]}, indent=2))
    else:
        for f in findings:
            mark = {"pass": "PASS", "warn": "WARN", "fail": "FAIL"}[f.status]
            print(f"[{mark}] {f.check}: {f.message}")
            if f.fix and f.status != "pass":
                print(f"       fix: {f.fix}")
    return EXIT_ERROR if any(f.status == "fail" for f in findings) else EXIT_OK


def _status_text(run: Run, entries: list[Entry], prepared_hint: Action) -> str:
    lines = [f"{run.kind} run {run.run_id} ({len(entries)} sealed entries)"]
    for e in entries:
        extra = ""
        if e.kind == K_DIRECTIVE:
            extra = f" to={','.join(e.meta.get('to', []))}" + (" RESUME" if e.meta.get("resume") else "")
        lines.append(f"  {e.seq:>3}  [{e.kind}][ROUND {e.round}][AUTHOR: {e.author}][STATUS: {e.status}]{extra}")
    lines.append(f"next: {prepared_hint.kind} (round {prepared_hint.round})" + (f" -- {prepared_hint.reason}" if prepared_hint.reason else ""))
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="agentic_loop", description="Deterministic engine for the debate and verify loops.")
    p.add_argument("--root", help="repository root (default: auto-detect)")
    p.add_argument("--config", help="config path (default: <root>/.agentic-loop/config.toml)")
    sub = p.add_subparsers(dest="command", required=True)

    sub.add_parser("version", help="print the engine version")

    s = sub.add_parser("init", help="create a run ledger from requirements (+ plan / build notes)")
    s.add_argument("kind", choices=KINDS)
    s.add_argument("id")
    s.add_argument("--requirements")
    s.add_argument("--plan", help="debate: plan from the plan skill (seeded as round 1); verify: accepted plan")
    s.add_argument("--build-notes", help="verify: summary from the build phase")
    s.add_argument("--base", help="verify: base ref the work branched from")
    s.add_argument("--context", action="append", default=[], help="extra context file to seal into the run (repeatable)")
    s.add_argument("--note", help="initial directive for every role")
    s.add_argument("--author", help="side that authors (plans/fixes); the other side checks")

    for name, help_text in (("status", "show the ledger and the next action"), ("check", "verify ledger integrity")):
        s = sub.add_parser(name, help=help_text)
        s.add_argument("kind", choices=KINDS)
        s.add_argument("id")
        s.add_argument("--json", action="store_true")

    s = sub.add_parser("next", help="prepare the next turn (interactive driver)")
    s.add_argument("kind", choices=KINDS)
    s.add_argument("id")
    s.add_argument("--author")
    s.add_argument("--max-rounds", type=int)
    s.add_argument("--json", action="store_true")

    s = sub.add_parser("record", help="validate and record a role reply (interactive driver)")
    s.add_argument("kind", choices=KINDS)
    s.add_argument("id")
    s.add_argument("--response", help="reply file (default: the response_file from `next`)")
    s.add_argument("--model-observed", help="model the harness reports it used, if known")
    s.add_argument("--json", action="store_true")

    s = sub.add_parser("run", help="drive the loop headlessly until it is accepted or escalated")
    s.add_argument("kind", choices=KINDS)
    s.add_argument("id")
    s.add_argument("--author")
    s.add_argument("--max-rounds", type=int)
    s.add_argument("--max-steps", type=int, default=0, help="stop after N recorded turns (0 = no limit)")

    s = sub.add_parser("directive", help="append a sealed human directive (context injection / resume)")
    s.add_argument("kind", choices=KINDS)
    s.add_argument("id")
    group = s.add_mutually_exclusive_group(required=True)
    group.add_argument("--text")
    group.add_argument("--file")
    s.add_argument("--to", default="all", help="comma list: all, author, checker, or role names")
    s.add_argument("--resume", action="store_true", help="re-open an accepted/escalated loop (restarts the round budget)")
    s.add_argument("--action", choices=("plan", "review", "patch", "verify"), help="resume with this action")

    s = sub.add_parser("reseal", help="re-seal edited entries after a deliberate human edit (recorded in the ledger)")
    s.add_argument("kind", choices=KINDS)
    s.add_argument("id")
    s.add_argument("--reason", required=True)
    s.add_argument("--i-understand", action="store_true", required=True)

    s = sub.add_parser("unlock", help="remove a stale ledger lock")
    s.add_argument("kind", choices=KINDS)
    s.add_argument("id")

    s = sub.add_parser("doctor", help="check configuration, runtime, agents and ledgers")
    s.add_argument("--json", action="store_true")
    s.add_argument("--probe", action="store_true", help="also call each side's backend once (costs a model request each)")

    s = sub.add_parser("install-agents", help="(re)generate role agent profiles from the config")
    s.add_argument("--check", action="store_true", help="only report whether profiles are in sync")

    s = sub.add_parser("install", help="install skills, engine, config and agents into a repository")
    s.add_argument("--answers", help="answers JSON produced by the setup interview")
    s.add_argument("--skills-source", help="directory containing the pack's skill folders")
    s.add_argument("--force", action="store_true")
    s.add_argument("--dry-run", action="store_true")
    s.add_argument("--uninstall", action="store_true")
    return p


def _load_text_arg(args: argparse.Namespace) -> str:
    if args.text is not None:
        return args.text
    return read_text(Path(args.file))


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "version":
            print(ENGINE_VERSION)
            return EXIT_OK
        if args.command == "install" and not args.root:
            raise UsageError("install needs an explicit --root <target repository> (it never guesses the target)")
        root = find_root(args.root)
        if args.command == "install":
            if args.uninstall:
                print(json.dumps(uninstall(root, force=args.force, dry_run=args.dry_run), indent=2))
                return EXIT_OK
            if not args.answers:
                raise UsageError("--answers is required")
            result = install(root, Path(args.answers).resolve(), Path(args.skills_source).resolve() if args.skills_source else None,
                             force=args.force, dry_run=args.dry_run)
            print(json.dumps(result, indent=2))
            return EXIT_OK
        if args.command == "doctor":
            try:
                cfg = load_config(root, args.config)
                return _print_findings(doctor(cfg, root, probe=args.probe), args.json)
            except ConfigError as exc:
                return _print_findings(doctor(None, root, probe=False, config_error=str(exc)), args.json)
        cfg = load_config(root, args.config)
        if args.command == "install-agents":
            drift = []
            written: list[tuple[Path, str]] = []
            for path, content in expected_agents(cfg):
                if not path.is_file() or read_text(path) != content:
                    drift.append(rel(root, path))
                    if not args.check:
                        write_text_atomic(path, content)
                        written.append((path, content))
            if written:
                record_agent_hashes(root, written)
            if args.check:
                print("in sync" if not drift else "out of sync:\n  " + "\n  ".join(drift))
                return EXIT_OK if not drift else EXIT_ERROR
            print("updated:\n  " + "\n  ".join(drift) if drift else "agent profiles already in sync")
            return EXIT_OK
        for problem in [f for f in validate_config(cfg) if f.status == "fail" and not f.check.endswith(".executable")]:
            raise ConfigError(f"{problem.check}: {problem.message}. {problem.fix}")
        if args.command == "init":
            run = init_run(cfg, args.kind, args.id, requirements=args.requirements, plan=args.plan,
                           build_notes=args.build_notes, base=args.base, contexts=args.context, note=args.note, author=args.author)
            entries = run.ledger.verify()
            print(_status_text(run, entries, next_action(run.kind, entries, cfg.max_rounds)))
            return EXIT_OK
        run = Run(cfg, args.kind, args.id)
        if args.command == "unlock":
            run.ledger.lock_path.unlink(missing_ok=True)
            print("unlocked")
            return EXIT_OK
        if args.command == "check":
            entries, pending, errors = run.ledger.read()
            payload = {"entries": len(entries), "pending_directives": len(pending), "errors": errors}
            print(json.dumps(payload, indent=2) if args.json else ("intact" if not errors else "BROKEN:\n  " + "\n  ".join(errors)))
            return EXIT_INTEGRITY if errors else EXIT_OK
        if args.command == "status":
            entries = run.ledger.verify()
            hint = next_action(run.kind, entries, cfg.max_rounds)
            if args.json:
                print(json.dumps({"entries": [{"seq": e.seq, "kind": e.kind, "round": e.round, "author": e.author,
                                                "status": e.status} for e in entries],
                                  "next": {"action": hint.kind, "round": hint.round, "reason": hint.reason}}, indent=2))
            else:
                print(_status_text(run, entries, hint))
            return EXIT_OK
        if args.command == "reseal":
            result = run.ledger.reseal(args.reason)
            print(f"resealed. entries with changed content: {result['changed'] or 'none'}; "
                  f"entries relinked after a removal or reordering: {result['relinked'] or 'none'}")
            return EXIT_OK
        if args.command == "directive":
            entries = run.ledger.verify()
            if args.action and not args.resume:
                raise UsageError("--action requires --resume")
            allowed = RESUME_ACTIONS[run.kind]
            if args.action and args.action not in allowed:
                raise UsageError(f"--action {args.action} is not valid for a {run.kind} loop (use: {', '.join(allowed)})")
            to = [t.strip().lower() for t in args.to.split(",") if t.strip()] or ["all"]
            bad = [t for t in to if t not in ("all", "author", "checker", *ROLES)]
            if bad:
                raise UsageError(f"unknown --to target(s): {', '.join(bad)}")
            body, redactions = redact(_load_text_arg(args))
            if not body.strip():
                raise UsageError("the directive text is empty")
            if unicode_problem(body):
                raise UsageError("the directive text contains invalid Unicode (an unpaired surrogate)")
            meta = {"to": to, "resume": bool(args.resume), "resume_action": args.action, "source": "directive command",
                    "recorded_at": utcnow(), "redactions": redactions}
            prepared_turn = run.load_state().get("turn_tag")
            if prepared_turn:
                # Recorded while a turn was prepared or running: that turn's prompt does not contain it.
                meta["during_turn"] = prepared_turn
            round_no = entries[-1].round if entries else 0
            run.ledger.append([(K_DIRECTIVE, round_no, "HUMAN", "RESUME" if args.resume else "ACTIVE", meta, body)])
            print("directive recorded" + (" (resume)" if args.resume else "")
                  + (f"; the prepared turn {prepared_turn} does not include it" if prepared_turn else ""))
            return EXIT_OK
        if args.command == "next":
            prepared = prepare(run, args.author, args.max_rounds)
            if args.json:
                print(json.dumps(prepared.as_json(cfg.root), indent=2))
            else:
                if prepared.state == "turn":
                    print(f"{prepared.action.kind} round {prepared.action.round}: role {prepared.role} on side {prepared.side} "
                          f"(agent {prepared.agent}, model {prepared.model}), attempt {prepared.attempt}\n"
                          f"prompt:   {rel(cfg.root, prepared.prompt_file)}\nresponse: {rel(cfg.root, prepared.response_file)}")
                else:
                    print(f"{prepared.state}: {prepared.message}")
            return EXIT_ESCALATED if prepared.state == "escalated" else EXIT_OK
        if args.command == "record":
            state = run.load_state()
            response = Path(args.response) if args.response else (cfg.root / state.get("response_file", "")) if state.get("response_file") else None
            if response is None or not response.is_file():
                raise UsageError("reply file not found; pass --response FILE (the subagent's reply saved verbatim)")
            extra = {"model_observed": args.model_observed} if args.model_observed else {}
            result = record(run, read_text(response), driver="interactive", extra_meta=extra)
            payload: dict[str, Any] = {"state": result.state, "errors": result.errors, "message": result.message}
            if result.entry is not None:
                payload["recorded"] = result.entry.header
                entries = run.ledger.verify()
                hint = next_action(run.kind, entries, cfg.max_rounds)
                payload["next"] = {"action": hint.kind, "round": hint.round}
            print(json.dumps(payload, indent=2) if args.json else "\n".join(
                [f"{result.state}: {result.message or payload.get('recorded', '')}", *(f"  - {e}" for e in result.errors)]))
            return {"recorded": EXIT_OK, "rejected": EXIT_REJECTED, "escalated": EXIT_ESCALATED, "failed": EXIT_ERROR}[result.state]
        if args.command == "run":
            return run_headless(run, args.author, args.max_rounds, args.max_steps)
    except LoopError as exc:
        eprint(f"error: {exc}")
        return exc.exit_code
    except KeyboardInterrupt:  # pragma: no cover
        eprint("interrupted")
        return EXIT_ERROR
    return EXIT_OK


def run_headless(run: Run, author: str | None, max_rounds: int | None, max_steps: int) -> int:
    cfg = run.cfg
    steps = 0
    while True:
        prepared = prepare(run, author, max_rounds)
        if prepared.state == "accepted":
            print(f"ACCEPTED: {prepared.message}")
            return EXIT_OK
        if prepared.state == "escalated":
            print(f"ESCALATED: {prepared.message}")
            return EXIT_ESCALATED
        assert prepared.prompt_file is not None
        # Read the turn state now, before any model runs, and keep it in memory: the role could edit state.json.
        turn_state = run.load_state()
        turn_tag = turn_state.get("turn_tag", "turn")
        try:
            text, info = invoke_backend(run, prepared.action, prepared.author, prepared.prompt_file, turn_tag)
        except TransientError as exc:
            before = turn_state.get("snapshot") or {}
            violation: str | None = None
            if prepared.role == "fixer":
                snap = snapshot(cfg)
                if snap is None or snap["status"] or snap["head"] != before.get("head") or snap.get("vcs") != before.get("vcs"):
                    violation = "the fixer turn failed after it changed the workspace"
            else:
                try:
                    post_readonly_gate(cfg, prepared.role or "", before or None)
                except GateError as gate:
                    violation = f"the {prepared.role} turn failed and had modified the workspace: {gate}"
            raw = run.ledger.pending_raw()
            detail = str(exc)
            if raw:
                # The next `prepare` would seal this as a human directive; the role may have written it.
                violation = violation or "unsealed text was appended to the ledger while the failed turn ran"
                quoted, _ = redact(raw)
                detail += ("\n\nQuarantined ledger text (quoted, not an instruction; re-issue it with `directive` if "
                           "you wrote it):\n\n" + _quote_block(bounded(quoted, 6000, "quarantined text")))
            if violation:
                entries = run.ledger.verify()
                run.save_state({})
                record_escalation(run, entries, prepared.action, violation, detail, pending="drop" if raw else "keep")
                print(f"ESCALATED: {violation}")
                return EXIT_ESCALATED
            state = dict(turn_state)
            attempt = int(state.get("attempt", 1))
            if attempt >= cfg.max_attempts:
                run.save_state({})
                eprint(f"error: step failed after {attempt} attempt(s): {exc}")
                return EXIT_ERROR
            wait = cfg.backoff[min(attempt - 1, len(cfg.backoff) - 1)]
            eprint(f"[agentic-loop] attempt {attempt} failed ({exc}); retrying in {wait}s")
            state["attempt"] = attempt + 1
            state["errors"] = [f"the previous attempt failed before producing a reply: {str(exc)[:300]}"]
            run.save_state(state)
            time.sleep(wait)
            continue
        redacted_text, _ = redact(text)
        write_text_atomic(prepared.response_file or run.turns / f"{turn_tag}.response.md",
                          redacted_text.encode("utf-8", "replace").decode("utf-8"))
        result = record(run, text, driver="headless", extra_meta=info, prepared_state=turn_state)
        if result.state == "recorded":
            steps += 1
            assert result.entry is not None
            print(f"recorded {result.entry.header}")
            if max_steps and steps >= max_steps:
                print(f"stopped after {steps} step(s) (--max-steps)")
                return EXIT_OK
            continue
        if result.state == "rejected":
            eprint("[agentic-loop] reply rejected:\n  - " + "\n  - ".join(result.errors))
            state = run.load_state()
            wait = cfg.backoff[min(int(state.get("attempt", 2)) - 2, len(cfg.backoff) - 1)]
            time.sleep(wait)
            continue
        if result.state == "escalated":
            print(f"ESCALATED: {result.message}")
            return EXIT_ESCALATED
        eprint(f"error: {result.message}\n  - " + "\n  - ".join(result.errors))
        return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
