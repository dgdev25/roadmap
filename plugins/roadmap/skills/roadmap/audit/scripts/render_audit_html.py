#!/usr/bin/env python3
"""Render an Atlas /audit markdown document into a standalone HTML report.

Usage:
    python3 render_audit_html.py <audit-md-path> [--out <html-path>] [--open] [--strict] [--compare <prev-audit.md>] [--json] [--open-only]

Parses the Phase 4 markdown checklist format (docs/audits/audit-YYYY-MM-DD.md)
and emits a self-contained dark terminal-styled HTML report with a summary
scorecard, Compact 5-Col Table (default), Detailed 6-Col Table, priority
filters, and live search. Pass --open to launch the HTML in the default browser,
--strict to fail on any malformed checklist items, --compare <prev-audit.md>
to badge NEW/PERSISTING/RESOLVED findings against a previous audit document,
and --json (optionally with --open-only) to emit structured JSON to stdout
without writing an HTML file.
"""

from __future__ import annotations

import argparse
import hashlib
import html
import json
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
    r"^\s*-\s+\[(?P<done>[ xX~])\]\s+"
    r"(?:~~)?"
    r"\*\*\[(?P<num>\d{1,6})\]\s+\[(?P<sev>P[0-3])\]\s+(?P<cat>[^*]+?)\*\*"
    r"\s*(?:—|--|-)\s*"
    r"(?P<title>.+?)"
    r"(?:~~(?:\s+\*\*COMPLETED\s+(?P<completed>[^*]+)\*\*)?)?$"
)

INLINE_CODE_RE = re.compile(r"`([^`]+)`")
CHECKLIST_LINE_RE = re.compile(r"^\s*-\s+\[[ xX~]\]\s+")
DATE_RE = re.compile(r"\b(\d{4}-\d{2}-\d{2})\b")


@dataclass
class Finding:
    section: str
    num: int
    sev: str
    category: str
    title: str
    done: bool = False
    in_progress: bool = False
    completed_date: str = ""
    what: str = ""
    why: str = ""
    location: str = ""
    note: str = ""
    diff_status: str = ""


@dataclass
class AuditReport:
    title: str = "Codebase Audit"
    quick_banner: str = ""
    focus: str = ""
    security_detail: str = ""
    source_path: str = ""
    compare_summary: str = ""
    compare_resolved_items: list[Finding] = field(default_factory=list)
    sections: dict[str, list[Finding]] = field(
        default_factory=lambda: {name: [] for name in SECTION_NAMES}
    )
    section_notes: dict[str, str] = field(default_factory=dict)
    skipped_items: list[tuple[int, str]] = field(default_factory=list)


def _strip_strikethrough(text: str) -> str:
    s = text.strip()
    if s.startswith("~~"):
        s = s[2:].lstrip()
    if s.endswith("~~"):
        s = s[:-2].rstrip()
    return s


def parse_audit_markdown(md_text: str, source_path: str = "") -> AuditReport:
    report = AuditReport(source_path=source_path)
    current_section: str | None = None
    current_item: Finding | None = None
    explainer_lines: list[str] = []
    in_note = False
    skipping_malformed = False

    def flush_item() -> None:
        nonlocal current_item, explainer_lines, in_note
        if current_item is None:
            return
        if len(explainer_lines) >= 1:
            current_item.what = explainer_lines[0]
        if len(explainer_lines) >= 2:
            current_item.why = " ".join(explainer_lines[1:])
        report.sections[current_item.section].append(current_item)
        current_item = None
        explainer_lines = []
        in_note = False

    for line_no, raw_line in enumerate(md_text.splitlines(), start=1):
        line = raw_line.rstrip()
        stripped = line.strip()

        if stripped.startswith("# ") and report.title == "Codebase Audit":
            report.title = stripped[2:].strip()
            continue

        if stripped.startswith("Quick run (--quick):") and current_section is None:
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
            skipping_malformed = False
            heading = stripped[3:].strip()
            current_section = heading if heading in report.sections else None
            continue

        if current_section is None:
            continue

        m = ITEM_RE.match(line)
        if m:
            flush_item()
            skipping_malformed = False
            current_item = Finding(
                section=current_section,
                num=int(m.group("num")),
                sev=m.group("sev").upper(),
                category=m.group("cat").strip(),
                title=m.group("title").strip(),
                done=m.group("done").lower() == "x",
                in_progress=m.group("done") == "~",
                completed_date=(m.group("completed") or "").strip(),
            )
            continue

        if CHECKLIST_LINE_RE.match(line):
            flush_item()
            skipping_malformed = True
            report.skipped_items.append((line_no, stripped))
            continue

        if current_item is not None:
            if not stripped:
                continue
            if stripped.startswith("📍"):
                in_note = False
                current_item.location = stripped[1:].strip()
            elif stripped.startswith("↳"):
                in_note = True
                note_text = stripped[1:].strip()
                current_item.note = (
                    f"{current_item.note} · {note_text}" if current_item.note else note_text
                )
            elif in_note:
                current_item.note = f"{current_item.note} {stripped}"
            else:
                cleaned = _strip_strikethrough(stripped)
                if cleaned:
                    explainer_lines.append(cleaned)
        elif skipping_malformed:
            if not stripped:
                skipping_malformed = False
        elif stripped and not report.sections[current_section]:
            # Capture "None found." or "Excluded from this run by switch."
            report.section_notes[current_section] = stripped

    flush_item()
    return report


def apply_comparison(report: AuditReport, prev_report: AuditReport, prev_label: str = "") -> None:
    """Annotate findings as NEW, PERSISTING, or RESOLVED against a previous audit."""
    prev_open_keys: set[tuple[str, str]] = {
        (sec, item.title.strip().lower())
        for sec in SECTION_NAMES
        for item in prev_report.sections[sec]
        if not item.done
    }
    prev_done_keys: set[tuple[str, str]] = {
        (sec, item.title.strip().lower())
        for sec in SECTION_NAMES
        for item in prev_report.sections[sec]
        if item.done
    } - prev_open_keys
    curr_open_keys: set[tuple[str, str]] = set()
    curr_done_keys: set[tuple[str, str]] = set()
    new_n = persist_n = resolved_n = 0
    for sec in SECTION_NAMES:
        for item in report.sections[sec]:
            key = (sec, item.title.strip().lower())
            if item.done:
                curr_done_keys.add(key)
                if key in prev_open_keys:
                    item.diff_status = "RESOLVED"
                    resolved_n += 1
                elif key in prev_done_keys:
                    item.diff_status = ""
                else:
                    item.diff_status = ""
            else:
                curr_open_keys.add(key)
                if key in prev_open_keys:
                    item.diff_status = "PERSISTING"
                    persist_n += 1
                else:
                    # Includes regressions (previously in prev_done_keys, now open again)
                    item.diff_status = "NEW"
                    new_n += 1
    disappeared_keys = prev_open_keys - curr_open_keys - curr_done_keys
    seen_disappeared: set[tuple[str, str]] = set()
    resolved_items: list[Finding] = []
    for sec in SECTION_NAMES:
        for item in prev_report.sections[sec]:
            if item.done:
                continue
            key = (sec, item.title.strip().lower())
            if key in disappeared_keys and key not in seen_disappeared:
                seen_disappeared.add(key)
                resolved_items.append(item)
    report.compare_resolved_items = resolved_items
    resolved_n += len(disappeared_keys)
    label = prev_label or Path(prev_report.source_path).name or "previous audit"
    report.compare_summary = f"+{new_n} new · {persist_n} persisting · {resolved_n} resolved vs {label}"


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


