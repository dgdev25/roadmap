#!/usr/bin/env python3
"""Render an Atlas /audit markdown document into a standalone HTML report.

Usage:
    python3 render_audit_html.py <audit-md-path> [--out <html-path>] [--open]

Parses the Phase 4 markdown checklist format (docs/audits/audit-YYYY-MM-DD.md)
and emits a self-contained dark terminal-styled HTML report with a summary
scorecard, Compact 5-Col Table (default), Detailed 6-Col Table, priority
filters, and live search. Pass --open to launch the HTML in the default browser.
"""

from __future__ import annotations

import argparse
import html
import os
import platform
import re
import shutil
import subprocess
import sys
import webbrowser
from dataclasses import dataclass, field
from pathlib import Path

SECTION_NAMES = ("Bugs", "Refactoring", "Features")

ITEM_RE = re.compile(
    r"^\s*-\s+\[(?P<done>[ xX])\]\s+"
    r"(?:~~)?"
    r"\*\*\[(?P<num>\d+)\]\s+\[(?P<sev>P[0-3])\]\s+(?P<cat>[^*]+?)\*\*"
    r"\s*(?:—|--|-)\s*"
    r"(?P<title>.+?)"
    r"(?:~~(?:\s+\*\*COMPLETED\s+(?P<completed>[^*]+)\*\*)?)?\s*$"
)

INLINE_CODE_RE = re.compile(r"`([^`]+)`")


@dataclass
class Finding:
    section: str
    num: int
    sev: str
    category: str
    title: str
    done: bool = False
    completed_date: str = ""
    what: str = ""
    why: str = ""
    location: str = ""
    note: str = ""


@dataclass
class AuditReport:
    title: str = "Codebase Audit"
    quick_banner: str = ""
    focus: str = ""
    security_detail: str = ""
    source_path: str = ""
    sections: dict[str, list[Finding]] = field(
        default_factory=lambda: {name: [] for name in SECTION_NAMES}
    )
    section_notes: dict[str, str] = field(default_factory=dict)


def _strip_strikethrough(text: str) -> str:
    s = text.strip()
    if s.startswith("~~") and s.endswith("~~") and len(s) >= 4:
        return s[2:-2].strip()
    return s


def parse_audit_markdown(md_text: str, source_path: str = "") -> AuditReport:
    report = AuditReport(source_path=source_path)
    current_section: str | None = None
    current_item: Finding | None = None
    explainer_lines: list[str] = []

    def flush_item() -> None:
        nonlocal current_item, explainer_lines
        if current_item is None:
            return
        if len(explainer_lines) >= 1:
            current_item.what = explainer_lines[0]
        if len(explainer_lines) >= 2:
            current_item.why = " ".join(explainer_lines[1:])
        report.sections[current_item.section].append(current_item)
        current_item = None
        explainer_lines = []

    for raw_line in md_text.splitlines():
        line = raw_line.rstrip()
        stripped = line.strip()

        if stripped.startswith("# ") and report.title == "Codebase Audit":
            report.title = stripped[2:].strip()
            continue

        if stripped.startswith("Quick run (--quick):"):
            report.quick_banner = stripped
            continue

        if stripped.startswith("Focus:") and current_section is None:
            report.focus = stripped[len("Focus:") :].strip()
            continue

        if stripped.startswith("Security detail:") and current_section is None:
            report.security_detail = stripped[len("Security detail:") :].strip()
            continue

        if stripped.startswith("## "):
            flush_item()
            heading = stripped[3:].strip()
            current_section = heading if heading in report.sections else None
            continue

        if current_section is None:
            continue

        m = ITEM_RE.match(line)
        if m:
            flush_item()
            current_item = Finding(
                section=current_section,
                num=int(m.group("num")),
                sev=m.group("sev").upper(),
                category=m.group("cat").strip(),
                title=m.group("title").strip(),
                done=m.group("done").lower() == "x",
                completed_date=(m.group("completed") or "").strip(),
            )
            continue

        if current_item is not None:
            if not stripped:
                continue
            if stripped.startswith("📍"):
                current_item.location = stripped[1:].strip()
            elif stripped.startswith("↳"):
                note_text = stripped[1:].strip()
                current_item.note = (
                    f"{current_item.note} · {note_text}" if current_item.note else note_text
                )
            else:
                cleaned = _strip_strikethrough(stripped)
                if cleaned:
                    explainer_lines.append(cleaned)
        elif stripped and not report.sections[current_section]:
            # Capture "None found." or "Excluded from this run by switch."
            report.section_notes[current_section] = stripped

    flush_item()
    return report


