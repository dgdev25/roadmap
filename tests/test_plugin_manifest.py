"""Structural checks for the Claude Code plugin marketplace packaging.

These run on every OS in the CI matrix and need nothing but the stdlib. When the
`claude` CLI is on PATH, the official `claude plugin validate --strict` checks run too.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import unittest
from pathlib import Path

from _support import (
    MARKETPLACE_JSON,
    PLUGIN_DIR,
    PLUGIN_JSON,
    REPO_ROOT,
    SKILL_DIR,
    skill_manifest,
)

KEBAB = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
SEMVER = re.compile(r"^\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?$")
RESERVED_PREFIXES = ("claude-", "anthropic-", "anthropics-", "cc-plugin-")


def parse_frontmatter(path) -> tuple[dict[str, str], str]:
    text = path.read_text(encoding="utf-8")
    m = re.match(r"^---\r?\n(.*?)\r?\n---\r?\n(.*)$", text, re.S)
    if not m:
        raise AssertionError(f"{path} has no YAML frontmatter")
    raw, body = m.group(1), m.group(2)
    fields: dict[str, str] = {}
    key = None
    for line in raw.splitlines():
        km = re.match(r"^([A-Za-z0-9_-]+):\s*(.*)$", line)
        if km:
            key = km.group(1)
            val = km.group(2).strip()
            fields[key] = "" if val in (">", "|", ">-", "|-") else val
        elif key and line.startswith((" ", "\t")):
            fields[key] = (fields[key] + " " + line.strip()).strip()
    return fields, body


class MarketplaceManifestTests(unittest.TestCase):
    def setUp(self) -> None:
        self.mkt = json.loads(MARKETPLACE_JSON.read_text(encoding="utf-8"))
        self.plugin = json.loads(PLUGIN_JSON.read_text(encoding="utf-8"))

    def test_marketplace_required_fields(self) -> None:
        self.assertRegex(self.mkt["name"], KEBAB)
        self.assertFalse(self.mkt["name"].startswith(RESERVED_PREFIXES))
        self.assertTrue(self.mkt["owner"]["name"])
        self.assertTrue(self.mkt.get("description"))
        self.assertIsInstance(self.mkt["plugins"], list)
        self.assertEqual(len(self.mkt["plugins"]), 1)
        names = [p["name"] for p in self.mkt["plugins"]]
        self.assertEqual(len(names), len(set(names)), "duplicate plugin names in marketplace")

    def test_plugin_entry_source_resolves_inside_repo(self) -> None:
        entry = self.mkt["plugins"][0]
        self.assertEqual(entry["name"], "roadmap")
        src = entry["source"]
        self.assertTrue(src.startswith("./"), "relative sources must start with ./")
        self.assertNotIn("..", src)
        self.assertNotIn("\\", src, "use forward slashes in manifest paths")
        resolved = (REPO_ROOT / src).resolve()
        self.assertEqual(resolved, PLUGIN_DIR.resolve())
        self.assertTrue((resolved / ".claude-plugin" / "plugin.json").is_file())
        root = self.mkt.get("metadata", {}).get("pluginRoot")
        if root:
            self.assertTrue((REPO_ROOT / root).is_dir())

    def test_plugin_json_fields(self) -> None:
        p = self.plugin
        self.assertRegex(p["name"], KEBAB)
        self.assertFalse(p["name"].startswith(RESERVED_PREFIXES))
        self.assertRegex(p["version"], SEMVER)
        self.assertTrue(p["description"])
        self.assertTrue(p["author"]["name"])
        self.assertEqual(p["license"], "MIT")
        self.assertTrue(p["homepage"].startswith("https://"))
        self.assertIsInstance(p["keywords"], list)

    def test_versions_and_descriptions_agree(self) -> None:
        entry = self.mkt["plugins"][0]
        self.assertEqual(entry["name"], self.plugin["name"])
        self.assertEqual(entry["version"], self.plugin["version"],
                         "marketplace entry and plugin.json versions must match (claude plugin tag enforces this)")
        self.assertEqual(entry["description"], self.plugin["description"])

    def test_no_components_inside_claude_plugin_dir(self) -> None:
        # Only manifests (and an optional icon) belong in .claude-plugin/.
        allowed = {"plugin.json", "icon.png"}
        for p in (PLUGIN_DIR / ".claude-plugin").iterdir():
            self.assertIn(p.name, allowed, f"unexpected file in .claude-plugin/: {p.name}")

    def test_plugin_tree_is_portable(self) -> None:
        self.assertFalse((PLUGIN_DIR / "CLAUDE.md").exists(), "CLAUDE.md at a plugin root is never loaded")
        self.assertTrue((PLUGIN_DIR / "LICENSE").is_file())
        for p in PLUGIN_DIR.rglob("*"):
            self.assertFalse(p.is_symlink(), f"symlinks are rejected by plugin loading: {p}")
            rel = p.relative_to(PLUGIN_DIR).as_posix()
            self.assertNotRegex(rel, r'[<>:"|?*]', f"path not valid on Windows: {rel}")
        tracked = subprocess.run(["git", "ls-files", "plugins"], cwd=REPO_ROOT, capture_output=True, text=True)
        if tracked.returncode == 0:
            self.assertNotIn("__pycache__", tracked.stdout)
            lowered = [ln.lower() for ln in tracked.stdout.splitlines()]
            self.assertEqual(len(lowered), len(set(lowered)), "case-insensitive path collision (breaks macOS/Windows)")


class SkillPackagingTests(unittest.TestCase):
    def test_skill_frontmatter(self) -> None:
        fm, body = parse_frontmatter(SKILL_DIR / "SKILL.md")
        self.assertEqual(fm.get("name"), "roadmap")
        self.assertEqual(fm.get("name"), SKILL_DIR.name, "skill name should match its directory")
        desc = fm.get("description", "")
        self.assertGreater(len(desc), 40)
        self.assertLessEqual(len(desc), 1024)
        self.assertIn("ROADMAP.md", desc)
        self.assertTrue(body.strip())

    def test_audit_subskill_frontmatter(self) -> None:
        fm, _ = parse_frontmatter(SKILL_DIR / "audit" / "SKILL.md")
        self.assertEqual(fm.get("name"), "roadmap-audit")
        self.assertLessEqual(len(fm.get("description", "")), 1024)

    def test_skill_uses_portable_script_paths(self) -> None:
        text = (SKILL_DIR / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("${CLAUDE_SKILL_DIR}/scripts/roadmap.py", text)
        self.assertNotRegex(text, r"/home/|/Users/|C:\\\\", "no absolute machine paths in SKILL.md")

    def test_required_runtime_files_shipped(self) -> None:
        files = skill_manifest(SKILL_DIR)
        for rel in (
            "SKILL.md",
            "WORKFLOW.md",
            "scripts/roadmap.py",
            "scripts/board_template.html",
            "scripts/commits_template.html",
            "scripts/analytics_template.html",
            "scripts/roadmap_pkg/__init__.py",
            "scripts/roadmap_pkg/server.py",
            "audit/SKILL.md",
            "audit/WORKFLOW.md",
            "audit/scripts/render_audit_html.py",
        ):
            self.assertIn(rel, files)

    def test_markdown_links_resolve(self) -> None:
        # A gitignored target exists on the author's machine only, so check what git ships.
        listed = subprocess.run(
            ["git", "ls-files", "--cached", "--others", "--exclude-standard"],
            cwd=REPO_ROOT, capture_output=True, text=True, encoding="utf-8", check=True,
        ).stdout.splitlines()
        shipped = {REPO_ROOT / p for p in listed}
        shipped |= {parent for p in shipped for parent in p.parents}
        for md in [REPO_ROOT / "README.md", REPO_ROOT / "AGENTS.md", *(REPO_ROOT / "docs").glob("*.md"), *SKILL_DIR.rglob("*.md")]:
            text = md.read_text(encoding="utf-8")
            for target in re.findall(r"\]\(([^)\s#]+)\)", text) + re.findall(r'<img src="([^"]+)"', text):
                if re.match(r"^[a-z]+://|^mailto:", target):
                    continue
                self.assertIn(Path(os.path.normpath(md.parent / target)), shipped, f"{md.relative_to(REPO_ROOT)} links to missing {target}")


@unittest.skipUnless(shutil.which("claude"), "claude CLI not installed")
class ClaudeValidateTests(unittest.TestCase):
    def _validate(self, path) -> subprocess.CompletedProcess:
        return subprocess.run(
            [shutil.which("claude"), "plugin", "validate", str(path), "--strict"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120,
        )

    def test_marketplace_validates_strict(self) -> None:
        res = self._validate(REPO_ROOT)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

    def test_plugin_validates_strict(self) -> None:
        res = self._validate(PLUGIN_DIR)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)


if __name__ == "__main__":
    unittest.main()