def _render_section(
    sec_name: str, items: list[Finding], empty_note: str, *, detailed: bool
) -> str:
    count_label = _section_count_label(sec_name, items, empty_note)
    sec_esc = html.escape(sec_name)
    count_esc = html.escape(count_label)
    header = (
        f'<h2 class="sec-heading" data-section="{sec_esc}">'
        f'<span class="sec-title">{sec_esc}</span>'
        f'<span class="sec-count" data-base-label="{count_esc}">{count_esc}</span>'
        f"</h2>"
    )
    if not items:
        note = empty_note or "None found."
        return f'{header}<div class="empty-sec" data-section-empty="{sec_esc}">{html.escape(note)}</div>'

    rows: list[str] = []
    for orig_idx, item in enumerate(items):
        done_cls = " row-done" if item.done else (" row-working" if item.in_progress else "")
        done_tag = (
            f' <span class="done-badge">DONE {html.escape(item.completed_date)}</span>'
            if item.done
            else (' <span class="working-badge">WORKING</span>' if item.in_progress else "")
        )
        diff_cls = (
            f"diff-{item.diff_status.lower()}"
            if item.diff_status in ("NEW", "PERSISTING", "RESOLVED")
            else "diff-persisting"
        )
        diff_tag = (
            f' <span class="diff-badge {diff_cls}">{html.escape(item.diff_status)}</span>'
            if item.diff_status
            else ""
        )
        if detailed:
            what_html = f'<div class="finding-title">{_fmt_inline(item.title)}{done_tag}{diff_tag}</div>'
            if item.what:
                what_html += f'<div class="finding-sub">{_fmt_inline(item.what)}</div>'
            why_html = _fmt_inline(item.why) if item.why else "—"
            if item.note:
                why_html += f'<div class="finding-note">↳ {_fmt_inline(item.note)}</div>'
            middle_cells = f'<td>{what_html}</td><td class="finding-why">{why_html}</td>'
        else:
            impact = item.why or item.what
            summary_html = f'<span class="finding-title">{_fmt_inline(item.title)}</span>{done_tag}{diff_tag}'
            if impact:
                summary_html += f' — <span class="finding-why">{_fmt_inline(impact)}</span>'
            if item.note:
                summary_html += f'<div class="finding-note">↳ {_fmt_inline(item.note)}</div>'
            middle_cells = f"<td>{summary_html}</td>"

        search_blob = html.escape(
            f"{item.num} {item.sev} {item.category} {item.title} {item.what} {item.why} {item.location} {item.note} {item.completed_date} {item.diff_status}".lower()
        )
        loc_esc = html.escape(item.location)
        loc_cell = (
            f'<button type="button" class="loc-copy" data-copy-loc="{loc_esc}" title="Click to copy location">{loc_esc}</button>'
            if item.location
            else ""
        )
        rows.append(
            f'<tr class="finding-row{done_cls}" data-sev="{html.escape(item.sev)}" data-sec="{sec_esc}" data-cat="{html.escape(item.category)}" data-done="{"1" if item.done else "0"}" data-working="{"1" if item.in_progress else "0"}" data-diff="{html.escape(item.diff_status)}" data-num="{item.num}" data-loc="{html.escape(item.location.lower())}" data-orig-idx="{orig_idx}" data-search="{search_blob}">'
            f'<td class="col-sel"><input type="checkbox" class="row-select" data-item-num="{item.num}" aria-label="Select item {item.num}" /></td>'
            f'<td class="col-id">{item.num}</td>'
            f'<td class="col-sev"><span class="sev {_sev_class(item.sev)}">{html.escape(item.sev)}</span></td>'
            f'<td class="col-cat"><span class="{_cat_class(item.category)}">{html.escape(item.category)}</span></td>'
            f"{middle_cells}"
            f'<td class="col-loc">{loc_cell}</td>'
            f"</tr>"
        )

    if detailed:
        mid_headers = (
            '<th scope="col" class="col-cat" aria-sort="none"><button type="button" class="sort-btn" data-sort-key="cat">Type<span class="sort-ind" aria-hidden="true"></span></button></th>'
            '<th scope="col">Finding</th>'
            '<th scope="col">Why It Matters</th>'
        )
    else:
        mid_headers = (
            '<th scope="col" class="col-cat" aria-sort="none"><button type="button" class="sort-btn" data-sort-key="cat">Category<span class="sort-ind" aria-hidden="true"></span></button></th>'
            '<th scope="col">Finding &amp; Impact</th>'
        )

    return (
        f"{header}"
        f'<table class="term-table" data-section-table="{sec_esc}">'
        f"<thead><tr>"
        f'<th scope="col" class="col-sel"><input type="checkbox" class="sec-select-all" aria-label="Select all visible in {sec_esc}" /></th>'
        f'<th scope="col" class="col-id" aria-sort="none"><button type="button" class="sort-btn" data-sort-key="id">#<span class="sort-ind" aria-hidden="true"></span></button></th>'
        f'<th scope="col" class="col-sev" aria-sort="none"><button type="button" class="sort-btn" data-sort-key="sev">Sev<span class="sort-ind" aria-hidden="true"></span></button></th>'
        f"{mid_headers}"
        f'<th scope="col" class="col-loc" aria-sort="none"><button type="button" class="sort-btn" data-sort-key="loc">Location<span class="sort-ind" aria-hidden="true"></span></button></th>'
        f"</tr></thead>"
        f"<tbody>{''.join(rows)}</tbody>"
        f"</table>"
    )


def _render_section_compact(sec_name: str, items: list[Finding], empty_note: str) -> str:
    return _render_section(sec_name, items, empty_note, detailed=False)


def _render_section_detailed(sec_name: str, items: list[Finding], empty_note: str) -> str:
    return _render_section(sec_name, items, empty_note, detailed=True)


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


def _render_resolved_since(items: list[Finding]) -> str:
    if not items:
        return ""
    rows: list[str] = []
    for orig_idx, item in enumerate(items):
        loc_esc = html.escape(item.location)
        rows.append(
            "<tr>"
            f'<td class="col-id">{item.num}</td>'
            f'<td class="col-sev"><span class="sev {_sev_class(item.sev)}">{html.escape(item.sev)}</span></td>'
            f'<td class="col-cat"><span class="{_cat_class(item.category)}">{html.escape(item.category)}</span></td>'
            f'<td><span class="finding-title">{_fmt_inline(item.title)}</span></td>'
            f'<td class="col-loc">{loc_esc}</td>'
            "</tr>"
        )
    return (
        '<details class="resolved-since">'
        f"<summary>Resolved since previous audit ({len(items)})</summary>"
        '<table class="resolved-table">'
        "<thead><tr>"
        '<th scope="col" class="col-id">#</th>'
        '<th scope="col" class="col-sev">Sev</th>'
        '<th scope="col" class="col-cat">Category</th>'
        '<th scope="col">Finding</th>'
        '<th scope="col" class="col-loc">Location</th>'
        "</tr></thead>"
        f"<tbody>{''.join(rows)}</tbody>"
        "</table>"
        "</details>"
    )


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


def _infer_audit_date(report: AuditReport) -> str:
    m = DATE_RE.search(report.title)
    if m:
        return m.group(1)
    if report.source_path:
        m = DATE_RE.search(Path(report.source_path).name)
        if m:
            return m.group(1)
    return ""


def _finding_to_dict(item: Finding) -> dict[str, object]:
    return {
        "number": item.num,
        "section": item.section,
        "severity": item.sev,
        "category": item.category,
        "title": item.title,
        "what": item.what,
        "why": item.why,
        "location": item.location,
        "done": item.done,
        "completed_date": item.completed_date,
        "notes": item.note,
        "diff_status": item.diff_status,
    }


def report_to_dict(report: AuditReport, *, open_only: bool = False) -> dict[str, object]:
    """Serialize an AuditReport into a JSON-ready dictionary."""
    filtered_sections: dict[str, list[Finding]] = {
        sec: [item for item in report.sections[sec] if not open_only or not item.done]
        for sec in SECTION_NAMES
    }
    emitted_items = [item for sec in SECTION_NAMES for item in filtered_sections[sec]]
    return {
        "title": report.title,
        "codebase": _infer_codebase_name(report.source_path),
        "date": _infer_audit_date(report),
        "focus": report.focus,
        "security_detail": report.security_detail,
        "quick_banner": report.quick_banner,
        "compare_summary": report.compare_summary,
        "counts": {
            "total": len(emitted_items),
            "open": sum(1 for i in emitted_items if not i.done),
            "done": sum(1 for i in emitted_items if i.done),
            "by_severity": {
                lvl: sum(1 for i in emitted_items if i.sev == lvl)
                for lvl in ("P0", "P1", "P2", "P3")
            },
            "by_section": {sec: len(filtered_sections[sec]) for sec in SECTION_NAMES},
        },
        "sections": {
            sec: [_finding_to_dict(item) for item in filtered_sections[sec]]
            for sec in SECTION_NAMES
        },
        "compare_resolved_items": [
            _finding_to_dict(item) for item in report.compare_resolved_items
        ],
    }