def _fmt_inline(text: str) -> str:
    """Escape HTML and style inline backtick code spans."""
    parts: list[str] = []
    last = 0
    for m in INLINE_CODE_RE.finditer(text):
        parts.append(html.escape(text[last : m.start()]))
        parts.append(f'<span class="term-code">{html.escape(m.group(1))}</span>')
        last = m.end()
    parts.append(html.escape(text[last:]))
    return "".join(parts)


def _cat_class(cat: str) -> str:
    c = cat.strip().lower()
    if "sec" in c:
        return "cat-sec"
    if "bug" in c:
        return "cat-bug"
    if "perf" in c:
        return "cat-perf"
    if "ux" in c:
        return "cat-ux"
    if "ref" in c:
        return "cat-ref"
    if "gap" in c:
        return "cat-gap"
    if "feat" in c:
        return "cat-feat"
    return "cat-other"


def _sev_class(sev: str) -> str:
    return f"sev-{sev.lower()}" if sev in ("P0", "P1", "P2", "P3") else "sev-p3"


def _render_section_compact(sec_name: str, items: list[Finding], empty_note: str) -> str:
    count_label = _section_count_label(sec_name, items, empty_note)
    header = (
        f'<div class="sec-heading" data-section="{html.escape(sec_name)}">'
        f'<span class="sec-title">{html.escape(sec_name)}</span>'
        f'<span class="sec-count">{html.escape(count_label)}</span>'
        f"</div>"
    )
    if not items:
        note = empty_note or "None found."
        return f'{header}<div class="empty-sec">{html.escape(note)}</div>'

    rows: list[str] = []
    for item in items:
        impact = item.why or item.what
        done_cls = " row-done" if item.done else ""
        done_tag = (
            f' <span class="done-badge">DONE {html.escape(item.completed_date)}</span>'
            if item.done
            else ""
        )
        summary_html = f'<span class="finding-title">{_fmt_inline(item.title)}</span>{done_tag}'
        if impact:
            summary_html += f' — <span class="finding-why">{_fmt_inline(impact)}</span>'
        if item.note:
            summary_html += f'<div class="finding-note">↳ {_fmt_inline(item.note)}</div>'

        search_blob = html.escape(
            f"{item.num} {item.sev} {item.category} {item.title} {item.what} {item.why} {item.location}".lower()
        )
        rows.append(
            f'<tr class="finding-row{done_cls}" data-sev="{html.escape(item.sev)}" data-search="{search_blob}">'
            f'<td class="col-id">{item.num}</td>'
            f'<td class="col-sev"><span class="sev {_sev_class(item.sev)}">{html.escape(item.sev)}</span></td>'
            f'<td class="col-cat"><span class="{_cat_class(item.category)}">{html.escape(item.category)}</span></td>'
            f"<td>{summary_html}</td>"
            f'<td class="col-loc">{html.escape(item.location)}</td>'
            f"</tr>"
        )

    return (
        f"{header}"
        f'<table class="term-table" data-section-table="{html.escape(sec_name)}">'
        f"<thead><tr>"
        f'<th class="col-id">#</th>'
        f'<th class="col-sev">Sev</th>'
        f'<th class="col-cat">Category</th>'
        f"<th>Finding &amp; Impact</th>"
        f'<th class="col-loc">Location</th>'
        f"</tr></thead>"
        f"<tbody>{''.join(rows)}</tbody>"
        f"</table>"
    )


