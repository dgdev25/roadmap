"""The supported-version policy (three newest in-support Python and Node lines) must agree everywhere.

Minimums are enforced in several places; this test fails if any of them drifts:

- Python 3.13+: roadmap.py runtime guard, doctor, install.sh, install.ps1, ruff target, CI test matrix.
- Node 22+: doctor, tests/ui package.json engines + .npmrc engine-strict, playwright.config.ts, CI matrices.
"""

from __future__ import annotations

import json
import re
import sys
import unittest

from _support import REPO_ROOT, SKILL_DIR

sys.path.insert(0, str(SKILL_DIR / "scripts"))
from roadmap_pkg import doctor  # noqa: E402

PY_MIN = doctor.MIN_PYTHON
NODE_MIN = doctor.MIN_NODE[0]
SUPPORTED_PY = [f"3.{PY_MIN[1] + i}" for i in range(3)]
SUPPORTED_NODE = [str(NODE_MIN + 2 * i) for i in range(3)]
CI = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
UI = REPO_ROOT / "tests" / "ui"


def _matrix(key: str) -> list[list[str]]:
    return [re.findall(r'"([^"]+)"', m) for m in re.findall(rf"\n\s+{key}: \[([^\]]*)\]", CI)]


class PythonPolicyTests(unittest.TestCase):
    def test_floor(self) -> None:
        self.assertEqual(PY_MIN, (3, 13))

    def test_ci_matrix_is_the_three_supported_lines(self) -> None:
        matrices = _matrix("python")
        self.assertTrue(matrices, "ci.yml has no python matrix")
        for m in matrices:
            self.assertEqual(m, SUPPORTED_PY)

    def test_pinned_default_is_newest_supported(self) -> None:
        self.assertEqual((REPO_ROOT / ".python-version").read_text().strip(), SUPPORTED_PY[-1])

    def test_ruff_targets_the_floor(self) -> None:
        pyproject = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
        self.assertIn(f'target-version = "py3{PY_MIN[1]}"', pyproject)

    def test_runtime_guard_and_docs(self) -> None:
        script = (SKILL_DIR / "scripts" / "roadmap.py").read_text(encoding="utf-8")
        self.assertIn(f"MIN_PYTHON = {PY_MIN!r}", script)
        floor = f"Python {PY_MIN[0]}.{PY_MIN[1]}+"
        for doc in (REPO_ROOT / "README.md", REPO_ROOT / "docs" / "prerequisites.md", SKILL_DIR / "SKILL.md"):
            self.assertIn(floor, doc.read_text(encoding="utf-8"), doc.name)


class NodePolicyTests(unittest.TestCase):
    def test_floor(self) -> None:
        self.assertEqual(NODE_MIN, 22)

    def test_ci_matrices_are_the_three_supported_lines(self) -> None:
        matrices = _matrix("node")
        self.assertGreaterEqual(len(matrices), 2, "install and ui jobs should both matrix Node")
        for m in matrices:
            self.assertEqual(m, SUPPORTED_NODE)

    def test_pinned_default_is_newest_supported(self) -> None:
        self.assertEqual((REPO_ROOT / ".nvmrc").read_text().strip(), SUPPORTED_NODE[-1])

    def test_ui_package_enforces_engines(self) -> None:
        pkg = json.loads((UI / "package.json").read_text(encoding="utf-8"))
        self.assertEqual(pkg["engines"]["node"], f">={NODE_MIN}")
        npmrc = (UI / ".npmrc").read_text(encoding="utf-8")
        self.assertRegex(npmrc, r"(?m)^engine-strict=true$")
        config = (UI / "playwright.config.ts").read_text(encoding="utf-8")
        self.assertIn(f"const MIN_NODE_MAJOR = {NODE_MIN};", config)

    def test_readme_documents_floor(self) -> None:
        self.assertIn(f"Node.js {NODE_MIN}+", (REPO_ROOT / "docs" / "prerequisites.md").read_text(encoding="utf-8"))
        self.assertIn(f"Node {NODE_MIN}+", (REPO_ROOT / "AGENTS.md").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