REPORT_CSS = """\
  :root {
    color-scheme: dark;
    --bg-page: #0b0e13;
    --bg-term: #13171e;
    --bg-chrome: #1b2029;
    --bg-btn-active: #273142;
    --bg-head: rgba(255, 255, 255, 0.035);
    --bg-scorecard: rgba(255, 255, 255, 0.015);
    --bg-row-hover: rgba(86, 194, 255, 0.04);
    --border-subtle: #28303e;
    --border-box: #3a4558;
    --border-head: #2a3342;
    --border-cell: #222a36;
    --text-main: #d8dee9;
    --text-bright: #f1f5f9;
    --text-dim: #7c8798;
    --text-muted: #8b97ab;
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
    --p3-text: #94a3b8;
    --done-bg: rgba(110, 231, 183, 0.16);
    --shadow-term: 0 22px 60px rgba(0, 0, 0, 0.55);
    --shadow-bar: 0 6px 20px rgba(0, 0, 0, 0.45);
    --font-mono: "JetBrains Mono", "Cascadia Code", "Fira Code", "SFMono-Regular", Consolas, "Liberation Mono", Menlo, monospace;
    --font-ui: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
  }

  :root[data-theme="light"] {
    color-scheme: light;
    --bg-page: #f1f5f9;
    --bg-term: #ffffff;
    --bg-chrome: #f8fafc;
    --bg-btn-active: #ffffff;
    --bg-head: #f1f5f9;
    --bg-scorecard: #f8fafc;
    --bg-row-hover: rgba(3, 105, 161, 0.06);
    --border-subtle: #cbd5e1;
    --border-box: #cbd5e1;
    --border-head: #cbd5e1;
    --border-cell: #e2e8f0;
    --text-main: #1e293b;
    --text-bright: #0f172a;
    --text-dim: #475569;
    --text-muted: #64748b;
    --cyan: #0369a1;
    --green: #047857;
    --yellow: #b45309;
    --orange: #c2410c;
    --red: #b91c1c;
    --purple: #7e22ce;
    --blue: #1d4ed8;
    --p0-bg: rgba(185, 28, 28, 0.12);
    --p1-bg: rgba(194, 65, 12, 0.12);
    --p2-bg: rgba(180, 83, 9, 0.12);
    --p3-bg: rgba(100, 116, 139, 0.14);
    --p3-text: #475569;
    --done-bg: rgba(4, 120, 87, 0.12);
    --shadow-term: 0 12px 32px rgba(15, 23, 42, 0.08);
    --shadow-bar: 0 6px 20px rgba(15, 23, 42, 0.14);
  }

  * { box-sizing: border-box; }

  body {
    margin: 0;
    padding: 24px 20px 48px;
    background: var(--bg-page);
    color: var(--text-main);
    font-family: var(--font-ui);
    line-height: 1.5;
  }

  .page-header {
    max-width: 1280px;
    margin: 0 auto 18px;
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 14px;
  }

  .title-block h1 {
    margin: 0;
    font-size: 18px;
    font-weight: 600;
    color: var(--text-bright);
    letter-spacing: -0.01em;
  }

  .title-block p {
    margin: 3px 0 0;
    font-size: 13px;
    color: var(--text-dim);
  }

  .controls {
    display: flex;
    flex-wrap: wrap;
    gap: 10px;
    align-items: center;
  }

  .segmented {
    display: inline-flex;
    background: var(--bg-chrome);
    border: 1px solid var(--border-subtle);
    border-radius: 8px;
    padding: 3px;
    gap: 2px;
  }

  .segmented button {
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
  }

  .segmented button:hover { color: var(--text-bright); }
  .segmented button.active {
    background: var(--bg-btn-active);
    color: var(--cyan);
    box-shadow: 0 1px 2px rgba(0, 0, 0, 0.18);
  }

  .search-input {
    background: var(--bg-chrome);
    border: 1px solid var(--border-subtle);
    border-radius: 8px;
    color: var(--text-bright);
    padding: 7px 11px;
    font-size: 12px;
    font-family: var(--font-mono);
    min-width: 190px;
    outline: none;
  }
  .search-input:focus { border-color: var(--cyan); }
  .search-input::placeholder { color: var(--text-muted); }

  .terminal-wrap {
    max-width: 1280px;
    margin: 0 auto;
    transition: max-width 0.2s ease;
  }
  .terminal-wrap.w-100 { max-width: 900px; }
  .terminal-wrap.w-120 { max-width: 1120px; }
  .terminal-wrap.w-140 { max-width: 1280px; }

  .terminal {
    background: var(--bg-term);
    border: 1px solid var(--border-subtle);
    border-radius: 12px;
    overflow: hidden;
    box-shadow: var(--shadow-term);
  }

  .term-chrome {
    background: var(--bg-chrome);
    border-bottom: 1px solid var(--border-subtle);
    padding: 10px 16px;
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    font-family: var(--font-mono);
    font-size: 12px;
    color: var(--text-dim);
  }

  .dots {
    display: flex;
    gap: 7px;
    align-items: center;
  }
  .dot { width: 11px; height: 11px; border-radius: 50%; }
  .dot.r { background: #ef4444; opacity: 0.85; }
  .dot.y { background: #eab308; opacity: 0.85; }
  .dot.g { background: #22c55e; opacity: 0.85; }

  .term-body {
    padding: 20px 22px 26px;
    font-family: var(--font-mono);
    font-size: 12.5px;
    line-height: 1.55;
    overflow-x: auto;
  }

  .term-header-line { color: var(--text-bright); margin-bottom: 4px; }
  .term-meta { color: var(--text-dim); margin-bottom: 14px; }
  .term-code { color: var(--cyan); }

  .quick-banner {
    margin: 8px 0 12px;
    padding: 8px 12px;
    border-left: 3px solid var(--yellow);
    background: rgba(251, 191, 36, 0.08);
    color: var(--yellow);
    font-size: 12px;
  }

  .scorecard {
    display: inline-grid;
    grid-template-columns: repeat(4, auto);
    border: 1px solid var(--border-box);
    margin: 4px 0 18px;
    background: var(--bg-scorecard);
  }
  .score-cell {
    padding: 6px 16px;
    border-right: 1px solid var(--border-box);
  }
  .score-cell:last-child { border-right: none; }
  .score-label {
    font-size: 11px;
    color: var(--text-dim);
    text-transform: uppercase;
    letter-spacing: 0.04em;
  }
  .score-val {
    font-size: 13px;
    font-weight: 700;
    color: var(--text-bright);
    margin-top: 1px;
  }

  .sec-heading {
    margin: 20px 0 8px;
    display: flex;
    align-items: baseline;
    gap: 10px;
  }
  .sec-title {
    color: var(--text-bright);
    font-weight: 700;
    font-size: 13.5px;
    text-decoration: underline;
    text-underline-offset: 4px;
    text-decoration-color: var(--border-box);
  }
  .sec-count { color: var(--text-dim); font-size: 12px; }

  .empty-sec {
    color: var(--text-muted);
    font-style: italic;
    padding: 4px 0 8px;
  }

  table.term-table {
    width: 100%;
    border-collapse: collapse;
    border: 1px solid var(--border-box);
    margin-bottom: 8px;
    font-size: 12px;
  }
  table.term-table th {
    text-align: left;
    padding: 7px 10px;
    background: var(--bg-head);
    color: var(--text-bright);
    font-weight: 700;
    border-bottom: 1px solid var(--border-box);
    border-right: 1px solid var(--border-head);
    white-space: nowrap;
  }
  table.term-table th:last-child,
  table.term-table td:last-child { border-right: none; }

  .sort-btn {
    background: transparent;
    border: none;
    color: inherit;
    font: inherit;
    padding: 0;
    cursor: pointer;
    display: inline-flex;
    align-items: center;
    gap: 4px;
  }
  .sort-btn:hover { color: var(--cyan); }
  .sort-btn:focus-visible {
    outline: 2px solid var(--cyan);
    outline-offset: 2px;
    border-radius: 3px;
  }
  th[aria-sort="none"] .sort-ind::after {
    content: "⇅";
    opacity: 0.35;
    font-size: 10px;
  }
  th[aria-sort="ascending"] .sort-ind::after {
    content: "▲";
    color: var(--cyan);
    font-size: 9px;
  }
  th[aria-sort="descending"] .sort-ind::after {
    content: "▼";
    color: var(--cyan);
    font-size: 9px;
  }

  .reset-btn {
    background: var(--bg-chrome);
    color: var(--orange);
    border: 1px solid var(--border-box);
    border-radius: 7px;
    padding: 5px 10px;
    font-size: 12px;
    font-weight: 500;
    cursor: pointer;
    white-space: nowrap;
  }
  .reset-btn:hover {
    background: var(--bg-btn-active);
    color: var(--text-bright);
  }
  .reset-btn:focus-visible {
    outline: 2px solid var(--cyan);
    outline-offset: 2px;
  }

  table.term-table td {
    padding: 7px 10px;
    border-bottom: 1px solid var(--border-cell);
    border-right: 1px solid var(--border-cell);
    vertical-align: top;
  }
  table.term-table tbody tr:hover { background: var(--bg-row-hover); }
  table.term-table tbody tr:last-child td { border-bottom: none; }

  .row-done { opacity: 0.62; }
  .row-done .finding-title { text-decoration: line-through; }

  @keyframes workingBorderPulse {
    0%, 100% {
      border-color: rgba(63, 185, 80, 0.92);
      box-shadow: inset 0 0 0 0.5px rgba(63, 185, 80, 0.35), 0 0 8px rgba(63, 185, 80, 0.18);
    }
    50% {
      border-color: rgba(63, 185, 80, 0.28);
      box-shadow: inset 0 0 0 0px rgba(63, 185, 80, 0.08), 0 0 2px rgba(63, 185, 80, 0.04);
    }
  }
  table.term-table tbody tr.row-working {
    background: rgba(63, 185, 80, 0.06);
  }
  table.term-table tbody tr.row-working td {
    border-top: 1.5px solid rgba(63, 185, 80, 0.85);
    border-bottom: 1.5px solid rgba(63, 185, 80, 0.85);
    animation: workingBorderPulse 1.8s ease-in-out infinite;
  }
  table.term-table tbody tr.row-working td:first-child {
    border-left: 1.5px solid rgba(63, 185, 80, 0.85);
  }
  table.term-table tbody tr.row-working td:last-child {
    border-right: 1.5px solid rgba(63, 185, 80, 0.85);
  }
  @media (prefers-reduced-motion: reduce) {
    table.term-table tbody tr.row-working td {
      animation: none;
    }
  }

  .working-badge {
    display: inline-block;
    margin-left: 6px;
    padding: 0 6px;
    border-radius: 3px;
    font-size: 10.5px;
    font-weight: 700;
    background: rgba(63, 185, 80, 0.16);
    border: 1px solid rgba(63, 185, 80, 0.55);
    color: var(--green);
    letter-spacing: 0.03em;
  }

  .done-badge {
    display: inline-block;
    margin-left: 6px;
    padding: 0 5px;
    border-radius: 3px;
    font-size: 10.5px;
    font-weight: 700;
    background: var(--done-bg);
    color: var(--green);
    text-decoration: none;
  }

  .col-id {
    width: 38px;
    color: var(--text-dim);
    text-align: right;
    white-space: nowrap;
    font-weight: 600;
  }
  .col-sev { width: 48px; white-space: nowrap; }
  .col-cat { width: 98px; white-space: nowrap; }
  .col-loc { width: 230px; color: var(--cyan); word-break: break-word; }

  .sev {
    display: inline-block;
    padding: 0 5px;
    border-radius: 3px;
    font-weight: 700;
    font-size: 11.5px;
  }
  .sev-p0 { color: var(--red); background: var(--p0-bg); }
  .sev-p1 { color: var(--orange); background: var(--p1-bg); }
  .sev-p2 { color: var(--yellow); background: var(--p2-bg); }
  .sev-p3 { color: var(--p3-text); background: var(--p3-bg); }

  .cat-sec { color: var(--red); }
  .cat-bug { color: var(--orange); }
  .cat-perf { color: var(--yellow); }
  .cat-ux { color: var(--purple); }
  .cat-ref { color: var(--blue); }
  .cat-gap { color: var(--orange); }
  .cat-feat { color: var(--green); }
  .cat-other { color: var(--text-main); }

  .finding-title { color: var(--text-bright); font-weight: 600; }
  .finding-sub { color: var(--text-main); margin-top: 3px; }
  .finding-why { color: var(--text-dim); }
  .finding-note { color: var(--green); margin-top: 4px; font-size: 11.5px; }

  .quote-hint {
    margin: 18px 0 0;
    padding-left: 12px;
    border-left: 2px solid var(--border-box);
    color: var(--text-dim);
  }

  pre.raw-md {
    margin: 0;
    white-space: pre-wrap;
    overflow-x: auto;
    color: var(--text-main);
    font-family: var(--font-mono);
    font-size: 12px;
    line-height: 1.5;
  }

  .segmented button:focus-visible,
  .search-input:focus-visible {
    outline: 2px solid var(--cyan);
    outline-offset: 2px;
  }

  .cat-select {
    background: var(--bg-chrome);
    border: 1px solid var(--border-subtle);
    border-radius: 6px;
    padding: 5px 10px;
    color: var(--text-main);
    font-family: var(--font-ui);
    font-size: 12px;
    cursor: pointer;
  }
  .cat-select:focus-visible { outline: 2px solid var(--cyan); outline-offset: 2px; }

  .col-sel { width: 28px; text-align: center; }
  .col-sel input[type="checkbox"] { accent-color: var(--cyan); cursor: pointer; }
  .selection-bar {
    position: sticky;
    bottom: 12px;
    z-index: 20;
    margin-top: 14px;
    padding: 8px 12px;
    background: var(--bg-chrome);
    border: 1px solid var(--cyan);
    border-radius: 6px;
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 8px 12px;
    font-family: var(--font-mono);
    font-size: 12px;
    box-shadow: var(--shadow-bar);
  }
  .selection-bar-actions { display: flex; gap: 6px; flex-shrink: 0; }
  .selection-bar button {
    background: var(--bg-term);
    color: var(--text-main);
    border: 1px solid var(--border-subtle);
    border-radius: 4px;
    padding: 4px 10px;
    font-family: var(--font-ui);
    font-size: 12px;
    cursor: pointer;
  }
  .selection-bar button:hover { border-color: var(--cyan); color: var(--text-bright); }
  .selection-bar button:focus-visible { outline: 2px solid var(--cyan); outline-offset: 2px; }

  .segmented button:disabled,
  .search-input:disabled,
  .cat-select:disabled {
    opacity: 0.4;
    cursor: not-allowed;
  }

  .loc-copy {
    position: relative;
    background: none;
    border: none;
    padding: 0;
    margin: 0;
    color: inherit;
    font: inherit;
    text-align: left;
    cursor: pointer;
    word-break: break-word;
  }
  .loc-copy:hover { color: var(--cyan); text-decoration: underline; }
  .loc-copy:focus-visible { outline: 2px solid var(--cyan); outline-offset: 2px; border-radius: 2px; }
  .loc-copy[data-copy-state]::after {
    content: attr(data-copy-state);
    position: absolute;
    left: 0;
    bottom: 100%;
    margin-bottom: 4px;
    padding: 2px 6px;
    border-radius: 4px;
    background: var(--bg-chrome);
    color: var(--green);
    border: 1px solid var(--border-box);
    font-family: var(--font-ui);
    font-size: 11px;
    font-weight: 600;
    white-space: nowrap;
    pointer-events: none;
    z-index: 10;
    box-shadow: var(--shadow-bar);
  }
  .loc-copy[data-copy-state="Copy failed"]::after { color: var(--red); }

  .sr-only {
    position: absolute;
    width: 1px;
    height: 1px;
    padding: 0;
    margin: -1px;
    overflow: hidden;
    clip: rect(0, 0, 0, 0);
    white-space: nowrap;
    border: 0;
  }

  .diff-badge {
    display: inline-block;
    padding: 0 5px;
    border-radius: 3px;
    font-size: 10px;
    font-weight: 700;
    margin-left: 4px;
    vertical-align: middle;
  }
  .diff-new { background: rgba(96, 165, 250, 0.18); color: var(--blue); border: 1px solid rgba(96, 165, 250, 0.4); }
  .diff-persisting { background: rgba(251, 191, 36, 0.14); color: var(--yellow); border: 1px solid rgba(251, 191, 36, 0.35); }
  .diff-resolved { background: rgba(110, 231, 183, 0.16); color: var(--green); border: 1px solid rgba(110, 231, 183, 0.35); }

  .resolved-since {
    margin-top: 20px;
    border: 1px solid var(--border-box);
    border-radius: 6px;
    background: var(--bg-scorecard);
    padding: 10px 14px;
  }
  .resolved-since summary {
    cursor: pointer;
    color: var(--green);
    font-weight: 600;
    user-select: none;
  }
  .resolved-since[open] summary { margin-bottom: 10px; }
  .resolved-since summary:focus-visible {
    outline: 2px solid var(--cyan);
    outline-offset: 2px;
    border-radius: 3px;
  }
  table.resolved-table {
    width: 100%;
    border-collapse: collapse;
    border: 1px solid var(--border-box);
    font-size: 12px;
    line-height: 1.45;
  }
  table.resolved-table th {
    text-align: left;
    padding: 6px 8px;
    background: var(--bg-head);
    color: var(--text-dim);
    font-weight: 600;
    border-bottom: 1px solid var(--border-head);
    border-right: 1px solid var(--border-cell);
    white-space: nowrap;
  }
  table.resolved-table th:last-child,
  table.resolved-table td:last-child { border-right: none; }
  table.resolved-table td {
    padding: 6px 8px;
    border-bottom: 1px solid var(--border-cell);
    border-right: 1px solid var(--border-cell);
    vertical-align: top;
  }
  table.resolved-table tbody tr:last-child td { border-bottom: none; }

  .hidden { display: none !important; }

  @media (max-width: 900px) {
    body { padding: 14px 12px 32px; }
    .scorecard {
      display: grid;
      grid-template-columns: repeat(2, minmax(0, 1fr));
    }
    .score-cell {
      border-bottom: 1px solid var(--border-box);
    }
    .score-cell:nth-child(2n) { border-right: none; }
    .score-cell:nth-last-child(-n+2) { border-bottom: none; }
    .col-cat,
    .col-loc { width: auto; }
    .search-input { min-width: 140px; flex: 1 1 160px; }
  }

  @media (max-width: 600px) {
    .scorecard { grid-template-columns: 1fr; }
    .score-cell {
      border-right: none;
      border-bottom: 1px solid var(--border-box);
    }
    .score-cell:last-child { border-bottom: none; }
    .term-body { padding: 14px 12px 18px; }
    .col-id,
    .col-sev,
    .col-cat,
    .col-loc { width: auto; }
  }

  @media print {
    :root {
      color-scheme: light;
      --bg-page: #ffffff;
      --bg-term: #ffffff;
      --bg-chrome: #f8fafc;
      --bg-btn-active: #ffffff;
      --bg-head: #f1f5f9;
      --bg-scorecard: #f8fafc;
      --bg-row-hover: transparent;
      --border-subtle: #cbd5e1;
      --border-box: #cbd5e1;
      --border-head: #cbd5e1;
      --border-cell: #e2e8f0;
      --text-main: #1e293b;
      --text-bright: #0f172a;
      --text-dim: #475569;
      --text-muted: #64748b;
      --cyan: #0369a1;
      --green: #047857;
      --yellow: #b45309;
      --orange: #c2410c;
      --red: #b91c1c;
      --purple: #7e22ce;
      --blue: #1d4ed8;
      --p0-bg: rgba(185, 28, 28, 0.12);
      --p1-bg: rgba(194, 65, 12, 0.12);
      --p2-bg: rgba(180, 83, 9, 0.12);
      --p3-bg: rgba(100, 116, 139, 0.14);
      --p3-text: #475569;
      --done-bg: rgba(4, 120, 87, 0.12);
      --shadow-term: none;
      --shadow-bar: none;
    }
    body {
      padding: 0;
      background: #ffffff;
    }
    .controls,
    .term-chrome .dots,
    .col-sel,
    #selectionBar,
    .quote-hint,
    .sort-ind {
      display: none !important;
    }
    .terminal {
      overflow: visible;
      box-shadow: none;
      border: none;
    }
    .term-body {
      overflow: visible;
    }
    tr {
      break-inside: avoid;
      page-break-inside: avoid;
    }
  }
"""


