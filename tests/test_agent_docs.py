"""Agent instruction files and README landing page stay wired up correctly.

AGENTS.md is the single source of agent instructions. CLAUDE.md (Claude Code) and GEMINI.md
(Gemini CLI) contain only an import of it, so the three can never drift apart.
"""

from __future__ import annotations

import re
import unittest

from _support import REPO_ROOT

AGENTS = REPO_ROOT / "AGENTS.md"


def _imports(path) -> list[str]:
    return [ln.strip() for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]


class AgentInstructionFilesTests(unittest.TestCase):
    def test_agents_md_exists_and_is_substantive(self) -> None:
        text = AGENTS.read_text(encoding="utf-8")
        self.assertGreater(len(text.splitlines()), 40)
        for needle in ("python3 -m unittest discover -s tests", "ruff check .", "Hard rules", "Windows"):
            self.assertIn(needle, text)

    def test_claude_md_only_imports_agents_md(self) -> None:
        # Claude Code memory: "CLAUDE.md files can import additional files using @path/to/import syntax."
        self.assertEqual(_imports(REPO_ROOT / "CLAUDE.md"), ["@AGENTS.md"])

    def test_gemini_md_only_imports_agents_md(self) -> None:
        # Gemini CLI memory import processor: "@./file.md" (relative paths are resolved from GEMINI.md).
        self.assertEqual(_imports(REPO_ROOT / "GEMINI.md"), ["@./AGENTS.md"])

    def test_imports_resolve(self) -> None:
        for name in ("CLAUDE.md", "GEMINI.md"):
            for line in _imports(REPO_ROOT / name):
                target = (REPO_ROOT / line.lstrip("@")).resolve()
                self.assertTrue(target.is_file(), f"{name} imports missing {line}")

    def test_commands_in_agents_md_point_at_real_paths(self) -> None:
        text = AGENTS.read_text(encoding="utf-8")
        for rel in re.findall(r"`((?:plugins|tests|docs|\.claude-plugin|\.github)/[A-Za-z0-9_./-]+?)`", text):
            rel = rel.split("#")[0].rstrip("/")
            if "*" in rel or "<" in rel:
                continue
            self.assertTrue((REPO_ROOT / rel).exists(), f"AGENTS.md mentions missing path {rel}")


class AttributionPolicyTests(unittest.TestCase):
    def test_agents_md_forbids_ai_attribution(self) -> None:
        text = AGENTS.read_text(encoding="utf-8")
        self.assertIn("No AI attribution", text)
        for needle in ("Co-Authored-By:", "Claude-Session:", "Generated with"):
            self.assertIn(needle, text)

    def test_repo_files_carry_no_ai_attribution_trailers(self) -> None:
        pattern = re.compile(r"^(Co-Authored-By: .*(anthropic|openai|google)|Claude-Session: )", re.I | re.M)
        for path in [REPO_ROOT / "README.md", *(REPO_ROOT / "docs").glob("*.md"), *(REPO_ROOT / ".github").rglob("*.md")]:
            self.assertIsNone(pattern.search(path.read_text(encoding="utf-8")), f"attribution trailer in {path.name}")


class ReadmeLandingPageTests(unittest.TestCase):
    def setUp(self) -> None:
        self.readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")

    def test_badges_sit_under_the_title(self) -> None:
        lines = [ln for ln in self.readme.splitlines() if ln.strip()]
        self.assertTrue(lines[0].startswith("# "))
        badges = lines[1]
        self.assertIn("actions/workflows/ci.yml/badge.svg", badges)
        self.assertIn("License", badges)
        workflow = re.search(r"actions/workflows/([\w.-]+)/badge\.svg", badges).group(1)
        self.assertTrue((REPO_ROOT / ".github" / "workflows" / workflow).is_file())
        self.assertIn("](LICENSE)", badges)
        self.assertTrue((REPO_ROOT / "LICENSE").is_file())

    def test_readme_credits_the_original_author(self) -> None:
        readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("## Credits", readme)
        self.assertIn("[Lyle De Groot](https://github.com/dgdev25)", readme)
        self.assertIn("https://github.com/dgdev25/roadmap", readme)

    def test_readme_links_every_docs_page(self) -> None:
        index = (REPO_ROOT / "docs" / "README.md").read_text(encoding="utf-8")
        for page in sorted((REPO_ROOT / "docs").glob("*.md")):
            if page.name == "README.md":
                continue
            self.assertIn(f"docs/{page.name}", self.readme, f"README does not link {page.name}")
            self.assertIn(f"({page.name})", index, f"docs/README.md does not link {page.name}")


if __name__ == "__main__":
    unittest.main()