def _render_section_detailed(sec_name: str, items: list[Finding], empty_note: str) -> str:
    count_label = _section_count_label(sec_name, items, empty_note)
    header = (
        f'<div class="sec-heading" data-section="{html.escape(sec_name)}">'
        f'<span class="sec-title">{html.escape(sec_name)}</span>'
        f'<span class="sec-count">{html.escape(count_label)}</span>'
        f"</div>"
    )
    if not items:
        note = empty_note or "None found."
        return f'{header}<div class="empty-sec">{html.escape(note)}</div>'

    rows: list[str] = []
    for item in items:
        done_cls = " row-done" if item.done else ""
        done_tag = (
            f' <span class="done-badge">DONE {html.escape(item.completed_date)}</span>'
            if item.done
            else ""
        )
        what_html = f'<div class="finding-title">{_fmt_inline(item.title)}{done_tag}</div>'
        if item.what:
            what_html += f'<div class="finding-sub">{_fmt_inline(item.what)}</div>'
        why_html = _fmt_inline(item.why) if item.why else "—"
        if item.note:
            why_html += f'<div class="finding-note">↳ {_fmt_inline(item.note)}</div>'

        search_blob = html.escape(
            f"{item.num} {item.sev} {item.category} {item.title} {item.what} {item.why} {item.location}".lower()
        )
        rows.append(
            f'<tr class="finding-row{done_cls}" data-sev="{html.escape(item.sev)}" data-search="{search_blob}">'
            f'<td class="col-id">{item.num}</td>'
            f'<td class="col-sev"><span class="sev {_sev_class(item.sev)}">{html.escape(item.sev)}</span></td>'
            f'<td class="col-cat"><span class="{_cat_class(item.category)}">{html.escape(item.category)}</span></td>'
            f"<td>{what_html}</td>"
            f'<td class="finding-why">{why_html}</td>'
            f'<td class="col-loc">{html.escape(item.location)}</td>'
            f"</tr>"
        )

    return (
        f"{header}"
        f'<table class="term-table" data-section-table="{html.escape(sec_name)}">'
        f"<thead><tr>"
        f'<th class="col-id">#</th>'
        f'<th class="col-sev">Sev</th>'
        f'<th class="col-cat">Type</th>'
        f"<th>Finding</th>"
        f"<th>Why It Matters</th>"
        f'<th class="col-loc">Location</th>'
        f"</tr></thead>"
        f"<tbody>{''.join(rows)}</tbody>"
        f"</table>"
    )


def _section_count_label(sec_name: str, items: list[Finding], empty_note: str) -> str:
    n = len(items)
    if n == 0:
        return f"({empty_note})" if empty_note else "(0 items)"
    noun = "item" if n == 1 else "items"
    if sec_name == "Refactoring":
        return f"({n} {noun} · behavior preserved)"
    if sec_name == "Features":
        gaps = sum(1 for i in items if i.category.lower() == "gap")
        feats = n - gaps
        parts = []
        if gaps:
            parts.append(f"{gaps} Gap" + ("s" if gaps != 1 else ""))
        if feats:
            parts.append(f"{feats} Feature" + ("s" if feats != 1 else ""))
        suffix = f" · {', '.join(parts)}" if parts else ""
        return f"({n} {noun}{suffix})"
    return f"({n} {noun})"


def _infer_codebase_name(source_path: str) -> str:
    if not source_path:
        return ""
    try:
        p = Path(source_path).resolve()
    except OSError:
        return ""
    if p.parent.name == "audits" and p.parent.parent.name == "docs" and p.parent.parent.parent.name:
        return p.parent.parent.parent.name
    for anc in p.parents:
        if (anc / ".git").exists() and anc.name:
            return anc.name
    return p.parent.name if p.parent.name else ""