REPORT_JS = """\
  const views = ["compact", "detailed", "raw"];
  const viewLabels = {
    compact: "Compact 5-col Table",
    detailed: "Detailed 6-col Table",
    raw: "Markdown Source"
  };
  let activeView = "compact";
  let activeSev = "ALL";
  let activeStatus = "ALL";
  let activeSec = "ALL";
  let activeCat = "ALL";
  let activeDiff = "ALL";
  let searchTerm = "";

  const chromeMeta = document.getElementById("chromeMeta");
  const termWrap = document.getElementById("termWrap");
  const noMatchesState = document.getElementById("noMatchesState");
  const resetFiltersBtn = document.getElementById("resetFiltersBtn");
  const searchBox = document.getElementById("searchBox");
  const catFilter = document.getElementById("catFilter");
  const viewContainers = {
    compact: document.getElementById("view-compact"),
    detailed: document.getElementById("view-detailed"),
    raw: document.getElementById("view-raw")
  };
  const viewRows = {
    compact: Array.from(viewContainers.compact.querySelectorAll(".finding-row")),
    detailed: Array.from(viewContainers.detailed.querySelectorAll(".finding-row"))
  };
  function collectSections(container) {
    return Array.from(container.querySelectorAll(".sec-heading[data-section]")).map(h => {
      const sec = h.dataset.section;
      const tbl = container.querySelector(`table[data-section-table="${sec}"]`);
      const rows = tbl ? Array.from(tbl.querySelectorAll(".finding-row")) : [];
      return {
        heading: h,
        table: tbl,
        rows,
        selectAll: tbl ? tbl.querySelector(".sec-select-all") : null,
        rowChecks: rows.map(r => ({ row: r, cb: r.querySelector(".row-select") })).filter(x => x.cb),
        emptyEl: container.querySelector(`[data-section-empty="${sec}"]`),
        countEl: h.querySelector(".sec-count")
      };
    });
  }
  const viewSections = {
    compact: collectSections(viewContainers.compact),
    detailed: collectSections(viewContainers.detailed)
  };

  function applyFilters() {
    if (activeView === "raw") {
      noMatchesState.classList.add("hidden");
      if (resetFiltersBtn) resetFiltersBtn.classList.add("hidden");
      chromeMeta.textContent = `__TOTAL_FINDINGS__ findings · ${viewLabels[activeView]}`;
      return;
    }
    const q = searchTerm.trim().toLowerCase();
    const filtering = activeSev !== "ALL" || activeStatus !== "ALL" || activeSec !== "ALL" || activeCat !== "ALL" || activeDiff !== "ALL" || q.length > 0;
    if (resetFiltersBtn) resetFiltersBtn.classList.toggle("hidden", !filtering);
    let visibleCount = 0;
    const rows = viewRows[activeView] || [];
    rows.forEach(row => {
      const sevMatch = activeSev === "ALL" || row.dataset.sev === activeSev;
      const statusMatch =
        activeStatus === "ALL" ||
        (activeStatus === "DONE" && row.dataset.done === "1") ||
        (activeStatus === "OPEN" && row.dataset.done === "0");
      const secMatch = activeSec === "ALL" || row.dataset.sec === activeSec;
      const catMatch = activeCat === "ALL" || row.dataset.cat === activeCat;
      const diffMatch = activeDiff === "ALL" || row.dataset.diff === activeDiff;
      const textMatch = !q || (row.dataset.search || "").includes(q);
      const show = sevMatch && statusMatch && secMatch && catMatch && diffMatch && textMatch;
      row.classList.toggle("hidden", !show);
      if (show) visibleCount++;
    });
    (viewSections[activeView] || []).forEach(secObj => {
      if (secObj.table) {
        let secVis = 0;
        secObj.rows.forEach(r => { if (!r.classList.contains("hidden")) secVis++; });
        const hideSec = filtering && secVis === 0;
        secObj.heading.classList.toggle("hidden", hideSec);
        secObj.table.classList.toggle("hidden", hideSec);
        if (secObj.countEl) {
          secObj.countEl.textContent = filtering ? `(${secVis}/${secObj.rows.length} matching)` : (secObj.countEl.dataset.baseLabel || "");
        }
      } else if (secObj.emptyEl) {
        secObj.heading.classList.toggle("hidden", filtering);
        secObj.emptyEl.classList.toggle("hidden", filtering);
      }
    });
    noMatchesState.classList.toggle("hidden", !(filtering && visibleCount === 0));
    const shown = filtering ? `${visibleCount}/__TOTAL_FINDINGS__ shown` : `__TOTAL_FINDINGS__ findings`;
    chromeMeta.textContent = `${shown} · ${viewLabels[activeView]}`;
    syncSelectionUI();
  }

  const tableOnlyControls = [
    searchBox,
    catFilter,
    resetFiltersBtn,
    ...document.querySelectorAll("[data-sev-filter], [data-status-filter], [data-sec-filter], [data-diff-filter]")
  ];
  const viewButtons = Array.from(document.querySelectorAll("[data-view]"));
  function setActiveView(viewName, focusTab = false) {
    activeView = viewName;
    const isRaw = activeView === "raw";
    tableOnlyControls.forEach(el => { if (el) el.disabled = isRaw; });
    viewButtons.forEach(b => {
      const isAct = b.dataset.view === activeView;
      b.classList.toggle("active", isAct);
      b.setAttribute("aria-selected", String(isAct));
      b.tabIndex = isAct ? 0 : -1;
      if (isAct && focusTab) b.focus();
    });
    views.forEach(v => viewContainers[v].classList.toggle("hidden", v !== activeView));
    applyFilters();
  }
  viewButtons.forEach((btn, idx) => {
    btn.addEventListener("click", () => setActiveView(btn.dataset.view));
    btn.addEventListener("keydown", e => {
      if (e.key === "ArrowRight") {
        e.preventDefault();
        setActiveView(viewButtons[(idx + 1) % viewButtons.length].dataset.view, true);
      } else if (e.key === "ArrowLeft") {
        e.preventDefault();
        setActiveView(viewButtons[(idx - 1 + viewButtons.length) % viewButtons.length].dataset.view, true);
      } else if (e.key === "Home") {
        e.preventDefault();
        setActiveView(viewButtons[0].dataset.view, true);
      } else if (e.key === "End") {
        e.preventDefault();
        setActiveView(viewButtons[viewButtons.length - 1].dataset.view, true);
      }
    });
  });

  function bindButtonGroup(selector, onSelect) {
    const btns = Array.from(document.querySelectorAll(selector));
    btns.forEach(btn => {
      btn.addEventListener("click", () => {
        btns.forEach(b => {
          const isAct = b === btn;
          b.classList.toggle("active", isAct);
          b.setAttribute("aria-pressed", String(isAct));
        });
        onSelect(btn);
      });
    });
    return btns;
  }

  const sevButtons = bindButtonGroup("[data-sev-filter]", btn => { activeSev = btn.dataset.sevFilter; applyFilters(); });
  const statusButtons = bindButtonGroup("[data-status-filter]", btn => { activeStatus = btn.dataset.statusFilter; applyFilters(); });
  const secButtons = bindButtonGroup("[data-sec-filter]", btn => { activeSec = btn.dataset.secFilter; applyFilters(); });
  const diffButtons = bindButtonGroup("[data-diff-filter]", btn => { activeDiff = btn.dataset.diffFilter; applyFilters(); });

  catFilter.addEventListener("change", e => {
    activeCat = e.target.value;
    applyFilters();
  });

  function resetButtonGroup(btns, attr, defaultVal) {
    btns.forEach(b => {
      const isAct = b.dataset[attr] === defaultVal;
      b.classList.toggle("active", isAct);
      b.setAttribute("aria-pressed", String(isAct));
    });
  }

  if (resetFiltersBtn) {
    resetFiltersBtn.addEventListener("click", () => {
      activeSev = "ALL";
      activeStatus = "ALL";
      activeSec = "ALL";
      activeCat = "ALL";
      activeDiff = "ALL";
      searchTerm = "";
      if (searchBox) searchBox.value = "";
      if (catFilter) catFilter.value = "ALL";
      resetButtonGroup(sevButtons, "sevFilter", "ALL");
      resetButtonGroup(statusButtons, "statusFilter", "ALL");
      resetButtonGroup(secButtons, "secFilter", "ALL");
      resetButtonGroup(diffButtons, "diffFilter", "ALL");
      applyFilters();
      announce("Filters reset");
    });
  }

  const sevRank = { P0: 0, P1: 1, P2: 2, P3: 3 };
  document.addEventListener("click", e => {
    const sortBtn = e.target.closest ? e.target.closest(".sort-btn") : null;
    if (!sortBtn) return;
    const th = sortBtn.closest("th");
    const tbl = sortBtn.closest("table.term-table");
    if (!th || !tbl) return;
    const tbody = tbl.tBodies[0];
    if (!tbody) return;
    const key = sortBtn.dataset.sortKey;
    const nextDir = th.getAttribute("aria-sort") === "ascending" ? "descending" : "ascending";
    tbl.querySelectorAll("thead th[aria-sort]").forEach(h => {
      h.setAttribute("aria-sort", h === th ? nextDir : "none");
    });
    const mult = nextDir === "descending" ? -1 : 1;
    const rows = Array.from(tbody.querySelectorAll("tr.finding-row"));
    rows.sort((a, b) => {
      let cmp = 0;
      if (key === "id") {
        cmp = Number(a.dataset.num) - Number(b.dataset.num);
      } else if (key === "sev") {
        cmp = (sevRank[a.dataset.sev] ?? 99) - (sevRank[b.dataset.sev] ?? 99);
      } else if (key === "cat") {
        cmp = (a.dataset.cat || "").localeCompare(b.dataset.cat || "", undefined, { sensitivity: "base" });
      } else if (key === "loc") {
        cmp = (a.dataset.loc || "").localeCompare(b.dataset.loc || "", undefined, { sensitivity: "base" });
      }
      if (cmp !== 0) return cmp * mult;
      return Number(a.dataset.origIdx) - Number(b.dataset.origIdx);
    });
    const frag = document.createDocumentFragment();
    rows.forEach(r => frag.appendChild(r));
    tbody.appendChild(frag);
    announce(`Sorted by ${sortBtn.textContent.trim()} ${nextDir}`);
  });

  bindButtonGroup("[data-width]", btn => {
    termWrap.classList.remove("w-100", "w-120", "w-140");
    termWrap.classList.add(btn.dataset.width);
  });

  const themeButtons = Array.from(document.querySelectorAll("[data-theme-toggle]"));
  function applyTheme(theme) {
    const next = theme === "light" ? "light" : "dark";
    document.documentElement.dataset.theme = next;
    themeButtons.forEach(b => {
      const isAct = b.dataset.themeToggle === next;
      b.classList.toggle("active", isAct);
      b.setAttribute("aria-pressed", String(isAct));
    });
    try { localStorage.setItem("atlas-audit-theme", next); } catch (_) {}
  }
  themeButtons.forEach(btn => {
    btn.addEventListener("click", () => applyTheme(btn.dataset.themeToggle));
  });
  try {
    const savedTheme = localStorage.getItem("atlas-audit-theme");
    if (savedTheme === "light" || savedTheme === "dark") applyTheme(savedTheme);
  } catch (_) {}

  searchBox.addEventListener("input", e => {
    searchTerm = e.target.value;
    applyFilters();
  });

  const selectedIds = new Set();
  const selectionBar = document.getElementById("selectionBar");
  const selectionSummary = document.getElementById("selectionSummary");
  const copySelectedBtn = document.getElementById("copySelectedBtn");
  const srAnnouncer = document.getElementById("srAnnouncer");

  function announce(msg) {
    if (!srAnnouncer) return;
    srAnnouncer.textContent = "";
    srAnnouncer.textContent = msg;
  }

  function syncSelectionUI() {
    const sorted = Array.from(selectedIds).sort((a, b) => a - b);
    (viewSections[activeView] || []).forEach(secObj => {
      if (!secObj.table) return;
      let visibleCount = 0;
      let checkedCount = 0;
      secObj.rowChecks.forEach(({ row, cb }) => {
        const isChecked = selectedIds.has(Number(cb.dataset.itemNum));
        cb.checked = isChecked;
        if (!row.classList.contains("hidden")) {
          visibleCount++;
          if (isChecked) checkedCount++;
        }
      });
      if (secObj.selectAll) {
        secObj.selectAll.checked = visibleCount > 0 && checkedCount === visibleCount;
        secObj.selectAll.indeterminate = checkedCount > 0 && checkedCount < visibleCount;
      }
    });
    selectionBar.classList.toggle("hidden", sorted.length === 0);
    selectionSummary.textContent = `${sorted.length} selected: ${sorted.join(" ")}`;
  }

  document.addEventListener("change", e => {
    const t = e.target;
    if (t.classList && t.classList.contains("row-select")) {
      const id = Number(t.dataset.itemNum);
      if (t.checked) selectedIds.add(id); else selectedIds.delete(id);
      syncSelectionUI();
      announce(`${selectedIds.size} findings selected`);
    } else if (t.classList && t.classList.contains("sec-select-all")) {
      const tbl = t.closest("table");
      if (tbl) {
        tbl.querySelectorAll("tbody tr:not(.hidden) .row-select").forEach(cb => {
          const id = Number(cb.dataset.itemNum);
          if (t.checked) selectedIds.add(id); else selectedIds.delete(id);
        });
        syncSelectionUI();
        announce(`${selectedIds.size} findings selected`);
      }
    }
  });

  function copyTextFallback(text) {
    const ta = document.createElement("textarea");
    try {
      ta.value = text;
      ta.setAttribute("readonly", "");
      ta.style.position = "fixed";
      ta.style.top = "-9999px";
      ta.style.left = "-9999px";
      document.body.appendChild(ta);
      ta.select();
      return Boolean(document.execCommand("copy"));
    } catch (_err) {
      return false;
    } finally {
      if (ta.parentNode) ta.parentNode.removeChild(ta);
    }
  }

  function copyText(text) {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      return navigator.clipboard.writeText(text).then(() => true).catch(() => copyTextFallback(text));
    }
    return Promise.resolve(copyTextFallback(text));
  }

  copySelectedBtn.addEventListener("click", () => {
    const text = Array.from(selectedIds).sort((a, b) => a - b).join(" ");
    if (!text) return;
    copyText(text).then(ok => {
      copySelectedBtn.textContent = ok ? "Copied!" : "Copy failed";
      announce(ok ? `Copied selected IDs: ${text}` : "Copy failed");
      setTimeout(() => { copySelectedBtn.textContent = "Copy IDs"; }, 1400);
    });
  });

  document.getElementById("clearSelectedBtn").addEventListener("click", () => {
    selectedIds.clear();
    syncSelectionUI();
    announce("Selection cleared");
  });

  document.addEventListener("click", e => {
    const btn = e.target.closest ? e.target.closest(".loc-copy") : null;
    if (!btn) return;
    const loc = btn.dataset.copyLoc;
    if (!loc) return;
    copyText(loc).then(ok => {
      const msg = ok ? "Copied!" : "Copy failed";
      btn.dataset.copyState = msg;
      announce(ok ? `Copied location ${loc}` : "Copy failed");
      setTimeout(() => { delete btn.dataset.copyState; }, 1200);
    });
  });

  // Live auto-refresh when the audit report is updated on disk (works over both http:// and file://)
  (function initLiveRefresh() {
    const initialHash = "__RENDER_HASH__";
    const liveJsName = "__LIVE_JS_NAME__";
    const scrollKey = "audit_scroll_" + location.pathname;
    const uiStateKey = "audit_ui_state_" + location.pathname;
    try {
      const savedY = Number(sessionStorage.getItem(scrollKey) || "0");
      if (savedY > 0) {
        sessionStorage.removeItem(scrollKey);
        requestAnimationFrame(() => window.scrollTo(0, savedY));
      }
      const rawUi = sessionStorage.getItem(uiStateKey);
      if (rawUi) {
        sessionStorage.removeItem(uiStateKey);
        const st = JSON.parse(rawUi);
        if (st && typeof st.q === "string") {
          const si = document.getElementById("search");
          if (si) { si.value = st.q; si.dispatchEvent(new Event("input")); }
        }
        if (st && Array.isArray(st.sel)) {
          st.sel.forEach((num) => {
            const cb = document.querySelector(`.item-select[data-num="${num}"]`);
            if (cb && !cb.checked) { cb.checked = true; cb.dispatchEvent(new Event("change")); }
          });
        }
      }
    } catch (_) {}

    if (!initialHash) return;
    let reloading = false;
    function triggerReload() {
      if (reloading) return;
      reloading = true;
      try {
        sessionStorage.setItem(scrollKey, String(window.scrollY || 0));
        const si = document.getElementById("search");
        const sel = [...document.querySelectorAll(".item-select:checked")].map((c) => c.dataset.num).filter(Boolean);
        sessionStorage.setItem(uiStateKey, JSON.stringify({ q: si ? si.value : "", sel }));
      } catch (_) {}
      location.reload();
    }

    let httpInFlight = false;
    let unchangedTicks = 0;
    async function pollHttp() {
      if (httpInFlight) return;
      httpInFlight = true;
      try {
        const res = await fetch(location.href, { cache: "no-store" });
        if (!res.ok) return;
        const txt = await res.text();
        const m = txt.match(/<meta\\s+name="audit-render-hash"\\s+content="([^"]+)"/i);
        if (m && m[1] && m[1] !== initialHash) { triggerReload(); return; }
        unchangedTicks += 1;
      } catch (_) {
        unchangedTicks += 1;
      } finally {
        httpInFlight = false;
      }
    }

    function pollFile() {
      if (!liveJsName) return;
      const s = document.createElement("script");
      s.src = encodeURIComponent(liveJsName) + "?t=" + Date.now();
      s.async = true;
      s.onload = () => {
        s.remove();
        if (window.__auditLiveHash && window.__auditLiveHash !== initialHash) {
          triggerReload();
        }
      };
      s.onerror = () => { s.remove(); };
      document.head.appendChild(s);
    }

    const isHttp = location.protocol === "http:" || location.protocol === "https:";
    const isFile = location.protocol === "file:";
    if (isHttp || (isFile && liveJsName)) {
      const schedule = () => {
        const delay = isHttp ? (unchangedTicks >= 30 ? 15000 : unchangedTicks >= 10 ? 5000 : 2000) : 1500;
        setTimeout(() => {
          if (!document.hidden && !reloading) {
            if (isHttp) pollHttp();
            else pollFile();
          }
          if (!reloading) schedule();
        }, delay);
      };
      document.addEventListener("visibilitychange", () => {
        if (!document.hidden) unchangedTicks = 0;
      });
      schedule();
    }
  })();
"""


