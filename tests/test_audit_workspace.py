"""Tests for the integrated /audit workspace page and navigation links."""

from __future__ import annotations

from pathlib import Path
import sys

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "plugins" / "roadmap" / "skills" / "roadmap" / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

from roadmap_pkg.server import render_audit_page_html  # noqa: E402


def test_render_audit_page_html_has_sort_pagination_and_escaping() -> None:
    out = render_audit_page_html("acme</script>app", api_token="tok-123")
    assert "acme&lt;/script&gt;app" in out
    assert "data-col=" in out
    assert "Prev" in out and "Next" in out
    assert "/api/audit/latest" in out
    assert "/api/audit/import" in out


def test_all_workspace_templates_link_to_audit() -> None:
    for name in ("board_template.html", "commits_template.html", "analytics_template.html", "audit_template.html"):
        text = (SCRIPTS_DIR / name).read_text(encoding="utf-8")
        assert 'href="/audit"' in text, f"{name} missing href=\"/audit\""