def render_html(report: AuditReport, raw_markdown: str = "") -> str:
    all_items = [item for sec in SECTION_NAMES for item in report.sections[sec]]
    total = len(all_items)
    p_counts = {lvl: sum(1 for i in all_items if i.sev == lvl) for lvl in ("P0", "P1", "P2", "P3")}
    bugs_n = len(report.sections["Bugs"])
    ref_n = len(report.sections["Refactoring"])
    feat_n = len(report.sections["Features"])
    gaps_n = sum(1 for i in report.sections["Features"] if i.category.lower() == "gap")
    pure_feat_n = feat_n - gaps_n

    compact_sections = "".join(
        _render_section_compact(sec, report.sections[sec], report.section_notes.get(sec, ""))
        for sec in SECTION_NAMES
    )
    detailed_sections = "".join(
        _render_section_detailed(sec, report.sections[sec], report.section_notes.get(sec, ""))
        for sec in SECTION_NAMES
    )

    quick_html = (
        f'<div class="quick-banner">⚡ {html.escape(report.quick_banner)}</div>'
        if report.quick_banner
        else ""
    )

    meta_parts = []
    if report.focus:
        meta_parts.append(f'Focus: <span class="term-code">{html.escape(report.focus)}</span>')
    if report.security_detail:
        meta_parts.append(
            f'Security: <span class="term-code">{html.escape(report.security_detail)}</span>'
        )
    meta_html = " · ".join(meta_parts) if meta_parts else "Full codebase audit"

    source_display = report.source_path or "docs/audits/audit.md"
    codebase_name = _infer_codebase_name(report.source_path)
    display_title = report.title
    if codebase_name and codebase_name.lower() not in display_title.lower():
        display_title = f"{codebase_name} — {display_title}"
    title_esc = html.escape(display_title)

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>{title_esc}</title>
<style>
  :root {{
    --bg-page: #0b0e13;
    --bg-term: #13171e;
    --bg-chrome: #1b2029;
    --bg-panel: #171c25;
    --border-subtle: #28303e;
    --border-box: #3a4558;
    --text-main: #d8dee9;
    --text-bright: #f1f5f9;
    --text-dim: #7c8798;
    --text-muted: #5a6475;
    --cyan: #56c2ff;
    --green: #6ee7b7;
    --yellow: #fbbf24;
    --orange: #fb923c;
    --red: #f87171;
    --purple: #c084fc;
    --blue: #60a5fa;
    --p0-bg: rgba(248, 113, 113, 0.16);
    --p1-bg: rgba(251, 146, 60, 0.16);
    --p2-bg: rgba(251, 191, 36, 0.14);
    --p3-bg: rgba(148, 163, 184, 0.14);
    --font-mono: "JetBrains Mono", "Cascadia Code", "Fira Code", "SFMono-Regular", Consolas, "Liberation Mono", Menlo, monospace;
    --font-ui: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
  }}

  * {{ box-sizing: border-box; }}

  body {{
    margin: 0;
    padding: 24px 20px 48px;
    background: var(--bg-page);
    color: var(--text-main);
    font-family: var(--font-ui);
    line-height: 1.5;
  }}

  .page-header {{
    max-width: 1280px;
    margin: 0 auto 18px;
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 14px;
  }}

  .title-block h1 {{
    margin: 0;
    font-size: 18px;
    font-weight: 600;
    color: var(--text-bright);
    letter-spacing: -0.01em;
  }}

  .title-block p {{
    margin: 3px 0 0;
    font-size: 13px;
    color: var(--text-dim);
  }}

  .controls {{
    display: flex;
    flex-wrap: wrap;
    gap: 10px;
    align-items: center;
  }}

  .segmented {{
    display: inline-flex;
    background: var(--bg-chrome);
    border: 1px solid var(--border-subtle);
    border-radius: 8px;
    padding: 3px;
    gap: 2px;
  }}

  .segmented button {{
    background: transparent;
    color: var(--text-dim);
    border: none;
    padding: 6px 11px;
    border-radius: 6px;
    font-size: 12px;
    font-weight: 500;
    cursor: pointer;
    transition: all 0.14s ease;
    font-family: var(--font-ui);
  }}

  .segmented button:hover {{ color: var(--text-bright); }}
  .segmented button.active {{
    background: #273142;
    color: var(--cyan);
    box-shadow: 0 1px 2px rgba(0, 0, 0, 0.35);
  }}

  .search-input {{
    background: var(--bg-chrome);
    border: 1px solid var(--border-subtle);
    border-radius: 8px;
    color: var(--text-bright);
    padding: 7px 11px;
    font-size: 12px;
    font-family: var(--font-mono);
    min-width: 190px;
    outline: none;
  }}
  .search-input:focus {{ border-color: var(--cyan); }}
  .search-input::placeholder {{ color: var(--text-muted); }}

  .terminal-wrap {{
    max-width: 1280px;
    margin: 0 auto;
    transition: max-width 0.2s ease;
  }}
  .terminal-wrap.w-100 {{ max-width: 900px; }}
  .terminal-wrap.w-120 {{ max-width: 1120px; }}
  .terminal-wrap.w-140 {{ max-width: 1280px; }}

  .terminal {{
    background: var(--bg-term);
    border: 1px solid var(--border-subtle);
    border-radius: 12px;
    overflow: hidden;
    box-shadow: 0 22px 60px rgba(0, 0, 0, 0.55);
  }}

  .term-chrome {{
    background: var(--bg-chrome);
    border-bottom: 1px solid var(--border-subtle);
    padding: 10px 16px;
    display: flex;
    align-items: center;
    justify-content: space-between;
    font-family: var(--font-mono);
    font-size: 12px;
    color: var(--text-dim);
  }}

  .dots {{
    display: flex;
    gap: 7px;
    align-items: center;
  }}
  .dot {{ width: 11px; height: 11px; border-radius: 50%; }}
  .dot.r {{ background: #ef4444; opacity: 0.85; }}
  .dot.y {{ background: #eab308; opacity: 0.85; }}
  .dot.g {{ background: #22c55e; opacity: 0.85; }}

  .term-body {{
    padding: 20px 22px 26px;
    font-family: var(--font-mono);
    font-size: 12.5px;
    line-height: 1.55;
    overflow-x: auto;
  }}

  .term-header-line {{ color: var(--text-bright); margin-bottom: 4px; }}
  .term-meta {{ color: var(--text-dim); margin-bottom: 14px; }}
  .term-code {{ color: var(--cyan); }}

  .quick-banner {{
    margin: 8px 0 12px;
    padding: 8px 12px;
    border-left: 3px solid var(--yellow);
    background: rgba(251, 191, 36, 0.08);
    color: var(--yellow);
    font-size: 12px;
  }}

  .scorecard {{
    display: inline-grid;
    grid-template-columns: repeat(4, auto);
    border: 1px solid var(--border-box);
    margin: 4px 0 18px;
    background: rgba(255, 255, 255, 0.015);
  }}
  .score-cell {{
    padding: 6px 16px;
    border-right: 1px solid var(--border-box);
  }}
  .score-cell:last-child {{ border-right: none; }}
  .score-label {{
    font-size: 11px;
    color: var(--text-dim);
    text-transform: uppercase;
    letter-spacing: 0.04em;
  }}
  .score-val {{
    font-size: 13px;
    font-weight: 700;
    color: var(--text-bright);
    margin-top: 1px;
  }}

  .sec-heading {{
    margin: 20px 0 8px;
    display: flex;
    align-items: baseline;
    gap: 10px;
  }}
  .sec-title {{
    color: var(--text-bright);
    font-weight: 700;
    font-size: 13.5px;
    text-decoration: underline;
    text-underline-offset: 4px;
    text-decoration-color: var(--border-box);
  }}
  .sec-count {{ color: var(--text-dim); font-size: 12px; }}

  .empty-sec {{
    color: var(--text-muted);
    font-style: italic;
    padding: 4px 0 8px;
  }}

  table.term-table {{
    width: 100%;
    border-collapse: collapse;
    border: 1px solid var(--border-box);
    margin-bottom: 8px;
    font-size: 12px;
  }}
  table.term-table th {{
    text-align: left;
    padding: 7px 10px;
    background: rgba(255, 255, 255, 0.035);
    color: var(--text-bright);
    font-weight: 700;
    border-bottom: 1px solid var(--border-box);
    border-right: 1px solid #2a3342;
    white-space: nowrap;
  }}
  table.term-table th:last-child,
  table.term-table td:last-child {{ border-right: none; }}

  table.term-table td {{
    padding: 7px 10px;
    border-bottom: 1px solid #222a36;
    border-right: 1px solid #222a36;
    vertical-align: top;
  }}
  table.term-table tbody tr:hover {{ background: rgba(86, 194, 255, 0.04); }}
  table.term-table tbody tr:last-child td {{ border-bottom: none; }}

  .row-done {{ opacity: 0.62; }}
  .row-done .finding-title {{ text-decoration: line-through; }}

  .done-badge {{
    display: inline-block;
    margin-left: 6px;
    padding: 0 5px;
    border-radius: 3px;
    font-size: 10.5px;
    font-weight: 700;
    background: rgba(110, 231, 183, 0.16);
    color: var(--green);
    text-decoration: none;
  }}

  .col-id {{
    width: 38px;
    color: var(--text-dim);
    text-align: right;
    white-space: nowrap;
    font-weight: 600;
  }}
  .col-sev {{ width: 48px; white-space: nowrap; }}
  .col-cat {{ width: 98px; white-space: nowrap; }}
  .col-loc {{ width: 230px; color: var(--cyan); word-break: break-word; }}

  .sev {{
    display: inline-block;
    padding: 0 5px;
    border-radius: 3px;
    font-weight: 700;
    font-size: 11.5px;
  }}
  .sev-p0 {{ color: var(--red); background: var(--p0-bg); }}
  .sev-p1 {{ color: var(--orange); background: var(--p1-bg); }}
  .sev-p2 {{ color: var(--yellow); background: var(--p2-bg); }}
  .sev-p3 {{ color: #94a3b8; background: var(--p3-bg); }}

  .cat-sec {{ color: var(--red); }}
  .cat-bug {{ color: var(--orange); }}
  .cat-perf {{ color: var(--yellow); }}
  .cat-ux {{ color: var(--purple); }}
  .cat-ref {{ color: var(--blue); }}
  .cat-gap {{ color: var(--orange); }}
  .cat-feat {{ color: var(--green); }}
  .cat-other {{ color: var(--text-main); }}

  .finding-title {{ color: var(--text-bright); font-weight: 600; }}
  .finding-sub {{ color: var(--text-main); margin-top: 3px; }}
  .finding-why {{ color: var(--text-dim); }}
  .finding-note {{ color: var(--green); margin-top: 4px; font-size: 11.5px; }}

  .quote-hint {{
    margin: 18px 0 0;
    padding-left: 12px;
    border-left: 2px solid var(--border-box);
    color: var(--text-dim);
  }}

  pre.raw-md {{
    margin: 0;
    white-space: pre-wrap;
    overflow-x: auto;
    color: var(--text-main);
    font-family: var(--font-mono);
    font-size: 12px;
    line-height: 1.5;
  }}

  .hidden {{ display: none !important; }}
</style>
</head>
<body>

<div class="page-header">
  <div class="title-block">
    <h1>{title_esc}</h1>
    <p>Companion HTML report for <code>{html.escape(source_display)}</code></p>
  </div>

  <div class="controls">
    <input class="search-input" id="searchBox" type="search" placeholder="Filter findings / files..." aria-label="Filter findings" />

    <div class="segmented" role="group" aria-label="Severity filter">
      <button class="active" data-sev-filter="ALL">All</button>
      <button data-sev-filter="P0">P0</button>
      <button data-sev-filter="P1">P1</button>
      <button data-sev-filter="P2">P2</button>
      <button data-sev-filter="P3">P3</button>
    </div>

    <div class="segmented" role="tablist" aria-label="Layout view">
      <button class="active" data-view="compact">Compact</button>
      <button data-view="detailed">Detailed</button>
      <button data-view="raw">Markdown</button>
    </div>

    <div class="segmented" role="group" aria-label="Terminal width">
      <button data-width="w-100">100</button>
      <button data-width="w-120">120</button>
      <button class="active" data-width="w-140">140</button>
    </div>
  </div>
</div>

<div class="terminal-wrap w-140" id="termWrap">
  <div class="terminal">
    <div class="term-chrome">
      <div class="dots">
        <span class="dot r"></span>
        <span class="dot y"></span>
        <span class="dot g"></span>
        <span style="margin-left: 8px;">/atlas/audit — {title_esc}</span>
      </div>
      <span id="chromeMeta">{total} findings · Compact 5-col Table</span>
    </div>

    <div class="term-body">
      <div class="term-header-line">📄 Source: <span class="term-code">{html.escape(source_display)}</span></div>
      <div class="term-meta">{meta_html}</div>
      {quick_html}

      <div class="scorecard">
        <div class="score-cell">
          <div class="score-label">Total</div>
          <div class="score-val">{total} findings</div>
        </div>
        <div class="score-cell">
          <div class="score-label">By Priority</div>
          <div class="score-val"><span style="color:var(--red)">{p_counts['P0']} P0</span> · <span style="color:var(--orange)">{p_counts['P1']} P1</span> · <span style="color:var(--yellow)">{p_counts['P2']} P2</span> · <span style="color:#94a3b8">{p_counts['P3']} P3</span></div>
        </div>
        <div class="score-cell">
          <div class="score-label">Bugs / Refactor</div>
          <div class="score-val">{bugs_n} / {ref_n}</div>
        </div>
        <div class="score-cell">
          <div class="score-label">Features</div>
          <div class="score-val">{feat_n} ({gaps_n} Gaps · {pure_feat_n} Feat)</div>
        </div>
      </div>

      <div id="view-compact">
        {compact_sections}
      </div>

      <div id="view-detailed" class="hidden">
        {detailed_sections}
      </div>

      <div id="view-raw" class="hidden">
        <pre class="raw-md">{html.escape(raw_markdown)}</pre>
      </div>

      <div class="quote-hint">
        Reply in the terminal with group selections, specific item numbers (e.g. <span class="term-code">1 3 5</span>), or <span class="term-code">none</span> to close without acting.
      </div>
    </div>
  </div>
</div>

<script>
  const views = ["compact", "detailed", "raw"];
  const viewLabels = {{
    compact: "Compact 5-col Table",
    detailed: "Detailed 6-col Table",
    raw: "Markdown Source"
  }};
  let activeView = "compact";
  let activeSev = "ALL";
  let searchTerm = "";

  const chromeMeta = document.getElementById("chromeMeta");
  const termWrap = document.getElementById("termWrap");

  function applyFilters() {{
    const q = searchTerm.trim().toLowerCase();
    let visibleCount = 0;
    const activeContainer = document.getElementById(`view-${{activeView}}`);
    document.querySelectorAll(".finding-row").forEach(row => {{
      const sevMatch = activeSev === "ALL" || row.dataset.sev === activeSev;
      const textMatch = !q || (row.dataset.search || "").includes(q);
      const show = sevMatch && textMatch;
      row.classList.toggle("hidden", !show);
      if (show && activeContainer && activeContainer.contains(row)) {{
        visibleCount++;
      }}
    }});
    if (activeView === "raw") {{
      chromeMeta.textContent = `{total} findings · ${{viewLabels[activeView]}}`;
    }} else {{
      const shown = (activeSev !== "ALL" || q) ? `${{visibleCount}}/{total} shown` : `{total} findings`;
      chromeMeta.textContent = `${{shown}} · ${{viewLabels[activeView]}}`;
    }}
  }}

  document.querySelectorAll("[data-view]").forEach(btn => {{
    btn.addEventListener("click", () => {{
      activeView = btn.dataset.view;
      document.querySelectorAll("[data-view]").forEach(b => b.classList.toggle("active", b === btn));
      views.forEach(v => document.getElementById(`view-${{v}}`).classList.toggle("hidden", v !== activeView));
      applyFilters();
    }});
  }});

  document.querySelectorAll("[data-sev-filter]").forEach(btn => {{
    btn.addEventListener("click", () => {{
      activeSev = btn.dataset.sevFilter;
      document.querySelectorAll("[data-sev-filter]").forEach(b => b.classList.toggle("active", b === btn));
      applyFilters();
    }});
  }});

  document.querySelectorAll("[data-width]").forEach(btn => {{
    btn.addEventListener("click", () => {{
      document.querySelectorAll("[data-width]").forEach(b => b.classList.toggle("active", b === btn));
      termWrap.classList.remove("w-100", "w-120", "w-140");
      termWrap.classList.add(btn.dataset.width);
    }});
  }});

  document.getElementById("searchBox").addEventListener("input", e => {{
    searchTerm = e.target.value;
    applyFilters();
  }});
</script>
</body>
</html>
"""


def open_in_browser(html_path: Path) -> bool:
    """Launch html_path in the default browser without blocking the CLI."""
    resolved = html_path.resolve()
    system = platform.system()
    try:
        if system == "Darwin" and shutil.which("open"):
            subprocess.Popen(
                ["open", str(resolved)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            return True
        if system == "Linux" and shutil.which("xdg-open"):
            if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
                return False
            subprocess.Popen(
                ["xdg-open", str(resolved)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            return True
        if system == "Windows" and hasattr(os, "startfile"):
            os.startfile(str(resolved))  # type: ignore[attr-defined]
            return True
        return bool(webbrowser.open(resolved.as_uri()))
    except Exception:
        return False


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Render an Atlas audit markdown file to HTML.")
    parser.add_argument("input_md", help="Path to docs/audits/audit-YYYY-MM-DD.md")
    parser.add_argument("--out", help="Output HTML path (defaults to sibling .html)")
    parser.add_argument(
        "--open",
        action="store_true",
        help="Launch the generated HTML report in the system default browser",
    )
    args = parser.parse_args(argv)

    in_path = Path(args.input_md)
    if not in_path.is_file():
        print(f"render_audit_html.py: input file not found: {in_path}", file=sys.stderr)
        return 1

    out_path = Path(args.out) if args.out else in_path.with_suffix(".html")
    md_text = in_path.read_text(encoding="utf-8")
    report = parse_audit_markdown(md_text, source_path=str(in_path))
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(render_html(report, raw_markdown=md_text), encoding="utf-8")
    print(f"Wrote {out_path}")

    if args.open:
        if open_in_browser(out_path):
            print(f"Opened {out_path} in default browser")
        else:
            print(
                f"Note: could not launch browser (headless environment?); open {out_path.resolve()} manually.",
                file=sys.stderr,
            )
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