def render_html(report: AuditReport, raw_markdown: str = "", *, live_js_name: str = "") -> str:
    all_items = [item for sec in SECTION_NAMES for item in report.sections[sec]]
    total = len(all_items)
    done_n = sum(1 for i in all_items if i.done)
    open_n = total - done_n
    p_counts = {lvl: sum(1 for i in all_items if i.sev == lvl) for lvl in ("P0", "P1", "P2", "P3")}
    bugs_n = len(report.sections["Bugs"])
    ref_n = len(report.sections["Refactoring"])
    feat_n = len(report.sections["Features"])
    gaps_n = sum(1 for i in report.sections["Features"] if i.category.lower() == "gap")
    pure_feat_n = feat_n - gaps_n
    total_progress = (
        f'{total} findings <span style="color:var(--green);font-weight:500;">({done_n} done · {open_n} open)</span>'
        if done_n
        else f"{total} findings"
    )

    categories = sorted({i.category for i in all_items if i.category})
    cat_options = ['<option value="ALL">All categories</option>'] + [
        f'<option value="{html.escape(c)}">{html.escape(c)}</option>' for c in categories
    ]
    cat_options_html = "".join(cat_options)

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

    diff_filter_html = (
        '    <div class="segmented" role="group" aria-label="Diff filter">\n'
        '      <button type="button" class="active" aria-pressed="true" data-diff-filter="ALL">All</button>\n'
        '      <button type="button" aria-pressed="false" data-diff-filter="NEW">New</button>\n'
        '      <button type="button" aria-pressed="false" data-diff-filter="PERSISTING">Persisting</button>\n'
        '      <button type="button" aria-pressed="false" data-diff-filter="RESOLVED">Resolved</button>\n'
        "    </div>\n"
        if report.compare_summary
        else ""
    )

    resolved_since_html = _render_resolved_since(report.compare_resolved_items)

    meta_parts = []
    if report.focus:
        meta_parts.append(f'Focus: <span class="term-code">{html.escape(report.focus)}</span>')
    if report.security_detail:
        meta_parts.append(
            f'Security: <span class="term-code">{html.escape(report.security_detail)}</span>'
        )
    if report.compare_summary:
        meta_parts.append(
            f'Diff: <span class="term-code">{html.escape(report.compare_summary)}</span>'
        )
    meta_html = " · ".join(meta_parts) if meta_parts else "Full codebase audit"

    source_display = report.source_path or "docs/audits/audit.md"
    codebase_name = _infer_codebase_name(report.source_path)
    display_title = report.title
    if codebase_name and codebase_name.lower() not in display_title.lower():
        display_title = f"{codebase_name} — {display_title}"
    title_esc = html.escape(display_title)

    render_hash = hashlib.sha256((raw_markdown or "").encode("utf-8")).hexdigest()[:16]
    validated_live_js = live_js_name if re.fullmatch(r"[A-Za-z0-9._-]+\.live\.js", live_js_name or "") else ""
    safe_live_js_literal = (
        json.dumps(validated_live_js)[1:-1]
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
    )
    script_js = (
        REPORT_JS.replace("__TOTAL_FINDINGS__", str(total))
        .replace("__RENDER_HASH__", render_hash)
        .replace("__LIVE_JS_NAME__", safe_live_js_literal)
    )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<meta name="audit-render-hash" content="{render_hash}" />
