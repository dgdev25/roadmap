#!/usr/bin/env python3
"""Render an Atlas /audit markdown document into a standalone HTML report.

Usage:
    python3 render_audit_html.py <audit-md-path> [--out <html-path>] [--open] [--strict] [--compare <prev-audit.md>] [--json] [--open-only] [--sidecar]

Parses the Phase 4 markdown checklist format (docs/audits/audit-YYYY-MM-DD.md)
and emits one self-contained page: a progress strip, a findings list that puts
the items being fixed first (pulsing border), a details panel, filters, and live search. Pass --open to launch the HTML in the default browser,
--strict to fail when any part of the document could not be read as findings, --compare <prev-audit.md>
to badge NEW/PERSISTING/RESOLVED findings against a previous audit document,
and --json (optionally with --open-only) to emit structured JSON to stdout
without writing an HTML file. --sidecar also writes that JSON beside the HTML.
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
from datetime import date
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

CHECKLIST_LINE_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+\[[ xX~]\]\s+")
# Shapes a finding takes when it was not written as a checklist item.
FINDING_LIKE_RE = re.compile(r"^(?:[-*+]\s|\d+[.)]\s|\||#{3,}\s|\*\*\[)")
EMPTY_SECTION_NOTES = ("none found", "excluded from this run by switch")
FIELD_RE = re.compile(r"^(?:\*\*)?(ID|Verify):(?:\*\*)?\s*(.*)$", re.IGNORECASE)
ID_RE = re.compile(r"[0-9a-f]{8}(?:-\d+)?")
COMMIT_RE = re.compile(r"[0-9a-f]{7,64}")
AUDIT_NAME_RE = re.compile(r"audit-(\d{4}-\d{2}-\d{2})(?:-(\d+))?\.md")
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
    verify: str = ""
    id: str = ""
    diff_status: str = ""


@dataclass
class AuditReport:
    title: str = "Codebase Audit"
    quick_banner: str = ""
    focus: str = ""
    security_detail: str = ""
    commit: str = ""
    coverage: str = ""
    scope: str = ""
    source_path: str = ""
    compare_summary: str = ""
    compare_resolved_items: list[Finding] = field(default_factory=list)
    sections: dict[str, list[Finding]] = field(
        default_factory=lambda: {name: [] for name in SECTION_NAMES}
    )
    section_notes: dict[str, str] = field(default_factory=dict)
    skipped_items: list[tuple[int, str]] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)


def _strip_strikethrough(text: str) -> str:
    s = text.strip()
    if s.startswith("~~"):
        s = s[2:].lstrip()
    if s.endswith("~~"):
        s = s[:-2].rstrip()
    return s


def finding_id(item: Finding) -> str:
    """An ID that survives renumbering, moved lines and a changed priority: file plus title."""
    path = re.split(r":\d|[,;]|\s", item.location.strip().strip("`"), maxsplit=1)[0]
    title = " ".join(re.findall(r"\w+", item.title.lower()))
    return hashlib.sha256(f"{path.lower()}\n{title}".encode()).hexdigest()[:8]


def _assign_ids(report: AuditReport) -> None:
    items = [item for sec in SECTION_NAMES for item in report.sections[sec]]
    used = {item.id for item in items if item.id}
    for item in items:
        if item.id:
            continue
        base = candidate = finding_id(item)
        n = 1
        while candidate in used:
            n += 1
            candidate = f"{base}-{n}"
        used.add(candidate)
        item.id = candidate


def parse_audit_markdown(md_text: str, source_path: str = "") -> AuditReport:
    report = AuditReport(source_path=source_path)
    current_section: str | None = None
    current_item: Finding | None = None
    explainer_lines: list[str] = []
    in_note = False
    skipping_malformed = False
    in_fence = False
    known_seen: set[str] = set()
    unknown_heading = ""  # an unrecognised "## " heading, until one problem is recorded for it
    unread_lines: dict[str, int] = {}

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

        if stripped.startswith("```"):
            in_fence = not in_fence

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

        header = re.match(r"(Commit|Coverage|Scope):\s*(.*)$", stripped)
        if header and current_section is None and not known_seen:
            setattr(report, header.group(1).lower(), header.group(2).strip())
            continue

        if stripped.startswith("## ") and not in_fence:
            flush_item()
            skipping_malformed = False
            heading = stripped[3:].strip()
            current_section = heading if heading in report.sections else None
            unknown_heading = "" if current_section else heading
            if current_section:
                known_seen.add(current_section)
            continue

        if current_section is None:
            # Prose under an extra heading is fine. Findings there would vanish from the report.
            if unknown_heading and not in_fence and CHECKLIST_LINE_RE.match(line):
                report.problems.append(
                    f'line {line_no}: findings under an unknown heading "## {unknown_heading}" were not read'
                )
                unknown_heading = ""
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

        if CHECKLIST_LINE_RE.match(line) and not in_fence:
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
            elif field_match := FIELD_RE.match(stripped):
                in_note = False
                value = field_match.group(2).strip()
                if field_match.group(1).lower() == "verify":
                    current_item.verify = value
                elif ID_RE.fullmatch(value.strip("`").lower()):
                    current_item.id = value.strip("`").lower()
                else:
                    report.problems.append(f"line {line_no}: not a valid finding ID: {value!r}")
            elif in_note:
                current_item.note = f"{current_item.note} {stripped}"
            else:
                cleaned = _strip_strikethrough(stripped)
                if cleaned:
                    explainer_lines.append(cleaned)
        elif skipping_malformed:
            if not stripped:
                skipping_malformed = False
        elif stripped and not in_fence and stripped != "```" and not report.sections[current_section]:
            # Capture "None found." or "Excluded from this run by switch."
            report.section_notes.setdefault(current_section, stripped)
            if FINDING_LIKE_RE.match(stripped):
                unread_lines.setdefault(current_section, line_no)

    flush_item()
    for section, items in report.sections.items():
        note = report.section_notes.get(section, "")
        if items or section not in known_seen:
            continue
        if section in unread_lines:
            report.problems.append(
                f'line {unread_lines[section]}: "## {section}" has content but no finding could be read from it'
            )
        elif not note:
            report.problems.append(f'"## {section}" is empty: write "None found." if that is the result')
        elif not note.lower().startswith(EMPTY_SECTION_NOTES):
            report.problems.append(f'"## {section}" has text but no findings: {note[:80]!r}')
    if not known_seen:
        report.problems.append('no "## Bugs", "## Refactoring" or "## Features" section was found')
    _assign_ids(report)
    return report


def apply_comparison(report: AuditReport, prev_report: AuditReport, prev_label: str = "") -> None:
    """Annotate findings as NEW, PERSISTING, or RESOLVED against a previous audit.

    A finding is the same one if its ID matches, or its section and title do.
    """
    prev_items = [item for sec in SECTION_NAMES for item in prev_report.sections[sec]]
    by_id = {item.id: item for item in prev_items if item.id}
    by_title: dict[tuple[str, str], list[Finding]] = {}
    for item in prev_items:
        by_title.setdefault((item.section, item.title.strip().lower()), []).append(item)

    def same_as(item: Finding) -> list[Finding]:
        matches = list(by_title.get((item.section, item.title.strip().lower()), []))
        if item.id in by_id and all(m is not by_id[item.id] for m in matches):
            matches.append(by_id[item.id])
        return matches

    seen: set[int] = set()
    new_n = persist_n = resolved_n = 0
    for sec in SECTION_NAMES:
        for item in report.sections[sec]:
            matches = same_as(item)
            seen.update(id(m) for m in matches)
            was_open = any(not m.done for m in matches)
            if item.done:
                item.diff_status = "RESOLVED" if was_open else ""
                resolved_n += was_open
            elif was_open:
                item.diff_status = "PERSISTING"
                persist_n += 1
            else:
                # Includes regressions (fixed in the previous audit, now open again)
                item.diff_status = "NEW"
                new_n += 1
    resolved_items: list[Finding] = []
    listed: set[tuple[str, str]] = set()
    for item in prev_items:
        key = (item.section, item.title.strip().lower())
        if item.done or id(item) in seen or key in listed:
            continue
        listed.add(key)
        resolved_items.append(item)
    report.compare_resolved_items = resolved_items
    resolved_n += len(resolved_items)
    label = prev_label or Path(prev_report.source_path).name or "previous audit"
    report.compare_summary = f"+{new_n} new · {persist_n} persisting · {resolved_n} resolved vs {label}"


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
        "id": item.id,
        "number": item.num,
        "section": item.section,
        "severity": item.sev,
        "category": item.category,
        "title": item.title,
        "what": item.what,
        "why": item.why,
        "verify": item.verify,
        "location": item.location,
        "state": _finding_state(item),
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
        "commit": report.commit,
        "coverage": report.coverage,
        "scope": report.scope,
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


REPORT_CSS = r""":root{color-scheme:light;--page:#f3f6fa;--card:#fff;--line:#dbe2eb;--ink:#17202c;--soft:#536274;--hover:#f0f5fc;
--work:#1763d6;--work-bg:#eaf2ff;--work-glow:23,99,214;--ok:#17734a;--ok-bg:#e6f5ed;--wait:#c3cdda;--skip:#8a5a00;--skip-bg:#fff3d9;}
[data-theme=dark]{color-scheme:dark;--page:#1b222c;--card:#242d39;--line:#3a4656;--ink:#edf2f8;--soft:#acb9c8;--hover:#2c3745;
--work:#7db2ff;--work-bg:#253a58;--work-glow:125,178,255;--ok:#7fd8ab;--ok-bg:#21443a;--wait:#5a6879;--skip:#f2c76b;--skip-bg:#453a22;}
*{box-sizing:border-box}
body{margin:0;background:var(--page);color:var(--ink);font:15px/1.5 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
button,input,select{font:inherit;color:inherit}
button{cursor:pointer}
:focus-visible{outline:2px solid var(--work);outline-offset:2px}
code,.path{font-family:ui-monospace,"Cascadia Code",Menlo,Consolas,monospace;font-size:.88em}
.wrap{max-width:1360px;margin:0 auto;padding:0 24px}
header{display:flex;flex-wrap:wrap;gap:12px 10px;align-items:center;padding-block:24px 16px}
h1{font-size:25px;line-height:1.2;letter-spacing:-.015em;margin:0;font-weight:650}
header p{margin:4px 0 0;color:var(--soft)}
.hgroup{margin-right:auto}
.btn{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:7px 12px;min-height:38px}
.btn:hover{background:var(--hover)}
/* progress: one block per finding */
.progress{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:16px 18px;display:grid;grid-template-columns:auto 1fr;gap:12px 28px;align-items:center}
.counts{display:flex;gap:6px;flex-wrap:wrap}
.count{background:transparent;border:1px solid transparent;border-radius:9px;padding:6px 12px;text-align:left;line-height:1.25}
.count b{display:block;font-size:23px;font-weight:650;font-variant-numeric:tabular-nums}
.count span{color:var(--soft);font-size:13px}
.count:hover{background:var(--hover)}
.count[aria-pressed=true]{border-color:var(--ink)}
.count.working b{color:var(--work)}.count.fixed b{color:var(--ok)}.count.skipped b{color:var(--skip)}
.blocks{display:flex;gap:4px;height:34px}
.blocks button{flex:1 1 0;min-width:3px;border:0;border-radius:4px;background:var(--wait);padding:0}
.blocks.dense{gap:0;border-radius:4px;overflow:hidden}.blocks.dense button{min-width:0;border-radius:0}
.blocks .fixed{background:var(--ok)}.blocks .skipped{background:var(--skip)}
.blocks .working{background:var(--work);animation:glow 1.6s ease-in-out infinite}
/* toolbar */
.bar{display:flex;flex-wrap:wrap;gap:10px;align-items:center;margin:20px 0 12px}
.tabs{display:flex;gap:4px;margin-right:auto}
.tabs button{border:0;background:none;padding:8px 12px;border-radius:8px;color:var(--soft);min-height:38px}
.tabs button:hover{background:var(--hover)}
.tabs button[aria-selected=true]{background:var(--ink);color:var(--card)}
.bar input,.bar select{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:7px 10px;min-height:38px}
.bar input{width:210px}
/* list + detail */
.cols{display:grid;grid-template-columns:minmax(0,1fr) 400px;gap:20px;align-items:start;padding-bottom:90px}
.list{display:grid;gap:9px}
.row{position:relative;display:grid;grid-template-columns:22px 30px 98px minmax(0,1fr) 116px;gap:12px;align-items:center;background:var(--card);border:1px solid var(--line);border-radius:10px;padding:10px 14px}
.row:hover{background:var(--hover)}
.row.open{border-color:var(--ink)}
.row input{width:17px;height:17px;margin:0;accent-color:var(--work)}
.num{color:var(--soft);font-variant-numeric:tabular-nums;text-align:right}
.title{background:none;border:0;padding:0;text-align:left;font-weight:550;line-height:1.4;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}
.title::after{content:"";position:absolute;inset:0;border-radius:10px}
.title:focus-visible{outline:none}.title:focus-visible::after{outline:2px solid var(--work);outline-offset:2px}
.row label{position:relative;z-index:1;display:grid;place-items:center;min-height:32px;margin:-6px}
.pri{justify-self:start;min-width:98px;text-align:center;border-radius:6px;padding:4px 9px;font-size:13px;line-height:1.35;font-weight:700;white-space:nowrap}
.P0{color:#fff;background:#a80f2a}.P1{color:#fff;background:#c9430a}.P2{color:#2a1f00;background:#f5b80b}.P3{color:#fff;background:#56667a}
.state{display:inline-flex;align-items:center;gap:6px;font-size:13px;font-weight:600;color:var(--soft);white-space:nowrap}
.state svg{width:16px;height:16px;flex:none}
.state.working{color:var(--work)}.state.fixed{color:var(--ok)}.state.skipped{color:var(--skip)}
.state.working svg{animation:spin 1.6s linear infinite}
.row.working{border:2px solid var(--work);background:var(--work-bg);padding:15px 13px;animation:pulse 1.6s ease-in-out infinite}
.row.fixed .title{font-weight:450;color:var(--soft)}
.row.just{background:var(--ok-bg);border-color:var(--ok)}
@keyframes pulse{0%,100%{box-shadow:0 0 0 0 rgba(var(--work-glow),.5)}50%{box-shadow:0 0 0 6px rgba(var(--work-glow),.16);border-color:rgba(var(--work-glow),.45)}}
@keyframes glow{50%{opacity:.55}}
@keyframes spin{to{transform:rotate(360deg)}}
.panel{position:sticky;top:16px;background:var(--card);border:1px solid var(--line);border-radius:12px;padding:20px;max-height:calc(100vh - 32px);overflow:auto}
.panel h2{font-size:18px;line-height:1.35;margin:12px 0 14px;font-weight:650;overflow-wrap:anywhere}
.panel h3{font-size:13px;margin:16px 0 3px;color:var(--soft);font-weight:600}
.panel p{margin:0;overflow-wrap:anywhere}
.panel .top{display:flex;gap:10px;align-items:center;flex-wrap:wrap}
.panel .fix{margin-top:18px;background:var(--ok-bg);border-radius:9px;padding:12px 14px}
.panel .fix.skip{background:var(--skip-bg)}
.panel .fix h3{margin-top:0;color:var(--ok)}.panel .fix.skip h3{color:var(--skip)}
.copy{display:block;width:100%;text-align:left;background:var(--page);border:1px solid var(--line);border-radius:8px;padding:8px 10px;overflow-wrap:anywhere}
.copy:hover{background:var(--hover)}
.close{display:none}
.diff{display:inline-block;margin-right:7px;border:1px solid var(--line);border-radius:5px;padding:0 6px;font-size:12px;font-weight:600;color:var(--soft)}
.diff-new{color:var(--work);border-color:currentColor}.diff-resolved{color:var(--ok);border-color:currentColor}
.banner{margin:0 0 14px;padding:10px 14px;border-radius:9px;background:var(--skip-bg)}
.resolved-since{margin:0 0 90px;background:var(--card);border:1px solid var(--line);border-radius:12px;padding:12px 16px}
.resolved-since summary{cursor:pointer;font-weight:600}
.resolved-since li{margin:8px 0;overflow-wrap:anywhere}
.print-only{display:none}
/* audit history: one bar per audit, beside the progress strip */
:root{--h-fixed:#17734a;--h-open:#c98500}[data-theme=dark]{--h-fixed:#3f9d72;--h-open:#c98a12}
.top2{display:grid;grid-template-columns:minmax(0,1fr) 400px;gap:20px}
.top2 .progress{grid-template-columns:minmax(0,1fr);align-content:center}
.hist{position:relative;background:var(--card);border:1px solid var(--line);border-radius:12px;padding:12px 16px 10px;min-width:0}
.hist h2{margin:0;font-size:15px;font-weight:650;display:flex;justify-content:space-between;gap:10px;flex-wrap:wrap}
.hist h2 span{font-weight:450;font-size:13px;color:var(--soft)}
.hbars{display:flex;align-items:flex-end;height:74px;margin-top:8px;border-bottom:1px solid var(--line)}
.hbars a{flex:1 1 0;max-width:26px;min-width:0;height:100%;padding:0 1px;display:flex;flex-direction:column;justify-content:flex-end;gap:2px;border-radius:4px 4px 0 0}
.hbars a:hover,.hbars a:focus-visible{background:var(--hover)}
.hbars i{display:block;background:var(--h-fixed)}.hbars i:first-child{border-radius:3px 3px 0 0}.hbars i.o{background:var(--h-open)}
.hbars i.none{background:none;border:1px dashed var(--soft);border-bottom:0;height:10px}
.hbars a.now{outline:2px solid var(--ink)}
.hfoot{display:flex;justify-content:space-between;gap:4px 10px;font-size:12.5px;color:var(--soft);margin-top:5px;flex-wrap:wrap}
.key{display:flex;gap:12px}.key span::before{content:"";display:inline-block;width:9px;height:9px;border-radius:2px;margin-right:5px;background:var(--h-fixed)}.key .o::before{background:var(--h-open)}.key .n::before{background:none;border:1px dashed var(--soft)}
.tip{position:absolute;z-index:4;top:calc(100% + 6px);left:8px;width:230px;background:#17202c;color:#fff;border-radius:9px;padding:10px 13px;font-size:13.5px;line-height:1.5;box-shadow:0 8px 28px rgba(15,25,40,.28);pointer-events:none}
.tip b,.tip span{display:block}
.offscreen{position:fixed;opacity:0}
.empty{padding:36px;text-align:center;color:var(--soft);border:1px dashed var(--line);border-radius:10px}
.sel{position:fixed;bottom:18px;left:50%;transform:translateX(-50%);background:#17202c;color:#fff;border-radius:12px;padding:9px 10px 9px 18px;display:flex;gap:10px;align-items:center;box-shadow:0 8px 28px rgba(15,25,40,.28);z-index:5;white-space:nowrap}
.sel button{background:#fff;color:#17202c;border:0;border-radius:7px;padding:6px 12px}
.sel button+button{background:transparent;color:#fff}
pre{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:20px;white-space:pre-wrap;overflow-wrap:anywhere;font-size:13px;margin:0 0 60px}
[hidden]{display:none!important}
.sr-only{position:absolute;width:1px;height:1px;overflow:hidden;clip-path:inset(50%)}
@media(max-width:1000px){.top2{grid-template-columns:minmax(0,1fr)}.cols{grid-template-columns:1fr}.progress{grid-template-columns:1fr}
.panel{display:none}.panel.show{display:block;position:fixed;inset:auto 0 0;top:auto;max-height:78vh;border-radius:16px 16px 0 0;z-index:6;box-shadow:0 -10px 40px rgba(15,25,40,.3)}.close{display:block;margin-left:auto}}
@media(max-width:640px){.wrap{padding-inline:14px}.row{grid-template-columns:22px 24px 1fr auto;row-gap:4px}.row .title{grid-column:1/-1;grid-row:2}.pri{justify-self:start}.blocks{gap:2px}.bar input{width:100%}.tabs{width:100%;overflow-x:auto}.tabs button{white-space:nowrap;padding:8px}.counts{gap:0;justify-content:space-between}.count{padding:6px 5px}.progress{padding:12px}.bar select{flex:1 1 40%}}
@media(prefers-reduced-motion:reduce){.row.working,.blocks .working,.state.working svg{animation:none}.row.working{box-shadow:0 0 0 4px rgba(var(--work-glow),.22)}}
@media print {
:root,[data-theme=dark]{color-scheme:light;--page:#fff;--card:#fff;--line:#c4cdd8;--ink:#17202c;--soft:#3f4c5c;--work:#1763d6;--work-bg:#fff;--ok:#17734a;--ok-bg:#fff;--skip:#8a5a00;--skip-bg:#fff}
*{print-color-adjust:exact;-webkit-print-color-adjust:exact}
.bar,.tip,#selectionBar,.panel,header .btn,.row label,.empty .btn{display:none!important}
.cols{display:block;padding:0}
.row{display:block;break-inside:avoid;margin-bottom:8px;animation:none!important;box-shadow:none!important}
.row>.num,.row>.pri,.row>.state{display:inline-flex;margin-right:10px}
.row .title{display:block;margin-top:4px;overflow:visible}
.print-only{display:block}.print-only h3{font-size:12px;margin:8px 0 1px}.print-only p{margin:0;overflow-wrap:anywhere}
}
"""


REPORT_JS = r"""const report = JSON.parse(document.getElementById("auditData").textContent);
const items = report.items;
const byId = id => document.getElementById(id);
const el = (tag, attrs = {}, ...kids) => {
  const node = document.createElement(tag);
  for (const [name, value] of Object.entries(attrs)) {
    if (name.startsWith("on")) node.addEventListener(name.slice(2), value);
    else if (value !== false && value != null) node.setAttribute(name, value === true ? "" : value);
  }
  node.append(...kids.filter(kid => kid != null));
  return node;
};
// Text only ever enters the page through text nodes; `code` spans are the one bit of formatting.
const rich = text => String(text).split(/`([^`]+)`/).map((part, i) => (i % 2 ? el("code", {}, part) : part));
const plain = text => String(text).replaceAll("`", "");
const PRIORITY = { P0: "Critical", P1: "High", P2: "Medium", P3: "Low" };
const LABEL = { working: "Being fixed", waiting: "Waiting", fixed: "Fixed", skipped: "Not fixed" };
const DIFF = { NEW: "New", PERSISTING: "Still open", RESOLVED: "Resolved" };
const ICON = {
  working: "M8 1.5a6.5 6.5 0 1 1-6.5 6.5",
  waiting: "M8 1.5a6.5 6.5 0 1 1 0 13 6.5 6.5 0 0 1 0-13M8 4.5V8l2.3 1.6",
  fixed: "M2.5 8.5l3.6 3.6L13.5 4",
  skipped: "M8 1.5a6.5 6.5 0 1 1 0 13 6.5 6.5 0 0 1 0-13M5 8h6"
};
const icon = state => {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("viewBox", "0 0 16 16");
  svg.setAttribute("aria-hidden", "true");
  const path = document.createElementNS(svg.namespaceURI, "path");
  const attrs = { d: ICON[state], fill: "none", stroke: "currentColor", "stroke-width": 2, "stroke-linecap": "round", "stroke-linejoin": "round" };
  for (const [name, value] of Object.entries(attrs)) path.setAttribute(name, value);
  svg.append(path);
  return svg;
};
const stateBadge = state => el("span", { class: "state " + state }, icon(state), LABEL[state]);
const priorityPill = item => el("span", { class: "pri " + item.sev }, item.sev + " " + PRIORITY[item.sev]);
const diffTag = item => (item.diff ? el("span", { class: "diff diff-" + item.diff.toLowerCase() }, DIFF[item.diff]) : null);
const itemKey = item => [item.num, item.section, item.title].join("|");
const announce = message => { byId("srAnnouncer").textContent = message; };

const initialHash = "__RENDER_HASH__";
const liveJsName = "__LIVE_JS_NAME__";
const isHttp = location.protocol === "http:" || location.protocol === "https:";
const isFile = location.protocol === "file:";
// A sandboxed page (opaque origin) may not fetch itself, so it must not promise live updates.
const canLive = Boolean(initialHash) && (isHttp ? window.origin !== "null" : isFile && Boolean(liveJsName));

let section = "All";
let status = "";
let openId = null;
let justFixed = new Set();
const picked = new Set();

function visibleItems() {
  const query = byId("searchBox").value.trim().toLowerCase();
  const priority = byId("sevFilter").value;
  const category = byId("catFilter").value;
  const diff = byId("diffFilter") ? byId("diffFilter").value : "";
  const rank = { working: 0, waiting: 1, skipped: 2, fixed: 3 };
  const liveRank = item => (justFixed.has(item.id) ? 0 : rank[item.state]);
  const compare = {
    live: (a, b) => liveRank(a) - liveRank(b),
    sev: (a, b) => a.sev.localeCompare(b.sev),
    cat: (a, b) => a.category.localeCompare(b.category),
    loc: (a, b) => a.location.localeCompare(b.location),
    num: () => 0
  }[byId("sortBy").value];
  return items
    .filter(item =>
      (section === "All" || item.section === section) &&
      (!status || item.state === status) &&
      (!priority || item.sev === priority) &&
      (!category || item.category === category) &&
      (!diff || item.diff === diff) &&
      (!query || [item.num, item.title, item.category, item.what, item.why, item.location, item.note].join(" ").toLowerCase().includes(query)))
    .sort((a, b) => compare(a, b) || a.num - b.num || a.id - b.id);
}

function summaryLine() {
  const count = state => items.filter(item => item.state === state).length;
  const parts = report.date ? [report.date + "."] : [];
  parts.push(items.length === 1 ? "1 finding." : items.length + " findings.");
  if (count("working")) parts.push(canLive ? "This page updates by itself as each one is fixed." : "Reload the page to see progress.");
  else if (items.length && count("waiting") === items.length) parts.push("Nothing has been fixed yet.");
  else if (count("waiting")) parts.push(count("waiting") + " still waiting.");
  else if (items.length) parts.push("Fixing has finished.");
  if (report.compare) parts.push(report.compare + ".");
  return parts.join(" ");
}

function noteBlocks(item) {
  if (item.state === "fixed") {
    if (!item.note && !item.completed) return [];
    return [el("div", { class: "fix" }, el("h3", {}, "What was fixed" + (item.completed ? ", " + item.completed : "")), item.note ? el("p", {}, ...rich(item.note)) : null)];
  }
  if (!item.note) return [];
  if (item.state === "skipped") return [el("div", { class: "fix skip" }, el("h3", {}, "Why it was not fixed"), el("p", {}, ...rich(item.note)))];
  return [el("h3", {}, "Progress so far"), el("p", {}, ...rich(item.note))];
}

function explanation(item) {
  return [
    ...(item.what ? [el("h3", {}, "What is wrong"), el("p", {}, ...rich(item.what))] : []),
    ...(item.why ? [el("h3", {}, "Why it matters"), el("p", {}, ...rich(item.why))] : []),
    ...(item.verify ? [el("h3", {}, "How to check the fix"), el("p", {}, ...rich(item.verify))] : [])
  ];
}

function renderRow(item) {
  const classes = ["row", item.state, item.id === openId ? "open" : "", justFixed.has(item.id) ? "just" : ""].filter(Boolean).join(" ");
  const pick = event => {
    if (event.target.checked) picked.add(item.id);
    else picked.delete(item.id);
    syncSelectionUI();
  };
  return el("div", { class: classes, id: "finding-" + item.id },
    el("label", {}, el("input", { type: "checkbox", class: "row-select", "data-key": "select-" + item.id, "aria-label": "Select finding " + item.num, checked: picked.has(item.id), onchange: pick })),
    el("span", { class: "num" }, String(item.num)),
    priorityPill(item),
    el("button", { type: "button", class: "title", "data-key": "row-" + item.id, onclick: () => openFinding(item.id) }, diffTag(item), ...rich(item.title)),
    stateBadge(item.state),
    // Printed pages have no side panel, so each row carries its own details for paper.
    el("div", { class: "print-only" }, ...explanation(item), item.location ? el("p", { class: "path" }, item.location) : null, ...noteBlocks(item)));
}

function emptyMessage() {
  if (!items.length && section === "All") {
    const notes = Object.values(report.notes);
    return [notes.length && notes.every(note => note !== "None found.") ? notes[0] : "No findings. Nothing needs fixing."];
  }
  const sectionTotal = section === "All" ? items.length : items.filter(item => item.section === section).length;
  if (!sectionTotal) return [report.notes[section] || "None found."];
  return [el("p", {}, "No matching findings."), el("button", { type: "button", class: "btn", id: "resetFiltersBtn", onclick: resetFilters }, "Show all findings")];
}

function draw() {
  const active = document.activeElement;
  const focusKey = active && active.dataset ? active.dataset.key : null;
  byId("summary").textContent = summaryLine();
  byId("counts").replaceChildren(...["working", "waiting", "fixed", "skipped"].map(state =>
    el("button", { type: "button", class: "count " + state, "data-key": "count-" + state, "aria-pressed": String(status === state), onclick: () => { status = status === state ? "" : state; draw(); } },
      el("b", {}, String(items.filter(item => item.state === state).length)), el("span", {}, LABEL[state]))));
  byId("blocks").classList.toggle("dense", items.length > 60);
  byId("blocks").replaceChildren(...items.map(item =>
    el("button", { type: "button", class: item.state, tabindex: -1, title: item.num + ". " + LABEL[item.state] + ": " + plain(item.title), onclick: () => openFinding(item.id, true) })));
  byId("tabs").replaceChildren(...["All", "Bugs", "Refactoring", "Features"].map(name =>
    el("button", { type: "button", role: "tab", "data-key": "tab-" + name, "aria-controls": "list", "aria-selected": String(section === name), tabindex: section === name ? 0 : -1, onclick: () => { section = name; draw(); } },
      name + " " + (name === "All" ? items.length : items.filter(item => item.section === name).length))));
  const rows = visibleItems();
  byId("list").replaceChildren(...(rows.length ? rows.map(renderRow) : [el("div", { class: "empty" }, ...emptyMessage())]));
  drawPanel();
  syncSelectionUI();
  if (focusKey) {
    const target = document.querySelector('[data-key="' + focusKey + '"]');
    if (target) target.focus({ preventScroll: true });
  }
}

function drawPanel() {
  const panel = byId("panel");
  const item = items.find(candidate => candidate.id === openId);
  panel.hidden = !item;
  if (!item) return;
  panel.replaceChildren(
    el("div", { class: "top" }, stateBadge(item.state), priorityPill(item), el("span", { class: "num" }, item.category), diffTag(item),
      el("button", { type: "button", class: "btn close", onclick: closePanel }, "Close")),
    el("h2", {}, item.num + ". ", ...rich(item.title)),
    ...explanation(item),
    ...(item.location ? [el("h3", {}, "Where"), el("button", { type: "button", class: "copy path", "data-key": "location", title: "Copy location", onclick: event => copyFrom(event.currentTarget, item.location, "Copied") }, item.location)] : []),
    ...noteBlocks(item));
}

function closePanel() {
  byId("panel").classList.remove("show");
}

function resetFilters() {
  section = "All";
  status = "";
  ["searchBox", "sevFilter", "catFilter", "diffFilter"].forEach(id => { if (byId(id)) byId(id).value = ""; });
  announce("Showing all findings");
  draw();
}

function openFinding(id, reveal) {
  openId = id;
  if (reveal) resetFilters();
  byId("panel").classList.add("show");
  draw();
  if (reveal) {
    const still = matchMedia("(prefers-reduced-motion: reduce)").matches;
    byId("finding-" + id).scrollIntoView({ block: "center", behavior: still ? "auto" : "smooth" });
  }
}

function syncSelectionUI() {
  byId("selectionBar").hidden = !picked.size;
  byId("selectionSummary").textContent = picked.size + " selected";
}

function copyTextFallback(text) {
  const area = el("textarea", { class: "offscreen", readonly: true });
  area.value = text;
  document.body.append(area);
  area.select();
  let ok = false;
  try { ok = document.execCommand("copy"); } catch (_) {}
  area.remove();
  return ok;
}

function copyText(text) {
  if (!navigator.clipboard) return Promise.resolve(copyTextFallback(text));
  return navigator.clipboard.writeText(text).then(() => true, () => copyTextFallback(text));
}

function copyFrom(button, text, success) {
  if (button.dataset.label) return;
  button.dataset.label = button.textContent;
  copyText(text).then(ok => {
    const message = ok ? success : "Copy failed";
    button.textContent = message;
    announce(message);
    setTimeout(() => { button.textContent = button.dataset.label; delete button.dataset.label; }, 1200);
  });
}

function setTheme(theme) {
  document.documentElement.dataset.theme = theme;
  byId("themeToggle").textContent = theme === "dark" ? "Light theme" : "Dark theme";
}

function showMarkdown(on) {
  byId("view-raw").hidden = !on;
  byId("report").hidden = on;
  byId("viewToggle").textContent = on ? "Findings" : "Markdown";
}

// Storage is unavailable in sandboxed pages; the report works without it.
const store = {
  get(area, key) { try { return window[area].getItem(key); } catch (_) { return null; } },
  set(area, key, value) { try { window[area].setItem(key, value); } catch (_) {} },
  remove(area, key) { try { window[area].removeItem(key); } catch (_) {} }
};
const stateKey = "audit_state_" + location.pathname;
const filterIds = ["searchBox", "sevFilter", "catFilter", "diffFilter", "sortBy"];

function saveState() {
  const keyOf = id => { const item = items.find(candidate => candidate.id === id); return item ? itemKey(item) : null; };
  const active = document.activeElement;
  store.set("sessionStorage", stateKey, JSON.stringify({
    section, status,
    open: keyOf(openId),
    picked: [...picked].map(keyOf),
    filters: Object.fromEntries(filterIds.filter(byId).map(id => [id, byId(id).value])),
    states: Object.fromEntries(items.map(item => [itemKey(item), item.state])),
    markdown: !byId("view-raw").hidden,
    panel: byId("panel").classList.contains("show"),
    focus: active ? active.dataset.key || active.id || "" : "",
    scroll: window.scrollY || 0
  }));
}

function restoreState() {
  let saved = null;
  try { saved = JSON.parse(store.get("sessionStorage", stateKey) || "null"); } catch (_) {}
  store.remove("sessionStorage", stateKey);
  if (!saved) return null;
  const idOf = key => { const item = items.find(candidate => itemKey(candidate) === key); return item ? item.id : null; };
  section = saved.section || "All";
  status = saved.status || "";
  openId = idOf(saved.open);
  (saved.picked || []).map(idOf).filter(id => id !== null).forEach(id => picked.add(id));
  for (const [id, value] of Object.entries(saved.filters || {})) if (byId(id)) byId(id).value = value;
  if (byId("catFilter").selectedIndex < 0) byId("catFilter").value = "";
  const before = saved.states || {};
  justFixed = new Set(items.filter(item => item.state === "fixed" && before[itemKey(item)] && before[itemKey(item)] !== "fixed").map(item => item.id));
  if (saved.panel) byId("panel").classList.add("show");
  if (saved.markdown) showMarkdown(true);
  return saved;
}

function drawHistory() {
  const audits = report.history || [];
  if (!byId("hbars")) return;
  const day = iso => new Date(iso + "T12:00").toLocaleDateString("en-GB", { day: "numeric", month: "long" });
  const sum = key => audits.reduce((total, audit) => total + audit[key], 0);
  const most = Math.max(1, ...audits.map(audit => audit.found));
  const last = audits[audits.length - 1];
  byId("hsum").textContent = audits.length + " audits, " + sum("fixed") + " of " + sum("found") + " findings fixed";
  byId("hfrom").textContent = "Since " + day(audits[0].date) + (audits[0].date.slice(0, 4) === last.date.slice(0, 4) ? "" : " " + audits[0].date.slice(0, 4));
  if (audits.some(audit => audit.unread)) byId("hkey").append(el("span", { class: "n" }, "Couldn't read"));
  const tip = byId("tip");
  audits.forEach(audit => {
    const open = audit.found - audit.fixed;
    const when = day(audit.date) + (audit.nth > 1 ? " (audit " + audit.nth + " that day)" : "");
    const text = audit.unread ? "Its layout could not be read, so nothing is counted" : audit.found + " found, " + audit.fixed + " fixed, " + open + " not fixed";
    const levels = ["P0", "P1", "P2", "P3"].map((p, i) => (audit.levels[i] ? audit.levels[i] + " " + PRIORITY[p] : "")).filter(Boolean).join(", ");
    // Only a file on disk can link to its neighbours; a server may not serve them.
    const link = audit.file && isFile && !audit.now ? encodeURIComponent(audit.file) : "";
    const action = audit.now ? "This report" : link ? "Click to open that report" : "";
    const bar = el("a", { "aria-label": [when, text, levels, action].filter(Boolean).join(". ") });
    if (link) bar.href = link; else { bar.tabIndex = 0; bar.setAttribute("role", "img"); }
    if (audit.now) bar.classList.add("now");
    const part = (count, name) => { const i = el("i", { class: name }); i.style.height = Math.max(2, Math.round((count / most) * 66)) + "px"; bar.append(i); };
    if (audit.unread) bar.append(el("i", { class: "none" }));
    else { if (open) part(open, "o"); if (audit.fixed || !audit.found) part(audit.fixed, "f"); }
    const show = () => {
      tip.replaceChildren(el("b", {}, when), ...[text, levels, action].filter(Boolean).map(line => el("span", {}, line)));
      tip.hidden = false;
      tip.style.left = Math.max(8, Math.min(tip.parentNode.clientWidth - 238, bar.offsetLeft - 105)) + "px";
    };
    const hide = () => { tip.hidden = true; };
    ["mouseenter", "focus"].forEach(name => bar.addEventListener(name, show));
    ["mouseleave", "blur"].forEach(name => bar.addEventListener(name, hide));
    byId("hbars").append(bar);
  });
}

function initLiveRefresh() {
  if (!canLive) return;
  let reloading = false;
  let inFlight = false;
  let unchangedTicks = 0;
  const triggerReload = () => {
    if (reloading) return;
    reloading = true;
    saveState();
    location.reload();
  };
  const pollHttp = async () => {
    if (inFlight) return;
    inFlight = true;
    try {
      const res = await fetch(location.href, { cache: "no-store" });
      if (res.ok) {
        const found = (await res.text()).match(/<meta\s+name="audit-render-hash"\s+content="([^"]+)"/i);
        if (found && found[1] !== initialHash) { triggerReload(); return; }
      }
    } catch (_) {
      // The next tick tries again.
    } finally {
      inFlight = false;
    }
    unchangedTicks += 1;
  };
  const pollFile = () => {
    const s = document.createElement("script");
    s.src = encodeURIComponent(liveJsName) + "?t=" + Date.now();
    s.onload = () => {
      s.remove();
      if (window.__auditLiveHash && window.__auditLiveHash !== initialHash) triggerReload();
    };
    s.onerror = () => s.remove();
    document.head.append(s);
  };
  const schedule = () => {
    const delay = !isHttp ? 1500 : unchangedTicks >= 30 ? 15000 : unchangedTicks >= 10 ? 5000 : 2000;
    setTimeout(() => {
      if (!document.hidden && !reloading) (isHttp ? pollHttp : pollFile)();
      if (!reloading) schedule();
    }, delay);
  };
  document.addEventListener("visibilitychange", () => { if (!document.hidden) unchangedTicks = 0; });
  schedule();
}

[...new Set(items.map(item => item.category))].sort().forEach(name => byId("catFilter").append(el("option", { value: name }, name)));
filterIds.filter(byId).forEach(id => byId(id).addEventListener("input", draw));
byId("tabs").addEventListener("keydown", event => {
  const names = ["All", "Bugs", "Refactoring", "Features"];
  const at = names.indexOf(section);
  const next = { ArrowRight: (at + 1) % 4, ArrowLeft: (at + 3) % 4, Home: 0, End: 3 }[event.key];
  if (next === undefined) return;
  event.preventDefault();
  section = names[next];
  draw();
  document.querySelector('[data-key="tab-' + section + '"]').focus();
});
document.addEventListener("keydown", event => { if (event.key === "Escape") closePanel(); });
byId("selectAllBtn").addEventListener("click", () => { visibleItems().forEach(item => picked.add(item.id)); draw(); });
byId("copySelectedBtn").addEventListener("click", event => {
  const numbers = items.filter(item => picked.has(item.id)).map(item => item.num).sort((a, b) => a - b);
  copyFrom(event.currentTarget, numbers.join(" "), "Copied, paste in the terminal");
});
byId("clearSelectedBtn").addEventListener("click", () => { picked.clear(); draw(); });
byId("themeToggle").addEventListener("click", () => {
  const theme = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
  setTheme(theme);
  store.set("localStorage", "audit_theme", theme);
});
byId("viewToggle").addEventListener("click", () => showMarkdown(byId("view-raw").hidden));

setTheme(store.get("localStorage", "audit_theme") === "dark" ? "dark" : "light");
const restored = restoreState();
if (openId === null && items.length) openId = visibleItems().length ? visibleItems()[0].id : items[0].id;
draw();
if (restored) {
  const focusTarget = restored.focus && (document.querySelector('[data-key="' + CSS.escape(restored.focus) + '"]') || byId(restored.focus));
  if (focusTarget) focusTarget.focus({ preventScroll: true });
  window.scrollTo(0, restored.scroll || 0);
}
if (justFixed.size) {
  announce(items.filter(item => justFixed.has(item.id)).map(item => "Finding " + item.num + " fixed").join(", "));
  setTimeout(() => {
    const working = items.find(item => item.state === "working");
    if (working && justFixed.has(openId)) openId = working.id;
    justFixed = new Set();
    draw();
  }, 1600);
}
drawHistory();
initLiveRefresh();
"""


def _long_date(iso: str) -> str:
    """2026-12-10 -> 10 December 2026; anything else is returned unchanged."""
    try:
        d = date.fromisoformat(iso)
    except ValueError:
        return iso
    return f"{d.day} {d:%B} {d.year}"


def _finding_state(item: Finding) -> str:
    """Map a finding onto the four states the page shows."""
    if item.done:
        return "fixed"
    if item.in_progress:
        return "working"
    last_note = item.note.rsplit(" · ", 1)[-1].lower()
    return "skipped" if last_note.startswith(("not actioned", "blocked")) else "waiting"


def _page_item(idx: int, item: Finding) -> dict[str, object]:
    # The page's own headings already say "What was fixed" / "Why it was not fixed".
    note = re.sub(r"^(?:Fixed|Not actioned|Blocked):\s*", "", item.note, flags=re.IGNORECASE)
    return {
        "id": idx,
        "num": item.num,
        "section": item.section,
        "sev": item.sev,
        "category": item.category,
        "title": item.title,
        "what": item.what,
        "why": item.why,
        "verify": item.verify,
        "location": item.location,
        "note": note,
        "completed": _long_date(item.completed_date),
        "diff": item.diff_status,
        "state": _finding_state(item),
    }


def _json_for_html(value: object) -> str:
    """JSON that cannot close, or open, a tag when placed inside a <script> element."""
    return (
        json.dumps(value, ensure_ascii=False)
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
    )


def _render_resolved_since(items: list[Finding]) -> str:
    """Findings from the compared audit that are no longer reported at all."""
    if not items:
        return ""
    rows = "".join(
        f'<li><span class="pri {html.escape(i.sev)}">{html.escape(i.sev)}</span> {html.escape(i.title)}'
        f' <span class="path">{html.escape(i.location)}</span></li>'
        for i in items
    )
    return (
        f'<details class="resolved-since"><summary>Resolved since previous audit ({len(items)})</summary>'
        f"<ul>{rows}</ul></details>"
    )


def audit_history(current: Path, report: AuditReport) -> list[dict[str, object]]:
    """One entry per audit in the same folder, oldest first. Empty until there are two."""
    if not AUDIT_NAME_RE.fullmatch(current.name) or current.parent.is_symlink():
        return []
    entries: list[tuple[tuple[str, int], dict[str, object]]] = []
    for path in current.parent.iterdir():
        match = AUDIT_NAME_RE.fullmatch(path.name)
        if not match or path.is_symlink() or not path.is_file():
            continue
        now = path.name == current.name
        try:
            doc = report if now else parse_audit_markdown(path.read_text(encoding="utf-8", errors="replace"), str(path))
            date.fromisoformat(match.group(1))
        except (OSError, ValueError):
            continue
        items = [item for name in SECTION_NAMES for item in doc.sections[name]]
        page = path.with_suffix(".html")
        nth = int(match.group(2) or 1)
        entry: dict[str, object] = {
            "date": match.group(1),
            "nth": nth,
            "found": len(items),
            "fixed": sum(item.done for item in items),
            "levels": [sum(item.sev == level for item in items) for level in ("P0", "P1", "P2", "P3")],
            "unread": not items and bool(doc.problems or doc.skipped_items),
            "file": page.name if page.is_file() and not page.is_symlink() else "",
            "now": now,
        }
        entries.append(((match.group(1), nth), entry))
    entries.sort(key=lambda pair: pair[0])
    return [entry for _, entry in entries] if len(entries) > 1 else []


HISTORY_HTML = """<section class="hist" aria-label="Audit history"><h2>Audit history <span id="hsum"></span></h2><div class="hbars" id="hbars"></div><div class="hfoot"><span id="hfrom"></span><span class="key" id="hkey"><span>Fixed</span><span class="o">Not fixed</span></span></div><div class="tip" id="tip" hidden></div></section>"""


def render_html(
    report: AuditReport,
    raw_markdown: str = "",
    *,
    live_js_name: str = "",
    history: list[dict[str, object]] | None = None,
) -> str:
    all_items = sorted(
        (item for sec in SECTION_NAMES for item in report.sections[sec]), key=lambda i: i.num
    )
    codebase_name = _infer_codebase_name(report.source_path)
    tab_title = report.title
    if codebase_name and codebase_name.lower() not in tab_title.lower():
        tab_title = f"{codebase_name} — {tab_title}"
    heading = f"{codebase_name}: codebase audit" if codebase_name else report.title

    data = {
        "date": _long_date(_infer_audit_date(report)),
        "compare": report.compare_summary,
        "notes": report.section_notes,
        "items": [_page_item(idx, item) for idx, item in enumerate(all_items)],
        "history": history or [],
    }
    banner = f'<p class="banner">{html.escape(report.quick_banner)}</p>' if report.quick_banner else ""
    diff_filter = (
        '<select id="diffFilter" aria-label="Change since previous audit"><option value="">All changes</option>'
        '<option value="NEW">New</option><option value="PERSISTING">Still open</option>'
        '<option value="RESOLVED">Resolved</option></select>'
        if report.compare_summary
        else ""
    )

    top_open, top_close = ('<div class="top2">', HISTORY_HTML + "</div>") if history else ("", "")
    render_hash = hashlib.sha256((raw_markdown or "").encode("utf-8")).hexdigest()[:16]
    validated_live_js = live_js_name if re.fullmatch(r"[A-Za-z0-9._-]+\.live\.js", live_js_name or "") else ""
    script_js = REPORT_JS.replace("__RENDER_HASH__", render_hash).replace("__LIVE_JS_NAME__", validated_live_js)

    return f"""<!DOCTYPE html>
<html lang="en" data-theme="light">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<meta name="audit-render-hash" content="{render_hash}" />
<title>{html.escape(tab_title)}</title>
<style>
{REPORT_CSS}</style>
</head>
<body>
<div class="wrap">
  <header>
    <div class="hgroup"><h1>{html.escape(heading)}</h1><p id="summary"></p></div>
    <button type="button" class="btn" id="viewToggle">Markdown</button>
    <button type="button" class="btn" id="themeToggle">Dark theme</button>
  </header>
  {banner}
  <main id="report">
    {top_open}<section class="progress" aria-label="Progress"><div class="counts" id="counts"></div><div class="blocks" id="blocks" aria-hidden="true"></div></section>{top_close}
    <div class="bar">
      <div class="tabs" role="tablist" aria-label="Type of finding" id="tabs"></div>
      <input id="searchBox" type="search" placeholder="Search findings or files" aria-label="Search findings" />
      <select id="sevFilter" aria-label="Priority"><option value="">All priorities</option><option value="P0">P0 Critical</option><option value="P1">P1 High</option><option value="P2">P2 Medium</option><option value="P3">P3 Low</option></select>
      <select id="catFilter" aria-label="Category"><option value="">All categories</option></select>
      {diff_filter}
      <select id="sortBy" aria-label="Order"><option value="live">Being fixed first</option><option value="num">By number</option><option value="sev">By priority</option><option value="cat">By category</option><option value="loc">By file</option></select>
    </div>
    <div class="cols"><div class="list" id="list" role="tabpanel" aria-label="Findings"></div><aside class="panel" id="panel" aria-label="Finding details"></aside></div>
    {_render_resolved_since(report.compare_resolved_items)}
  </main>
  <noscript><p class="banner">This report needs JavaScript. The same findings are in the markdown file beside it.</p></noscript>
  <pre id="view-raw" tabindex="0" aria-label="Markdown source" hidden>{html.escape(raw_markdown)}</pre>
</div>
<div class="sel" id="selectionBar" hidden><span id="selectionSummary"></span><button type="button" id="copySelectedBtn">Copy numbers</button><button type="button" id="selectAllBtn">Select all shown</button><button type="button" id="clearSelectedBtn">Clear</button></div>
<div class="sr-only" aria-live="polite" id="srAnnouncer"></div>
<script type="application/json" id="auditData">{_json_for_html(data)}</script>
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
        help="Exit non-zero if any part of the document could not be read as findings",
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
    parser.add_argument(
        "--sidecar",
        action="store_true",
        help="Also write the --json output to a .json file beside the HTML",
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
    for label, doc in ((in_path, report), (prev_path, prev_report)):
        for problem in doc.problems if doc is not None else ():
            print(f"render_audit_html.py: warning: {label}: {problem}", file=sys.stderr)
    # Only this document has to be readable: the previous one may use an older layout.
    if args.strict and (has_skipped or report.problems):
        return 1
    unverified = [i.num for s in SECTION_NAMES for i in report.sections[s] if i.sev in ("P0", "P1") and not i.done and not i.verify]
    if unverified and args.strict:
        print(
            f"render_audit_html.py: note: P0/P1 finding(s) without a Verify line: {', '.join(map(str, unverified))}",
            file=sys.stderr,
        )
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
        render_html(
            report, raw_markdown=md_text, live_js_name=safe_live_js_name, history=audit_history(in_path, report)
        ),
    )
    if err:
        print(f"render_audit_html.py: {err}", file=sys.stderr)
        return 1
    print(f"Wrote {out_path}")
    if args.sidecar:
        json_path = out_path.with_suffix(".json")
        payload = json.dumps(report_to_dict(report), indent=2, ensure_ascii=False) + "\n"
        err = _write_html_safely(json_path, payload)
        if err:
            print(f"render_audit_html.py: {err}", file=sys.stderr)
            return 1
        print(f"Wrote {json_path}")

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
