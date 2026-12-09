"""Installer and audit tests: install into a scratch repository, audit it, tamper with it, reinstall, uninstall."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

PACK = Path(__file__).resolve().parents[1]
SKILLS = PACK / "skills"


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


loop = _load("agentic_loop_installer", SKILLS / "agentic-loop-setup" / "assets" / "engine" / "agentic_loop.py")
audit = _load("agentic_loop_audit", SKILLS / "agentic-loop-audit" / "scripts" / "audit.py")


def git(root: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=root, check=True, capture_output=True, text=True).stdout.strip()


ANSWERS = {
    "harnesses": ["copilot", "claude"],
    "scope": "project",
    "driver": "interactive",
    "sides": {"claude": {"backend": "copilot", "model": "model-a"}, "gpt": {"backend": "copilot", "model": "model-b"}},
    "author": "claude",
    "agents": {"formats": ["copilot", "claude"]},
    "handoff": {"requirements": "docs/specs/{id}/requirements.md", "plan": "docs/specs/{id}/plan.md", "build_notes": ""},
    "git": {"base_ref": "", "protected_branches": ["main"], "commit_trailer": "", "commit_runs": False},
    "context": {"contract": "default", "files": ["AGENTS.md"],
                "commands": [{"name": "Changed files", "run": ["git", "diff", "--name-only", "{merge_base}...HEAD"],
                              "roles": ["verifier"], "kinds": ["verify"]}]},
    "verify": {"evidence_commands": ["python -m pytest -q"]},
    "limits": {"max_rounds": 8},
    "hook_docs": {"append_to": "AGENTS.md"},
}


def run_audit(*args: str) -> tuple[int, dict]:
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = audit.main([*args, "--json"])
    return code, json.loads(out.getvalue())


class PackTests(unittest.TestCase):
    def test_pack_is_valid(self):
        code, report = run_audit("--pack", str(PACK))
        fails = [f for f in report["findings"] if f["status"] == "fail"]
        self.assertEqual(code, 0, fails)
        self.assertTrue(any(f["check"] == "pack.debate.version" and f["status"] == "pass" for f in report["findings"]))

    def test_descriptions_fit_the_spec(self):
        for skill in loop.PACK_SKILLS:
            data, problems = audit.validate_skill(SKILLS / skill)
            self.assertIsNotNone(data, problems)
            self.assertLessEqual(len(data["description"]), 1024)
            self.assertEqual(data["name"], skill)
            self.assertEqual([p for p in problems if p[0] != "pass"], [])


class InstallTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        git(self.root, "init", "-q", "-b", "main")
        git(self.root, "config", "user.email", "t@example.invalid")
        git(self.root, "config", "user.name", "T")
        (self.root / "AGENTS.md").write_text("# Agents\n\nExisting guidance.\n", encoding="utf-8")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-qm", "init")
        self.answers = self.root / "answers.json"
        self.answers.write_text(json.dumps(ANSWERS), encoding="utf-8")

    def install(self, **kwargs):
        return loop.install(self.root, self.answers, SKILLS, force=kwargs.get("force", False), dry_run=kwargs.get("dry_run", False))

    def test_install_audit_tamper_reinstall_uninstall(self):
        dry = self.install(dry_run=True)
        self.assertTrue(dry["dry_run"])
        self.assertFalse((self.root / ".agentic-loop" / "config.toml").exists())

        result = self.install()
        self.assertGreater(result["managed_files"], 20)
        for rel_path in (".github/skills/debate/SKILL.md", ".claude/skills/verify/SKILL.md",
                         ".github/skills/agentic-loop-audit/scripts/audit.py", ".agentic-loop/bin/agentic_loop.py",
                         ".agentic-loop/contract.md", ".agentic-loop/instructions/verifier.md",
                         ".github/agents/loop-reviewer-gpt.agent.md", ".claude/agents/loop-fixer-claude.md"):
            self.assertTrue((self.root / rel_path).is_file(), rel_path)
        config = tomllib.loads((self.root / ".agentic-loop" / "config.toml").read_text(encoding="utf-8"))
        self.assertEqual(config["loop"]["max_rounds"], 8)
        self.assertEqual(config["sides"]["gpt"]["model"], "model-b")
        self.assertEqual(config["context"]["commands"][0]["roles"], ["verifier"])
        self.assertIn(".agentic-loop/runs/", (self.root / ".gitignore").read_text(encoding="utf-8"))
        agents_md = (self.root / "AGENTS.md").read_text(encoding="utf-8")
        self.assertIn("Existing guidance.", agents_md)
        self.assertEqual(agents_md.count("<!-- agentic-loop:begin -->"), 1)

        # The installed engine runs from its installed location and finds the repository by itself.
        doctor = subprocess.run([sys.executable, str(self.root / ".agentic-loop" / "bin" / "agentic_loop.py"), "doctor", "--json"],
                                cwd=self.root, capture_output=True, text=True)
        report = json.loads(doctor.stdout)
        self.assertFalse([f for f in report["findings"] if f["status"] == "fail"], report)

        code, report = run_audit("--root", str(self.root))
        fails = [f for f in report["findings"] if f["status"] == "fail"]
        self.assertEqual(code, 0, fails)
        checks = {f["check"]: f["status"] for f in report["findings"]}
        self.assertEqual(checks["discovery.copilot"], "pass")
        self.assertEqual(checks["discovery.claude"], "pass")
        # Copilot surfaces that read .claude/skills see two identical copies: reported, not failed.
        self.assertEqual(checks["shadowing.copilot.debate"], "warn")
        self.assertEqual(checks["versions"], "pass")

        # Re-installing is idempotent.
        again = self.install()
        self.assertEqual(again["actions"], [])

        # A local edit to a managed file is reported, and reinstall refuses to clobber it without --force.
        skill = self.root / ".github" / "skills" / "debate" / "SKILL.md"
        skill.write_text(skill.read_text(encoding="utf-8") + "\nlocal tweak\n", encoding="utf-8")
        code, report = run_audit("--root", str(self.root))
        self.assertTrue(any(f["status"] == "warn" and "modified" in f["message"] for f in report["findings"]))
        with self.assertRaises(loop.UsageError):
            self.install()
        self.install(force=True)
        self.assertNotIn("local tweak", skill.read_text(encoding="utf-8"))

        # Divergent copies across folders read by one harness are a failure.
        other = self.root / ".claude" / "skills" / "verify" / "SKILL.md"
        other.write_text(other.read_text(encoding="utf-8").replace("Verification invariant", "Stale copy"), encoding="utf-8")
        code, report = run_audit("--root", str(self.root))
        self.assertEqual(code, 1)
        self.assertTrue(any(f["check"] == "shadowing.copilot.verify" and f["status"] == "fail" for f in report["findings"]))

        # User-owned files survive reinstall; uninstall removes only unmodified managed files.
        contract = self.root / ".agentic-loop" / "contract.md"
        contract.write_text("# Our contract\n", encoding="utf-8")
        self.install(force=True)
        self.assertEqual(contract.read_text(encoding="utf-8"), "# Our contract\n")
        removed = loop.uninstall(self.root, force=False)
        self.assertFalse((self.root / ".github" / "skills" / "debate" / "SKILL.md").exists())
        self.assertTrue((self.root / ".agentic-loop" / "config.toml").exists())
        self.assertTrue(removed["removed"])

    def test_crlf_checkout_is_not_a_local_edit(self):
        # git's autocrlf rewrites line endings on checkout; that must not read as a local modification.
        self.install()
        skill = self.root / ".github" / "skills" / "verify" / "SKILL.md"
        skill.write_bytes(skill.read_bytes().replace(b"\n", b"\r\n"))
        code, report = run_audit("--root", str(self.root))
        self.assertFalse([f for f in report["findings"] if "modified" in f["message"] and f["status"] != "pass"])
        self.assertEqual(self.install()["actions"], [])

    def test_foreign_skill_with_the_same_name_blocks_install(self):
        foreign = self.root / ".github" / "skills" / "debate"
        foreign.mkdir(parents=True)
        (foreign / "SKILL.md").write_text("---\nname: debate\ndescription: someone else's debate skill\n---\nBody\n", encoding="utf-8")
        with self.assertRaises(loop.UsageError) as ctx:
            self.install()
        self.assertIn("modified locally", str(ctx.exception))

    def test_answers_are_validated(self):
        bad = dict(ANSWERS, sides={"a": {"backend": "copilot", "model": "same"}, "b": {"backend": "copilot", "model": "same"}})
        self.answers.write_text(json.dumps(bad), encoding="utf-8")
        with self.assertRaises(loop.UsageError) as ctx:
            self.install()
        self.assertIn("different models", str(ctx.exception))

    def test_audit_of_an_uninstalled_repository_fails_with_a_fix(self):
        code, report = run_audit("--root", str(self.root))
        self.assertEqual(code, 1)
        state = next(f for f in report["findings"] if f["check"] == "install.state")
        self.assertIn("agentic-loop-setup", state["fix"])

    # --- regression tests for the installer review findings ------------------------------------------------
    def state(self) -> dict:
        return json.loads((self.root / ".agentic-loop" / "install-state.json").read_text(encoding="utf-8"))

    def test_dry_run_lists_agents_and_answers_without_writing(self):
        result = self.install(dry_run=True)
        self.assertIn("create .github/agents/loop-reviewer-gpt.agent.md", result["actions"])
        self.assertIn("create .agentic-loop/setup-answers.json", result["actions"])
        self.assertFalse((self.root / ".github" / "agents").exists())

    def test_state_keys_are_repository_relative(self):
        self.install()
        keys = list(self.state()["files"])
        self.assertTrue(keys)
        for key in keys:
            self.assertFalse(Path(key).is_absolute(), key)
            self.assertTrue((self.root / key).is_file(), key)
        saved = json.loads((self.root / ".agentic-loop" / "setup-answers.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["sides"], ANSWERS["sides"])

    def test_uninstall_never_follows_keys_outside_the_install_locations(self):
        self.install()
        outside = Path(self.tmp.name).resolve().parent / f"{self.root.name}-victim.txt"
        outside.write_text("keep me", encoding="utf-8")
        self.addCleanup(lambda: outside.unlink(missing_ok=True))
        state = self.state()
        digest = loop.sha256_bytes(b"keep me")
        state["files"]["../" + outside.name] = digest
        state["files"][outside.as_posix()] = digest
        (self.root / ".agentic-loop" / "install-state.json").write_text(json.dumps(state), encoding="utf-8")
        result = loop.uninstall(self.root, force=True)
        self.assertTrue(outside.is_file())
        self.assertEqual(len(result["refused_outside_install_locations"]), 2)

    def test_uninstall_dry_run_changes_nothing(self):
        self.install()
        before = {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file() and ".git" not in p.parts}
        result = loop.uninstall(self.root, force=False, dry_run=True)
        self.assertTrue(result["removed"])
        after = {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file() and ".git" not in p.parts}
        self.assertEqual(before, after)

    def test_uninstall_removes_marked_blocks_and_tracks_kept_files(self):
        self.install()
        kept = self.root / ".claude" / "skills" / "debate" / "SKILL.md"
        kept.write_text(kept.read_text(encoding="utf-8") + "\nours\n", encoding="utf-8")
        result = loop.uninstall(self.root, force=False)
        self.assertEqual(result["kept_modified"], [".claude/skills/debate/SKILL.md"])
        self.assertEqual(sorted(result["removed_blocks"]), [".gitignore", "AGENTS.md"])
        agents_md = (self.root / "AGENTS.md").read_text(encoding="utf-8")
        self.assertIn("Existing guidance.", agents_md)
        self.assertNotIn("agentic-loop:begin", agents_md)
        self.assertNotIn("agentic-loop", (self.root / ".gitignore").read_text(encoding="utf-8"))
        self.assertFalse((self.root / ".github" / "skills").exists())  # emptied folders are pruned
        self.assertEqual(list(self.state()["files"]), [".claude/skills/debate/SKILL.md"])
        self.assertTrue(loop.uninstall(self.root, force=True)["removed"])
        self.assertFalse((self.root / ".agentic-loop" / "install-state.json").exists())

    def test_agent_profiles_go_through_the_conflict_check(self):
        self.install()
        agent = self.root / ".github" / "agents" / "loop-fixer-claude.agent.md"
        agent.write_text(agent.read_text(encoding="utf-8") + "\nlocal note\n", encoding="utf-8")
        with self.assertRaises(loop.UsageError) as ctx:
            self.install()
        self.assertIn("loop-fixer-claude.agent.md", str(ctx.exception))

    def test_install_agents_records_regenerated_hashes(self):
        self.install()
        config = self.root / ".agentic-loop" / "config.toml"
        config.write_text(config.read_text(encoding="utf-8").replace('"model-b"', '"model-c"'), encoding="utf-8")
        engine = self.root / ".agentic-loop" / "bin" / "agentic_loop.py"
        subprocess.run([sys.executable, str(engine), "install-agents"], cwd=self.root, check=True, capture_output=True)
        with self.assertRaises(loop.UsageError) as ctx:
            self.install()  # the edited config conflicts; the regenerated agents do not
        self.assertIn("config.toml", str(ctx.exception))
        self.assertNotIn("agents/", str(ctx.exception))

    def test_unedited_config_is_replaced_without_force(self):
        self.install()
        changed = dict(ANSWERS, limits={"max_rounds": 5})
        self.answers.write_text(json.dumps(changed), encoding="utf-8")
        result = self.install()
        config = tomllib.loads((self.root / ".agentic-loop" / "config.toml").read_text(encoding="utf-8"))
        self.assertEqual(config["loop"]["max_rounds"], 5)
        self.assertTrue(any(a.startswith("backup ") for a in result["actions"]))
        # A config the user edited needs --force.
        config_path = self.root / ".agentic-loop" / "config.toml"
        config_path.write_text(config_path.read_text(encoding="utf-8") + "\n# local note\n", encoding="utf-8")
        self.answers.write_text(json.dumps(ANSWERS), encoding="utf-8")
        with self.assertRaises(loop.UsageError):
            self.install()

    def test_reinstall_removes_files_of_a_dropped_harness(self):
        self.install()
        narrower = dict(ANSWERS, harnesses=["copilot"], agents={"formats": ["copilot"]})
        self.answers.write_text(json.dumps(narrower), encoding="utf-8")
        self.install()
        self.assertFalse((self.root / ".claude" / "skills" / "debate").exists())
        self.assertFalse((self.root / ".claude" / "agents").exists())
        self.assertTrue((self.root / ".github" / "skills" / "debate" / "SKILL.md").is_file())
        self.assertFalse([k for k in self.state()["files"] if k.startswith(".claude/")])

    def test_installed_copy_as_source_must_be_unmodified(self):
        self.install()
        installed = self.root / ".github" / "skills"
        again = loop.install(self.root, self.answers, installed, force=False, dry_run=True)  # pristine copy: fine
        self.assertTrue(again["dry_run"])
        skill = installed / "debate" / "SKILL.md"
        skill.write_text(skill.read_text(encoding="utf-8") + "\nsmuggled\n", encoding="utf-8")
        with self.assertRaises(loop.UsageError) as ctx:
            loop.install(self.root, self.answers, installed, force=True, dry_run=False)
        self.assertIn("differs from what was installed", str(ctx.exception))

    def test_fresh_in_repo_copy_such_as_gh_skill_install_is_accepted_with_a_warning(self):
        import shutil
        placed = self.root / ".github" / "skills"
        for skill in loop.PACK_SKILLS:
            shutil.copytree(SKILLS / skill, placed / skill, ignore=shutil.ignore_patterns("__pycache__"))
        result = loop.install(self.root, self.answers, placed, force=False, dry_run=False)
        self.assertTrue(result["actions"][0].startswith("warning: the skills source .github/skills"))
        self.assertTrue((self.root / ".claude" / "skills" / "debate" / "SKILL.md").is_file())

    def test_install_requires_an_explicit_root(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = loop.main(["install", "--answers", str(self.answers)])
        self.assertEqual(code, loop.EXIT_USAGE)
        self.assertIn("--root", err.getvalue())


class FrontmatterParserTests(unittest.TestCase):
    def test_parser_handles_the_spec_shapes(self):
        data, error, body = audit.parse_frontmatter(
            '---\nname: x-y\ndescription: "quoted: with colon"\nmetadata:\n  pack: agentic-loop\n  version: "1.0.0"\n'
            "allowed-tools: Read Grep\n---\n\n# Body\n"
        )
        self.assertIsNone(error)
        self.assertEqual(data["description"], "quoted: with colon")
        self.assertEqual(data["metadata"], {"pack": "agentic-loop", "version": "1.0.0"})
        self.assertIn("# Body", body)
        _, error, _ = audit.parse_frontmatter("# no frontmatter\n")
        self.assertIn("frontmatter", error)


if __name__ == "__main__":
    unittest.main()