<title>{title_esc}</title>
<style>
{REPORT_CSS}</style>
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
      <button type="button" class="active" aria-pressed="true" data-sev-filter="ALL">All</button>
      <button type="button" aria-pressed="false" data-sev-filter="P0">P0</button>
      <button type="button" aria-pressed="false" data-sev-filter="P1">P1</button>
      <button type="button" aria-pressed="false" data-sev-filter="P2">P2</button>
      <button type="button" aria-pressed="false" data-sev-filter="P3">P3</button>
    </div>

    <div class="segmented" role="group" aria-label="Status filter">
      <button type="button" class="active" aria-pressed="true" data-status-filter="ALL">All</button>
      <button type="button" aria-pressed="false" data-status-filter="OPEN">Open</button>
      <button type="button" aria-pressed="false" data-status-filter="DONE">Done</button>
    </div>

    <div class="segmented" role="group" aria-label="Section filter">
      <button type="button" class="active" aria-pressed="true" data-sec-filter="ALL">All</button>
      <button type="button" aria-pressed="false" data-sec-filter="Bugs">Bugs</button>
      <button type="button" aria-pressed="false" data-sec-filter="Refactoring">Refactor</button>
      <button type="button" aria-pressed="false" data-sec-filter="Features">Features</button>
    </div>

    <select class="cat-select" id="catFilter" aria-label="Category filter">{cat_options_html}</select>
{diff_filter_html}    <button type="button" class="reset-btn hidden" id="resetFiltersBtn">Reset filters</button>
    <div class="segmented" role="tablist" aria-label="Layout view">
      <button type="button" role="tab" id="tab-compact" aria-selected="true" aria-controls="view-compact" tabindex="0" class="active" data-view="compact">Compact</button>
      <button type="button" role="tab" id="tab-detailed" aria-selected="false" aria-controls="view-detailed" tabindex="-1" data-view="detailed">Detailed</button>
      <button type="button" role="tab" id="tab-raw" aria-selected="false" aria-controls="view-raw" tabindex="-1" data-view="raw">Markdown</button>
    </div>

    <div class="segmented" role="group" aria-label="Terminal width">
      <button type="button" aria-pressed="false" data-width="w-100">100</button>
      <button type="button" aria-pressed="false" data-width="w-120">120</button>
      <button type="button" class="active" aria-pressed="true" data-width="w-140">140</button>
    </div>

    <div class="segmented" role="group" aria-label="Color theme">
      <button type="button" class="active" aria-pressed="true" data-theme-toggle="dark">Dark</button>
      <button type="button" aria-pressed="false" data-theme-toggle="light">Light</button>
    </div>
  </div>
