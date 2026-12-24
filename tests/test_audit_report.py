"""The audit HTML report: what the renderer puts in the page, and that audit text cannot become markup."""

from __future__ import annotations

import importlib.util
import json
import re
import sys
import unittest
from pathlib import Path

from _support import SCRIPT_PATH

RENDERER = Path(__file__).resolve().parents[1] / "plugins/roadmap/skills/roadmap/audit/scripts/render_audit_html.py"


if str(SCRIPT_PATH.parent) not in sys.path:
    sys.path.insert(0, str(SCRIPT_PATH.parent))


def load_renderer():
    spec = importlib.util.spec_from_file_location("audit_report_renderer", RENDERER)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod  # dataclasses resolve annotations through sys.modules
    spec.loader.exec_module(mod)
    return mod


MOD = load_renderer()

STATES_MD = """# Codebase Audit — 2026-12-10

## Bugs

- [ ] **[1] [P0] Security** — Waiting item
      What.
      Why.
      📍 a.py:1

- [~] **[2] [P1] Bug** — Working item
      What.
      Why.
      📍 b.py:2

- [x] ~~**[3] [P1] Bug** — Fixed item~~ **COMPLETED 2026-12-10**
      ~~What.~~
      ~~Why.~~
      📍 c.py:3
      ↳ Fixed: patched it (abc1234)

- [ ] **[4] [P2] Bug** — Blocked item
      What.
      Why.
      📍 d.py:4
      ↳ Blocked: needs a key

- [ ] **[5] [P2] Bug** — Declined item
      What.
      Why.
      📍 e.py:5
      ↳ Not actioned: accepted risk

- [ ] **[6] [P3] Bug** — Half-done item
      What.
      Why.
      📍 f.py:6
      ↳ Partially addressed 2026-12-10: one of two

- [ ] **[7] [P3] Bug** — Unblocked item
      What.
      Why.
      📍 g.py:7
      ↳ Blocked: needs a key
      ↳ Partially addressed 2026-12-10: key supplied
"""


def page_data(html_text: str) -> dict:
    m = re.search(r'<script type="application/json" id="auditData">(.*?)</script>', html_text, re.S)
    assert m is not None
    return json.loads(m.group(1))


class AuditReportTests(unittest.TestCase):
    def render(self, md: str) -> str:
        return MOD.render_html(MOD.parse_audit_markdown(md), raw_markdown=md)

    def test_each_finding_gets_the_state_the_page_shows(self) -> None:
        items = {i["num"]: i for i in page_data(self.render(STATES_MD))["items"]}
        states = {num: item["state"] for num, item in items.items()}
        self.assertEqual(
            states,
            {1: "waiting", 2: "working", 3: "fixed", 4: "skipped", 5: "skipped", 6: "waiting", 7: "waiting"},
        )
        self.assertEqual(items[3]["note"], "patched it (abc1234)")
        self.assertEqual(items[3]["completed"], "10 December 2026")
        self.assertEqual(items[4]["note"], "needs a key")

    def test_working_items_pulse_and_respect_reduced_motion(self) -> None:
        css = MOD.REPORT_CSS
        self.assertRegex(css, r"\.row\.working\{[^}]*animation:pulse")
        reduced = css.split("prefers-reduced-motion:reduce", 1)[1]
        self.assertRegex(reduced, r"\.row\.working[^{]*\{animation:none\}")

    def test_audit_text_cannot_break_out_of_the_page(self) -> None:
        payload = "</script><script>alert(1)</script><!-- <img src=x onerror=alert(2)>"
        md = (
            f"# Audit {payload}\n\nQuick run (--quick): {payload}\n\n## Bugs\n\n"
            f"- [ ] **[1] [P0] Bug** — Title {payload}\n      What {payload}\n      Why {payload}\n"
            f"      📍 a.py {payload}\n      ↳ Blocked: {payload}\n\n## Features\n\n{payload}\n"
        )
        out = self.render(md)
        self.assertNotIn("<script>alert(1)", out)
        self.assertNotIn("<img src=x", out)
        self.assertEqual(out.count("<script"), 2)
        self.assertEqual(out.count("</script>"), 2)
        self.assertIn(payload, page_data(out)["items"][0]["title"])

    def test_resolved_since_list_is_escaped_and_diff_filter_needs_a_comparison(self) -> None:
        self.assertNotIn('id="diffFilter"', self.render(STATES_MD))
        prev = MOD.parse_audit_markdown("# A\n\n## Bugs\n\n- [ ] **[1] [P1] Bug** — Gone <svg onload=alert(1)>\n      W.\n      Y.\n      📍 z.py:1\n")
        curr = MOD.parse_audit_markdown("# B\n\n## Bugs\n\nNone found.\n")
        MOD.apply_comparison(curr, prev, prev_label="prev.md")
        out = MOD.render_html(curr)
        self.assertIn('id="diffFilter"', out)
        self.assertIn("Resolved since previous audit (1)", out)
        self.assertIn("Gone &lt;svg onload=alert(1)&gt;", out)
        self.assertNotIn("<svg onload", out)

    def test_board_policy_matches_what_browsers_hash_on_windows(self) -> None:
        from roadmap_pkg.server import _hashed_inline_csp

        out = self.render(STATES_MD)
        self.assertEqual(_hashed_inline_csp(out.replace("\n", "\r\n")), _hashed_inline_csp(out))

    def test_page_has_no_inline_handlers_or_outside_requests(self) -> None:
        out = self.render(STATES_MD)
        self.assertNotRegex(out, r"<[a-z][^>]*\son[a-z]+=")
        self.assertNotRegex(out, r"(?:src|href)=[\"']https?:")
        self.assertNotIn("innerHTML", out)



class ReadableReportTests(unittest.TestCase):
    """The copy shared with Atlas: fixed IDs, and no report it cannot read passing as empty."""

    def test_ids_survive_renumbering_and_moved_lines(self):
        moved = STATES_MD.replace("**[1] [P0]", "**[9] [P0]").replace("a.py:1", "a.py:77")
        ids = [[i.id for i in MOD.parse_audit_markdown(text).sections["Bugs"]] for text in (STATES_MD, moved)]
        self.assertEqual(ids[0], ids[1])
        self.assertEqual(len(set(ids[0])), len(ids[0]))

    def test_findings_it_cannot_read_are_reported(self):
        self.assertEqual(MOD.parse_audit_markdown(STATES_MD).problems, [])
        table = "# Audit\n\n## Critical findings\n\n| # | Finding |\n|---|---|\n| 1 | Broken |\n"
        self.assertTrue(MOD.parse_audit_markdown(table).problems)


if __name__ == "__main__":
    unittest.main()