</div>

<div id="srAnnouncer" class="sr-only" aria-live="polite" aria-atomic="true"></div>

<div class="terminal-wrap w-140" id="termWrap">
  <div class="terminal">
    <div class="term-chrome">
      <div class="dots">
        <span class="dot r"></span>
        <span class="dot y"></span>
        <span class="dot g"></span>
        <span style="margin-left: 8px;">/atlas/audit — {title_esc}</span>
      </div>
      <span id="chromeMeta" aria-live="polite">{total} findings · Compact 5-col Table</span>
    </div>

    <div class="term-body">
      <div class="term-header-line">📄 Source: <span class="term-code">{html.escape(source_display)}</span></div>
      <div class="term-meta">{meta_html}</div>
      {quick_html}

      <div class="scorecard">
        <div class="score-cell">
          <div class="score-label">Total</div>
          <div class="score-val">{total_progress}</div>
        </div>
        <div class="score-cell">
          <div class="score-label">By Priority</div>
          <div class="score-val"><span style="color:var(--red)">{p_counts['P0']} P0</span> · <span style="color:var(--orange)">{p_counts['P1']} P1</span> · <span style="color:var(--yellow)">{p_counts['P2']} P2</span> · <span style="color:var(--p3-text)">{p_counts['P3']} P3</span></div>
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

      <div id="view-compact" role="tabpanel" aria-labelledby="tab-compact">
        {compact_sections}
      </div>

      <div id="view-detailed" role="tabpanel" aria-labelledby="tab-detailed" class="hidden">
        {detailed_sections}
      </div>

      <div id="view-raw" role="tabpanel" aria-labelledby="tab-raw" tabindex="0" class="hidden">
        <pre class="raw-md">{html.escape(raw_markdown)}</pre>
      </div>

      <div class="empty-sec hidden" id="noMatchesState">No matching findings.</div>

      {resolved_since_html}

      <div class="quote-hint">
        Reply in the terminal with group selections, specific item numbers (e.g. <span class="term-code">1 3 5</span>), or <span class="term-code">none</span> to close without acting.
      </div>
    </div>
  </div><!-- .terminal -->

  <div class="selection-bar hidden" id="selectionBar">
    <span id="selectionSummary">0 selected</span>
    <div class="selection-bar-actions">
      <button type="button" id="copySelectedBtn">Copy IDs</button>
      <button type="button" id="clearSelectedBtn">Clear</button>
    </div>
  </div>
</div>

<script>
{script_js}</script>
</body>
</html>
"""


def open_in_browser(html_path: Path) -> bool:
    """Launch html_path in the default browser without blocking the CLI."""
    resolved = html_path.resolve()
    system = platform.system()
    try:
        if system == "Darwin":
            open_bin = shutil.which("open")
            if open_bin:
                subprocess.Popen(
                    [open_bin, str(resolved)],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
                return True
        if system == "Linux":
            if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
                return False
            xdg_bin = shutil.which("xdg-open")
            if xdg_bin:
                subprocess.Popen(
                    [xdg_bin, str(resolved)],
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


def _write_html_safely(out_path: Path, content: str) -> str | None:
    """Write HTML to out_path while refusing symlinks and out-of-cwd relative traversal.

    Returns None on success or an error message string on failure.
    """
    base_dir = Path.cwd().resolve()
    if out_path.is_symlink():
        return f"refusing to write through symlink: {out_path}"

    if not out_path.is_absolute():
        if any(p.is_symlink() for p in out_path.parents if p != Path(".")):
            return f"refusing to write through symlinked parent: {out_path}"
        if not (Path.cwd() / out_path.parent).resolve().is_relative_to(base_dir):
            return f"refusing to write outside working directory: {out_path}"
    else:
        for anchor in (Path.cwd(), base_dir):
            try:
                rel_parent = out_path.parent.relative_to(anchor)
            except ValueError:
                continue
            cur = anchor
            for part in rel_parent.parts:
                cur = cur / part
                if cur.is_symlink():
                    return f"refusing to write through symlinked parent: {out_path}"
            break
        else:
            # Absolute path outside cwd: walk all parent components, skipping
            # standard macOS root compatibility symlinks (/var, /tmp, /etc).
            os_root_symlinks = {Path("/var"), Path("/tmp"), Path("/etc")}
            cur = Path(out_path.anchor)
            for part in out_path.parent.parts[1:]:
                cur = cur / part
                if cur in os_root_symlinks:
                    continue
                if cur.is_symlink():
                    return f"refusing to write through symlinked parent: {out_path}"

    try:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(out_path, flags, 0o644)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
    except OSError as exc:
        return f"failed to write {out_path}: {exc}"
    return None


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Render an Atlas audit markdown file to HTML.")
    parser.add_argument("input_md", help="Path to docs/audits/audit-YYYY-MM-DD.md")
    parser.add_argument("--out", help="Output HTML path (defaults to sibling .html)")
    parser.add_argument(
        "--open",
        action="store_true",
        help="Launch the generated HTML report in the system default browser",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Exit non-zero if any checklist line fails to match the expected item format",
    )
    parser.add_argument(
        "--compare",
        help="Path to an earlier audit markdown file to badge items as NEW, PERSISTING, or RESOLVED",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Serialize the parsed audit report as formatted JSON to stdout without writing HTML",
    )
    parser.add_argument(
        "--open-only",
        action="store_true",
        help="With --json, emit only open (not done) findings and update counts accordingly",
    )
    args = parser.parse_args(argv)

    if args.open_only and not args.json:
        print("render_audit_html.py: --open-only requires --json", file=sys.stderr)
        return 1

    in_path = Path(args.input_md)
    if not in_path.is_file():
        print(f"render_audit_html.py: input file not found: {in_path}", file=sys.stderr)
        return 1

    out_path = Path(args.out) if args.out else in_path.with_suffix(".html")
    if not args.json and out_path.resolve() == in_path.resolve():
        print(
            f"render_audit_html.py: refusing to overwrite input file in place ({in_path}); pass --out",
            file=sys.stderr,
        )
        return 1
    try:
        md_text = in_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        print(f"render_audit_html.py: failed to read {in_path}: {exc}", file=sys.stderr)
        return 1
    report = parse_audit_markdown(md_text, source_path=str(in_path))
    prev_report: AuditReport | None = None
    prev_path: Path | None = None
    if args.compare:
        prev_path = Path(args.compare)
        if not prev_path.is_file():
            print(f"render_audit_html.py: compare file not found: {prev_path}", file=sys.stderr)
            return 1
        try:
            prev_text = prev_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            print(f"render_audit_html.py: failed to read {prev_path}: {exc}", file=sys.stderr)
            return 1
        prev_report = parse_audit_markdown(prev_text, source_path=str(prev_path))
        apply_comparison(report, prev_report, prev_label=prev_path.name)
    has_skipped = False
    if report.skipped_items:
        has_skipped = True
        lines_str = ", ".join(str(ln) for ln, _ in report.skipped_items)
        print(
            f"render_audit_html.py: warning: {len(report.skipped_items)} checklist item(s) did not match expected format (line(s): {lines_str})",
            file=sys.stderr,
        )
    if prev_report is not None and prev_report.skipped_items:
        has_skipped = True
        prev_lines = ", ".join(str(ln) for ln, _ in prev_report.skipped_items)
        print(
            f"render_audit_html.py: warning: {len(prev_report.skipped_items)} checklist item(s) in compare file {prev_path} did not match expected format (line(s): {prev_lines})",
            file=sys.stderr,
        )
    if has_skipped and args.strict:
        return 1
    if args.json:
        print(json.dumps(report_to_dict(report, open_only=args.open_only), indent=2, ensure_ascii=False))
        return 0
    live_js_path = out_path.with_suffix(".live.js")
    render_hash = hashlib.sha256((md_text or "").encode("utf-8")).hexdigest()[:16]
    live_name_ok = bool(re.fullmatch(r"[A-Za-z0-9._-]+\.live\.js", live_js_path.name))
    live_err = None if not live_name_ok else _write_html_safely(live_js_path, f'window.__auditLiveHash = "{render_hash}";\n')
    safe_live_js_name = live_js_path.name if (live_name_ok and not live_err) else ""
    err = _write_html_safely(
        out_path,
        render_html(report, raw_markdown=md_text, live_js_name=safe_live_js_name),
    )
    if err:
        print(f"render_audit_html.py: {err}", file=sys.stderr)
        return 1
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
