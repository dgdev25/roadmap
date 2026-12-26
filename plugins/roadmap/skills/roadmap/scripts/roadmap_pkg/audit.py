"""Standalone read-only codebase audit runner, markdown parser, and ROADMAP importer (stdlib only)."""

from __future__ import annotations

import datetime
import json
import os
import re
import subprocess
import sys
import threading
from pathlib import Path

from . import ROADMAP_SCRIPT, SKILL_ROOT, resolve_override
from .cli_models import (
    _sanitize_model_id,
    command_for_cli,
    detect_installed_clis,  # noqa: F401
    effective_audit_config,
    effective_roles,
    failover_candidates,
    git_exe,
)
from .git_ops import (
    _is_safe_worktree_path,
    is_git_repo,
)
from .parser import (
    RoadmapItem,
    _clean_display_title,
    _one_line,
    _split_file_loc_list,
    next_ticket_prefix_and_num,
    parse_roadmap,
    set_item_status,
)
from .runner import (
    _detached_popen_kwargs,
    _pid_is_alive,
    _start_timeout_timer,
    _stream_process_output,
    _terminate_pid,
    active_runs_info,
    spawn_agent_for_ticket,
)
from .storage import (
    _ensure_safe_target,
    _is_safe_contained_path,
    clamp_max_parallel,
    load_config,
    record_completion_time,
    roadmap_lock,
    runs_dir_for,
    save_config,
    user_state_dir_for,
    write_text_atomic,
)

def audit_log_path_for(roadmap_path: Path) -> Path:
    return runs_dir_for(roadmap_path) / "AUDIT.log"


def audit_active_path_for(roadmap_path: Path) -> Path:
    return user_state_dir_for(roadmap_path) / "runs" / "audit-active.json"


def active_audit_info(roadmap_path: Path) -> dict | None:
    ap = audit_active_path_for(roadmap_path)
    if not ap.exists() or ap.is_symlink():
        return None
    try:
        data = json.loads(ap.read_text(encoding="utf-8", errors="replace"))
        pid = int(data.get("pid", 0))
    except Exception:
        return None
    if pid > 0 and _pid_is_alive(pid):
        return data
    try:
        ap.unlink()
    except OSError:
        pass
    return None


def _audit_workflow_path() -> Path:
    return SKILL_ROOT / "audit" / "WORKFLOW.md"


def _audit_renderer_path() -> Path:
    return SKILL_ROOT / "audit" / "scripts" / "render_audit_html.py"


def _normalize_audit_mode(mode: str | None) -> str:
    m = str(mode or "readonly").strip().lower()
    return m if m in ("readonly", "bug-loop", "loop") else "readonly"


def _clamp_audit_max_passes(val: object, mode: str) -> int:
    if mode == "readonly":
        return 1
    default = 10 if mode == "bug-loop" else 3
    try:
        n = int(val) if val is not None and str(val).strip() != "" else default
    except (TypeError, ValueError):
        n = default
    return max(1, min(20, n))


def _ensure_audit_loop_worktree(repo_root: Path) -> tuple[Path, str] | None:
    """Create an isolated git worktree on a fresh audit/run-YYYY-MM-DD branch."""
    if not is_git_repo(repo_root):
        return None
    today = datetime.date.today().isoformat()
    base = f"audit/run-{today}"
    candidate = base
    suffix = 2
    while subprocess.run(
        [git_exe(), "-C", str(repo_root), "show-ref", "--verify", "--quiet", f"refs/heads/{candidate}"],
        check=False,
    ).returncode == 0:
        candidate = f"{base}-{suffix}"
        suffix += 1
    wt_name = candidate.replace("/", "-")
    wt = repo_root / ".roadmap" / "worktrees" / wt_name
    if not _is_safe_contained_path(wt, repo_root):
        return None
    wt.parent.mkdir(parents=True, exist_ok=True)
    res = subprocess.run(
        [git_exe(), "-C", str(repo_root), "worktree", "add", "-b", candidate, str(wt), "HEAD"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    if res.returncode != 0:
        return None
    return wt, candidate


def _audit_finding_signature(findings: list[dict], *, only_open: bool = False) -> tuple[tuple[str, str, str], ...]:
    rows = []
    for f in findings:
        if only_open and f.get("done"):
            continue
        rows.append((
            str(f.get("category") or "").strip().lower(),
            str(f.get("location") or "").strip().lower(),
            re.sub(r"\s+", " ", str(f.get("title") or "").strip().lower()),
        ))
    rows.sort()
    return tuple(rows)


_SCOPE_HEADINGS = {"bugs": "Bugs", "refactor": "Refactoring", "features": "Features"}


def _audit_report_is_clean(text: str, scope: list[str]) -> bool:
    """Whether a report without readable findings really says so, rather than being in a format we cannot read."""
    if re.search(r"^\s*[-*]\s+\[[ ~]\]", text, re.MULTILINE):
        return False
    sections = [(m[1].strip(), m[2].strip()) for m in re.finditer(r"^## (.+?)$(.*?)(?=^## |\Z)", text, re.MULTILINE | re.DOTALL)]
    for name in scope:
        bodies = [body for heading, body in sections if heading == _SCOPE_HEADINGS.get(name, name)]
        if not bodies or not all(re.fullmatch(r"[*_]*none found\.?[*_]*", body, re.IGNORECASE) for body in bodies):
            return False
    return bool(scope)


def _report_times(*roots: Path) -> dict[Path, int]:
    return {p: p.stat().st_mtime_ns for root in roots for p in (root / "docs" / "audits").glob("audit-*.md") if not p.is_symlink()}


def _report_written_since(before: dict[Path, int], target: Path, *roots: Path) -> Path | None:
    """The report this pass wrote. An older one says nothing about the code as it is now."""
    now = _report_times(*roots)
    fresh = [p for p in now if now[p] != before.get(p)]
    return target if target in fresh else max(fresh, key=lambda p: now[p], default=None)


def _next_audit_target_path(repo_root: Path) -> Path:
    today = datetime.date.today().isoformat()
    out_dir = repo_root / "docs" / "audits"
    target_file = out_dir / f"audit-{today}.md"
    suffix = 2
    while target_file.exists():
        target_file = out_dir / f"audit-{today}-{suffix}.md"
        suffix += 1
    return target_file


def _extract_readonly_audit_markdown(lines: list[str]) -> str | None:
    """Extract an audit markdown document emitted on stdout by a read-only sandboxed agent."""
    text = "\n".join(lines)
    m = re.search(r"<<<AUDIT_REPORT_START>>>\s*(.*?)\s*<<<AUDIT_REPORT_END>>>", text, re.S)
    if m and m.group(1).strip():
        return m.group(1).strip() + "\n"
    idx = text.find("# Codebase Audit")
    if idx != -1:
        candidate = text[idx:].strip()
        if any(h in candidate for h in ("## Bugs", "## Refactoring", "## Features")):
            return candidate + "\n"
    return None


def build_audit_prompt(
    roadmap_path: Path,
    scope: list[str],
    depth: str,
    focus: str = "",
    *,
    mode: str = "readonly",
    pass_num: int = 1,
    max_passes: int = 1,
    audit_branch: str | None = None,
    target_file: Path | None = None,
) -> str:
    repo_root = roadmap_path.resolve().parent
    wf_path = _audit_workflow_path()
    wf_text = wf_path.read_text(encoding="utf-8", errors="replace") if wf_path.exists() else ""
    if target_file is None:
        target_file = _next_audit_target_path(repo_root)
    rel_target = target_file.relative_to(repo_root) if target_file.is_relative_to(repo_root) else target_file
    norm_mode = _normalize_audit_mode(mode)
    scope_csv = ", ".join(scope) if scope else "bugs, refactor"
    focus_line = focus.strip() or "full audit"

    if norm_mode == "readonly":
        header = (
            f"You are running a standalone READ-ONLY codebase audit on: {repo_root}\n"
            f"Mode: readonly\n"
            f"Scope: {scope_csv}\n"
            f"Depth: {depth}\n"
            f"Focus: {focus_line}\n"
            f"Output file: {rel_target} (absolute: {target_file})\n\n"
            "STRICT RULES:\n"
            "- Do NOT edit any production source files, do NOT run git commit or git push.\n"
            "- Because this audit runs in a read-only sandbox where file writes are disabled, print the complete final audit markdown document between exact markers `<<<AUDIT_REPORT_START>>>` and `<<<AUDIT_REPORT_END>>>` on stdout (the runner will write it safely to the Output file path above).\n"
            "- Keep each finding title concise and human-readable with NO file paths or line numbers in the title (put paths on the 📍 line instead).\n"
            "- Under each finding, optionally include `Story: As a <user>, I want <goal> so I can <outcome>.`, `Verify: <repro or test command>`, and `Guardrails: <invariant not to break>`.\n"
            "- Print clear phase progress lines (=== Phase 0: Security ===, === Phase 1: Reconnaissance ===, === Phase 2: Synthesis ===, === Phase 3: Report ===) as you work.\n"
            "- Do NOT ask interactive questions; complete autonomously and exit 0.\n\n"
        )
    else:
        branch_line = f"Audit branch: {audit_branch}\n" if audit_branch else ""
        header = (
            f"You are running pass {pass_num} of {max_passes} of an autonomous codebase audit convergence loop on: {repo_root}\n"
            f"Mode: {norm_mode}\n"
            f"Scope: {scope_csv}\n"
            f"Depth: {depth}\n"
            f"Focus: {focus_line}\n"
            + branch_line
            + f"Output file: {rel_target} (absolute: {target_file})\n\n"
            "STRICT LOOP RULES:\n"
            "- Run fresh Phases 0-3 reconnaissance on the CURRENT codebase state and write the pass audit markdown file at the Output file path above.\n"
            "- If Phase 2 finds ZERO surviving in-scope findings, write `None found.` under the in-scope section and exit 0 immediately (signals convergence).\n"
            "- Otherwise execute Phase 4: fix every surviving in-scope finding in priority order (P0 -> P3), verify with the project's test/lint/build command, make one local git commit per finding on the audit branch, and immediately mark each fixed finding `- [x]` with `↳ Fixed: <summary> (<sha>)` in the Output file.\n"
            "- NEVER run `git push`. Leave commits local on the audit branch for human review.\n"
            "- Keep each finding title concise and human-readable with NO file paths or line numbers in the title.\n"
            "- Print clear phase progress lines (=== Phase 0: Security ===, === Phase 1: Reconnaissance ===, === Phase 2: Synthesis ===, === Phase 3: Report ===, === Phase 4: Remediation ===) as you work.\n"
            "- Do NOT ask interactive questions; complete this pass autonomously and exit 0.\n\n"
        )
    return header + wf_text


_AUDIT_ITEM_RE = re.compile(
    r"^\s*-\s+\[(?P<done>[ ~xX])\]\s+"
    r"(?:~~\s*)?"
    r"\*\*\[(?P<num>\d+)\]\s+\[(?P<sev>P[0-3])\]\s+(?P<cat>[^*]+?)\*\*"
    r"\s*(?:—|--|-)\s*"
    r"(?:~~\s*)?"
    r"(?P<title>.+?)"
    r"(?:\s*~~)?(?:\s+\*\*COMPLETED\s+(?P<completed>[^*]+)\*\*)?\s*$"
)


def parse_audit_markdown_file(md_path: Path, repo_root: Path) -> dict:
    text = md_path.read_text(encoding="utf-8", errors="replace")
    title = md_path.stem
    focus = ""
    quick_banner = ""
    current_section: str | None = None
    current_item: dict | None = None
    explainers: list[str] = []
    findings: list[dict] = []

    def flush() -> None:
        nonlocal current_item, explainers
        if current_item is None:
            return
        if explainers:
            current_item["what"] = explainers[0]
        if len(explainers) > 1:
            current_item["why"] = " ".join(explainers[1:])
        findings.append(current_item)
        current_item = None
        explainers = []

    for raw in text.splitlines():
        s = raw.strip()
        if s.startswith("# ") and title == md_path.stem:
            title = s[2:].strip()
            continue
        if s.startswith("Quick run (--quick):") and current_section is None:
            quick_banner = s
            continue
        if s.startswith("Focus:") and current_section is None:
            focus = s[len("Focus:"):].strip()
            continue
        if s.startswith("## "):
            flush()
            h = s[3:].strip()
            current_section = h if h in ("Bugs", "Refactoring", "Features") else None
            continue
        if current_section is None:
            continue
        m = _AUDIT_ITEM_RE.match(raw)
        if m:
            flush()
            done_ch = m.group("done")
            is_done = done_ch.lower() == "x" or bool(m.group("completed"))
            current_item = {
                "num": int(m.group("num")),
                "sev": m.group("sev"),
                "section": current_section,
                "category": m.group("cat").strip(),
                "title": m.group("title").strip(),
                "done": is_done,
                "in_progress": (done_ch == "~") and not is_done,
                "story": "",
                "what": "",
                "why": "",
                "verify": "",
                "guardrails": "",
                "location": "",
                "fixed_note": "",
                "fix_sha": "",
                "blocked_note": "",
            }
            continue
        if current_item is not None and s:
            if s.startswith("📍"):
                current_item["location"] = s.lstrip("📍").strip()
            elif s.startswith("↳"):
                note = s.lstrip("↳").strip()
                m_fix = re.match(r"^Fixed\s*:\s*(.+)$", note, re.IGNORECASE)
                m_blk = re.match(r"^Blocked\s*:\s*(.+)$", note, re.IGNORECASE)
                if m_fix:
                    current_item["fixed_note"] = m_fix.group(1).strip()
                    m_sha = re.search(r"\b([0-9a-f]{7,40})\b", current_item["fixed_note"], re.IGNORECASE)
                    if m_sha:
                        current_item["fix_sha"] = m_sha.group(1)
                elif m_blk:
                    current_item["blocked_note"] = m_blk.group(1).strip()
            elif re.match(r"^(?:\*\*)?Story:(?:\*\*)?\s*", s, re.IGNORECASE):
                current_item["story"] = re.sub(r"^(?:\*\*)?Story:(?:\*\*)?\s*", "", s, flags=re.IGNORECASE).strip()
            elif re.match(r"^(?:\*\*)?Verify:(?:\*\*)?\s*", s, re.IGNORECASE):
                current_item["verify"] = re.sub(r"^(?:\*\*)?Verify:(?:\*\*)?\s*", "", s, flags=re.IGNORECASE).strip()
            elif re.match(r"^(?:\*\*)?(?:Guardrails?|Do Not Break):(?:\*\*)?\s*", s, re.IGNORECASE):
                current_item["guardrails"] = re.sub(r"^(?:\*\*)?(?:Guardrails?|Do Not Break):(?:\*\*)?\s*", "", s, flags=re.IGNORECASE).strip()
            else:
                clean = s[2:-2].strip() if (s.startswith("~~") and s.endswith("~~") and len(s) >= 4) else s
                explainers.append(clean)
    flush()
    counts = {"P0": 0, "P1": 0, "P2": 0, "P3": 0, "total": len(findings)}
    for f in findings:
        if f["sev"] in counts:
            counts[f["sev"]] += 1
    html_path = md_path.with_suffix(".html")
    try:
        rel_file = md_path.relative_to(repo_root).as_posix()
    except ValueError:
        rel_file = str(md_path)
    repo_name = repo_root.name
    if repo_name and repo_name.lower() not in title.lower():
        title = f"{repo_name} — {title}"
    return {
        "exists": True,
        "file": rel_file,
        "repo_name": repo_name,
        "html_exists": html_path.exists() and not html_path.is_symlink(),
        "title": title,
        "focus": focus,
        "quick_banner": quick_banner,
        "counts": counts,
        "findings": findings,
    }


def _audits_dir_for(roadmap_path: Path) -> Path:
    return roadmap_path.resolve().parent / "docs" / "audits"


def list_audit_reports(roadmap_path: Path) -> list[dict]:
    repo_root = roadmap_path.resolve().parent
    audits_dir = _audits_dir_for(roadmap_path)
    if not audits_dir.exists() or not _is_safe_contained_path(audits_dir, repo_root):
        return []
    files = [
        p for p in audits_dir.glob("*.md")
        if p.is_file() and not p.is_symlink() and _is_safe_contained_path(p, audits_dir)
    ]
    files.sort(key=lambda p: (p.stat().st_mtime, p.name), reverse=True)
    out: list[dict] = []
    for p in files:
        try:
            st = p.stat()
        except OSError:
            continue
        hp = p.with_suffix(".html")
        out.append({
            "file": p.relative_to(repo_root).as_posix(),
            "name": p.name,
            "html_exists": hp.exists() and not hp.is_symlink(),
            "size": st.st_size,
            "mtime": int(st.st_mtime),
            "is_audit_report": p.name.startswith("audit-"),
        })
    return out


def resolve_audit_md_path(roadmap_path: Path, rel_file: str | None = None) -> Path | None:
    if not rel_file:
        return latest_audit_md_path(roadmap_path)
    repo_root = roadmap_path.resolve().parent
    audits_dir = _audits_dir_for(roadmap_path)
    if not audits_dir.exists() or not _is_safe_contained_path(audits_dir, repo_root):
        return None
    cand = (repo_root / rel_file.strip()).resolve()
    if (
        cand.suffix.lower() == ".md"
        and cand.is_file()
        and not cand.is_symlink()
        and _is_safe_contained_path(cand, audits_dir)
        and _is_safe_contained_path(cand, repo_root)
    ):
        return cand
    return None


def latest_audit_md_path(roadmap_path: Path) -> Path | None:
    repo_root = roadmap_path.resolve().parent
    audits_dir = _audits_dir_for(roadmap_path)
    if not audits_dir.exists() or not _is_safe_contained_path(audits_dir, repo_root):
        return None
    files = [
        p for p in audits_dir.glob("audit-*.md")
        if p.is_file() and _is_safe_contained_path(p, repo_root)
    ]
    if not files:
        return None
    files.sort(key=lambda p: (p.stat().st_mtime, p.name), reverse=True)
    return files[0]


def previous_audit_md_path(roadmap_path: Path, exclude: Path | None = None) -> Path | None:
    repo_root = roadmap_path.resolve().parent
    audits_dir = _audits_dir_for(roadmap_path)
    if not audits_dir.exists() or not _is_safe_contained_path(audits_dir, repo_root):
        return None
    excluded = exclude.resolve() if exclude else None
    files = [
        p for p in audits_dir.glob("audit-*.md")
        if p.is_file() and _is_safe_contained_path(p, repo_root) and (excluded is None or p.resolve() != excluded)
    ]
    if not files:
        return None
    files.sort(key=lambda p: (p.stat().st_mtime, p.name), reverse=True)
    return files[0]


def parse_latest_audit(roadmap_path: Path, rel_file: str | None = None) -> dict:
    repo_root = roadmap_path.resolve().parent
    reports = list_audit_reports(roadmap_path)
    target = resolve_audit_md_path(roadmap_path, rel_file)
    if not target:
        return {
            "exists": False,
            "file": "",
            "html_exists": False,
            "title": "",
            "focus": "",
            "quick_banner": "",
            "counts": {"P0": 0, "P1": 0, "P2": 0, "P3": 0, "total": 0},
            "findings": [],
            "reports": reports,
        }
    parsed = parse_audit_markdown_file(target, repo_root)
    parsed["reports"] = reports
    return parsed


def delete_audit_report(roadmap_path: Path, rel_file: str) -> tuple[bool, str, list[str]]:
    if active_audit_info(roadmap_path):
        return False, "Cannot delete audit reports while an audit is running.", []
    repo_root = roadmap_path.resolve().parent
    audits_dir = _audits_dir_for(roadmap_path)
    if not audits_dir.exists() or not _is_safe_contained_path(audits_dir, repo_root):
        return False, "No docs/audits directory found.", []
    raw = (rel_file or "").strip()
    if not raw:
        return False, "Missing audit report path.", []
    target = (repo_root / raw).resolve()
    if target.suffix.lower() not in (".md", ".html") or not _is_safe_contained_path(target, audits_dir):
        return False, "Invalid audit report path.", []
    stem = target.stem
    candidates = [audits_dir / f"{stem}{ext}" for ext in (".md", ".html", ".json", ".live.js")]
    deleted: list[str] = []
    for cand in candidates:
        if cand.exists() and cand.is_file() and not cand.is_symlink() and _is_safe_contained_path(cand, audits_dir):
            try:
                cand.unlink()
                deleted.append(cand.relative_to(repo_root).as_posix())
            except OSError:
                pass
    if not deleted:
        return False, "Audit report not found.", []
    # Clear AUDIT.log when no audit reports remain so the console starts clean
    if not latest_audit_md_path(roadmap_path):
        lp = audit_log_path_for(roadmap_path)
        if lp.exists() and lp.is_file() and not lp.is_symlink() and _is_safe_contained_path(lp, repo_root):
            try:
                lp.unlink()
                deleted.append(lp.relative_to(repo_root).as_posix())
            except OSError:
                pass
    return True, f"Deleted {len(deleted)} audit file(s).", deleted


def delete_all_audit_reports(roadmap_path: Path) -> tuple[bool, str, list[str]]:
    if active_audit_info(roadmap_path):
        return False, "Cannot delete audit reports while an audit is running.", []
    repo_root = roadmap_path.resolve().parent
    audits_dir = _audits_dir_for(roadmap_path)
    deleted: list[str] = []
    if audits_dir.exists() and _is_safe_contained_path(audits_dir, repo_root):
        for cand in sorted(audits_dir.iterdir()):
            if (
                cand.is_file()
                and not cand.is_symlink()
                and (cand.suffix.lower() in (".md", ".html", ".json") or cand.name.lower().endswith(".live.js"))
                and _is_safe_contained_path(cand, audits_dir)
            ):
                try:
                    cand.unlink()
                    deleted.append(cand.relative_to(repo_root).as_posix())
                except OSError:
                    pass
    lp = audit_log_path_for(roadmap_path)
    if lp.exists() and lp.is_file() and not lp.is_symlink() and _is_safe_contained_path(lp, repo_root):
        try:
            lp.unlink()
            deleted.append(lp.relative_to(repo_root).as_posix())
        except OSError:
            pass
    if not deleted:
        return False, "No audit reports found to delete.", []
    return True, f"Deleted {len(deleted)} audit file(s).", deleted
from .backlog_ops import (  # noqa: F401
    _apply_dependency_edges,
    _append_depends_to_line,
    _build_stale_summary,
    _choose_enrichment_cli,
    _extract_json_with_key,
    _extract_ticket_file_refs,
    _extract_ticket_paths,
    _git_output,
    _is_title_only_item,
    _repo_context_snippet,
    _run_planner_llm_json,
    _ticket_build_phase,
    _worktree_is_dirty,
    apply_ticket_enrichments,
    auto_enrich_ticket_if_bare,
    check_stale_tickets,
    check_stale_tickets_llm,
    draft_ticket_enrichments,
    find_thin_tickets,
    resequence_backlog_dependencies,
    resequence_backlog_llm,
)

def _insert_block_before_heading(lines: list[str], block_lines: list[str], heading_re: str) -> None:
    insert_idx = len(lines)
    for idx, ln in enumerate(lines):
        if re.match(heading_re, ln.strip(), re.IGNORECASE):
            insert_idx = idx
            break
    lines[insert_idx:insert_idx] = block_lines + [""]


def _next_audit_ticket_prefix_and_num(items: list[RoadmapItem], repo_root: Path) -> tuple[str, int, int]:
    """Return (prefix, max_num, zero_pad) using the repo's dominant ticket ID pattern."""
    return next_ticket_prefix_and_num(items, repo_root, min_pad=2)


def _format_audit_ticket_lines(f: dict, nid: str, *, status: str, date_tag: str, today: str, fallback_sha: str) -> list[str]:
    clean_title, title_locs = _clean_display_title(f["title"])
    sha = (f.get("fix_sha") or fallback_sha or "").strip()
    stamp = f" ({today}, {sha[:7]})" if sha else f" ({today})"
    mark = "x" if status == "done" else ("!" if status == "blocked" else " ")
    suffix = stamp if status == "done" else ""
    out: list[str] = [f"- [{mark}] `{nid}` [{f['sev']} {f['category']}]{date_tag} {clean_title}{suffix}"]
    if f.get("story"):
        out.append(f"  - **Story:** {f['story']}")
    if f.get("what"):
        out.append(f"  - **Technical Context:** {f['what']}")
    if f.get("why"):
        out.append(f"  - Impact: {f['why']}")
    all_locs: list[str] = []
    seen_locs: set[str] = set()
    for loc_tok in _split_file_loc_list(_one_line(f.get("location") or "")) + title_locs:
        if loc_tok.lower() not in seen_locs:
            all_locs.append(loc_tok)
            seen_locs.add(loc_tok.lower())
    if all_locs:
        out.append("  - **Files:** " + ", ".join(f"`{loc_tok}`" for loc_tok in all_locs))
    if f.get("verify"):
        out.append(f"  - **Verify:** {f['verify']}")
    if f.get("guardrails"):
        out.append(f"  - **Guardrails:** {f['guardrails']}")
    if status == "done":
        comp_sum = (f.get("fixed_note") or "").strip() or f"Fixed {clean_title} in audit loop"
        comp_sum = " ".join(comp_sum.split())
        out.append(f"  - **Completed:** {comp_sum}{stamp}")
    elif status == "blocked":
        blk = " ".join((f.get("blocked_note") or "Needs manual resolution from audit loop").split())
        out.append(f"  - **Blocked:** {blk}")
        out.append("    - **To resolve:** Review the finding in docs/audits, apply the fix, and re-run verification.")
    return out


def sync_audit_loop_findings_to_roadmap(
    roadmap_path: Path,
    findings: list[dict],
    *,
    rel_file: str = "",
    include_open: bool = False,
) -> dict:
    """Record audit-loop fixed bugs as Done (- [x]) and final unfixed survivors as To Do/Blocked in ROADMAP.md."""
    if roadmap_path.is_symlink():
        return {"ok": False, "error": "Refusing to modify symlinked ROADMAP.md", "applied": [], "count": 0, "errors": []}
    resolved_rm = roadmap_path.resolve()
    if not resolved_rm.exists():
        return {"fixed": [], "open": [], "committed": False}
    repo_root = resolved_rm.parent
    today = datetime.date.today().isoformat()
    head_sha = _git_output(repo_root, ["rev-parse", "--short", "HEAD"]).strip() if is_git_repo(repo_root) else ""

    with roadmap_lock(resolved_rm):
        items = parse_roadmap(resolved_rm)
        open_titles = {_norm_audit_title(it.title) for it in items if it.title and it.status not in _CLOSED_STATUSES}
        all_titles = open_titles | {_norm_audit_title(it.title) for it in items if it.title}
        added: set[tuple[str, str]] = set()
        selected: list[tuple[dict, str]] = []
        for f in findings:
            is_fixed = bool(f.get("done"))
            if not is_fixed and not include_open:
                continue
            ct = _norm_audit_title(str(f.get("title") or ""))
            key = (ct, str(f.get("location") or ""))
            # An open finding that matches a finished ticket has come back, so it gets a new one.
            if not ct or key in added or ct in (all_titles if is_fixed else open_titles):
                continue
            added.add(key)
            st = "done" if is_fixed else ("blocked" if f.get("blocked_note") else "todo")
            selected.append((f, st))

        if not selected:
            return {"fixed": [], "open": [], "committed": False}

        prefix, max_num, pad = _next_audit_ticket_prefix_and_num(items, repo_root)
        date_tag = f" [Audit Loop {today}]"
        new_lines_block: list[str] = []
        fixed_ids: list[str] = []
        open_ids: list[str] = []

        for f, st in selected:
            max_num += 1
            nid = f"{prefix}-{max_num:0{pad}d}"
            if st == "done":
                fixed_ids.append(nid)
                record_completion_time(resolved_rm, nid)
            else:
                open_ids.append(nid)
            new_lines_block.extend(
                _format_audit_ticket_lines(f, nid, status=st, date_tag=date_tag, today=today, fallback_sha=head_sha)
            )

        lines = resolved_rm.read_text(encoding="utf-8").splitlines()
        epic_header = f"### [Epic] Audit Loop Remediation ({today})"
        existing_epic_idx = next(
            (idx for idx, ln in enumerate(lines) if ln.strip() == epic_header or ln.strip().startswith(f"{epic_header} (")),
            None,
        )
        if existing_epic_idx is not None:
            insert_at = existing_epic_idx + 1
            while insert_at < len(lines) and not re.match(r"^#{2,3}\s+", lines[insert_at].strip()):
                insert_at += 1
            lines[insert_at:insert_at] = new_lines_block
        else:
            block = [f"\n{epic_header}" + (f" ({rel_file})" if rel_file else "")] + new_lines_block
            _insert_block_before_heading(lines, block, r"^##\s+(Later|Shipped)\b")

        write_text_atomic(resolved_rm, "\n".join(lines) + "\n")

        committed = False
        if is_git_repo(repo_root):
            try:
                rel_rm = resolved_rm.relative_to(repo_root).as_posix()
            except ValueError:
                rel_rm = resolved_rm.name
            ls_chk = subprocess.run(
                [git_exe(), "-C", str(repo_root), "ls-files", "--error-unmatch", "--", rel_rm],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
            if ls_chk.returncode == 0:
                c_res = subprocess.run(
                    [git_exe(), "-C", str(repo_root), "commit", "-o", "-m", f"chore(roadmap): record audit loop findings ({len(fixed_ids)} fixed, {len(open_ids)} open)", "--", rel_rm],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                )
                committed = c_res.returncode == 0

    return {"fixed": fixed_ids, "open": open_ids, "committed": committed}


_AUDIT_SEV_ORDER = {"P0": 0, "P1": 1, "P2": 2, "P3": 3}


def _norm_audit_title(title: str) -> str:
    """Reduce a finding or ticket title to its words, so the same problem compares equal in both files."""
    t = re.sub(r"\[[^\]]*\]", "", str(title or "").replace("~~", "")).strip()
    t = re.sub(r"\s*\(\d{4}-\d{2}-\d{2}(?:,\s*[0-9a-f]{7,40})?\)\s*$", "", t)
    return " ".join(_clean_display_title(t)[0].lower().split())


_CLOSED_STATUSES = ("done", "archived")


def import_audit_findings_to_roadmap(
    roadmap_path: Path,
    finding_nums: list[int],
    rel_file: str | None = None,
    *,
    auto_resequence: bool = True,
) -> list[str]:
    latest = parse_latest_audit(roadmap_path, rel_file=rel_file)
    if not latest.get("exists"):
        return []
    wanted = {int(n) for n in finding_nums}
    with roadmap_lock(roadmap_path):
        items = parse_roadmap(roadmap_path)
        # A finding that matches a finished ticket has come back, so it gets a new one.
        existing_titles = {_norm_audit_title(it.title) for it in items if it.title and it.status not in _CLOSED_STATUSES}
        selected = []
        for f in latest["findings"]:
            if int(f["num"]) not in wanted or f.get("done"):
                continue
            clean_f = _norm_audit_title(f.get("title") or "")
            if not clean_f or clean_f in existing_titles:
                continue
            selected.append(f)
        if not selected:
            return []
        prefix, max_num, pad = _next_audit_ticket_prefix_and_num(items, roadmap_path.resolve().parent)
        new_ids: list[str] = []
        m_date = re.search(r"audit-(\d{4}-\d{2}-\d{2}(?:-\d+)?)\.md$", str(latest.get("file", "")), re.IGNORECASE)
        audit_date_tag = f" [Audit {m_date.group(1)}]" if m_date else f" [Audit {datetime.date.today().isoformat()}]"

        content = roadmap_path.read_text(encoding="utf-8")
        lines = content.splitlines()
        has_next_section = any(re.match(r"^##\s+Next\b", ln.strip(), re.IGNORECASE) for ln in lines)

        now_selected = [f for f in selected if f.get("sev") in ("P0", "P1") or not has_next_section]
        next_selected = [f for f in selected if f not in now_selected]

        def format_findings(group: list[dict], heading: str) -> list[str]:
            nonlocal max_num
            out: list[str] = [f"\n### [Epic] {heading} ({latest['file']})"]
            for f in group:
                max_num += 1
                nid = f"{prefix}-{max_num:0{pad}d}"
                new_ids.append(nid)
                clean_title, title_locs = _clean_display_title(f["title"])
                clean_title = re.sub(r"\[[^\]]*\]", "", _one_line(clean_title)).strip()
                clean_cat = re.sub(r"[\[\]]+", "", _one_line(f.get("category") or "")).strip() or "Bug"
                clean_sev = re.sub(r"[^A-Za-z0-9]+", "", str(f.get("sev") or "P2")) or "P2"
                out.append(f"- [ ] `{nid}` [{clean_sev} {clean_cat}]{audit_date_tag} {clean_title}")
                if f.get("story"):
                    out.append(f"  - **Story:** {_one_line(f['story'])}")
                if f.get("what"):
                    out.append(f"  - **Technical Context:** {_one_line(f['what'])}")
                if f.get("why"):
                    out.append(f"  - Impact: {_one_line(f['why'])}")
                all_locs: list[str] = []
                seen_locs: set[str] = set()
                for loc_tok in _split_file_loc_list(_one_line(f.get("location") or "")) + title_locs:
                    if loc_tok.lower() not in seen_locs:
                        all_locs.append(loc_tok)
                        seen_locs.add(loc_tok.lower())
                if all_locs:
                    out.append("  - **Files:** " + ", ".join(f"`{loc_tok}`" for loc_tok in all_locs))
                if f.get("verify"):
                    out.append(f"  - **Verify:** {_one_line(f['verify'])}")
                if f.get("guardrails"):
                    out.append(f"  - **Guardrails:** {_one_line(f['guardrails'])}")
            return out

        if now_selected:
            now_block = format_findings(now_selected, "Codebase Audit Remediation")
            _insert_block_before_heading(lines, now_block, r"^##\s+(Next|Later)\b")
        if next_selected:
            next_block = format_findings(next_selected, "Codebase Audit Remediation — P2/P3")
            _insert_block_before_heading(lines, next_block, r"^##\s+(Later|Shipped)\b")

        write_text_atomic(roadmap_path, "\n".join(lines) + "\n", allowed_root=roadmap_path.resolve().parent)
    # Auto-wire safe file/module dependency edges so imported tickets respect build order
    if auto_resequence:
        resequence_backlog_dependencies(roadmap_path)
    return new_ids


def run_audit_sequence(
    roadmap_path: Path,
    *,
    rel_file: str | None = None,
    nums: list[int] | None = None,
) -> dict:
    """Ensure open audit findings are on ROADMAP.md, chain them in priority order, enable Auto-Chain, and start the first ready ticket."""
    latest = parse_latest_audit(roadmap_path, rel_file=rel_file)
    if not latest.get("exists"):
        return {"ok": False, "error": "No audit report found."}
    wanted = {int(n) for n in nums} if nums else None
    open_findings = [
        f for f in latest["findings"]
        if not f.get("done") and (wanted is None or int(f["num"]) in wanted)
    ]
    if not open_findings:
        return {"ok": False, "error": "No open findings selected in this audit report."}

    ordered_findings = sorted(
        open_findings,
        key=lambda f: (_AUDIT_SEV_ORDER.get(str(f.get("sev", "")).upper(), 9), int(f.get("num", 0))),
    )
    target_rel = latest.get("file") or rel_file
    added = import_audit_findings_to_roadmap(
        roadmap_path,
        [int(f["num"]) for f in ordered_findings],
        rel_file=target_rel,
        auto_resequence=False,
    )

    items = parse_roadmap(roadmap_path)
    open_items = [it for it in items if it.status in ("todo", "in_progress")]
    matched: list[RoadmapItem] = []
    seen_ids: set[str] = set()
    for f in ordered_findings:
        cf = _norm_audit_title(f.get("title") or "")
        if not cf:
            continue
        for it in open_items:
            uid = it.id.upper()
            if uid in seen_ids:
                continue
            ct = _norm_audit_title(it.title)
            if cf == ct:
                matched.append(it)
                seen_ids.add(uid)
                break

    if not matched:
        return {"ok": False, "error": "All matching audit tickets are already Done, Blocked, Parked, or Archived."}

    seq_pairs = [
        (matched[i].id, matched[i - 1].id, f"Audit sequence ({target_rel or 'audit'})")
        for i in range(1, len(matched))
    ]
    edges_added = _apply_dependency_edges(roadmap_path, seq_pairs) if seq_pairs else []

    cfg = save_config(roadmap_path, {"auto_start_chain": True})
    refreshed = {it.id.upper(): it for it in parse_roadmap(roadmap_path)}
    seq_items = [refreshed[it.id.upper()] for it in matched if it.id.upper() in refreshed]

    def _has_open_prereqs(it: RoadmapItem) -> bool:
        return any(
            dep_u in refreshed and refreshed[dep_u].status not in ("done", "archived")
            for dep_u in (d.upper() for d in it.depends_on)
        )

    def _is_owner_gated_item(it: RoadmapItem) -> bool:
        return any(t.strip().lower() in ("owner-gated", "owner", "manual") for t in (it.tags or []))

    first_ready = next(
        (it for it in seq_items if not _has_open_prereqs(it) and not _is_owner_gated_item(it)),
        None,
    )

    roles = effective_roles(cfg)
    has_agent = any(roles.get(r, "none") != "none" for r in ("planner", "builder", "tester"))
    max_p = clamp_max_parallel(cfg.get("max_parallel", 1)) if cfg.get("worktrees", True) else 1
    running = active_runs_info(roadmap_path)
    already_here = bool(first_ready and any(str(ex.get("id", "")).upper() == first_ready.id.upper() for ex in running))

    run_info = None
    if first_ready and already_here:
        run_info = next(ex for ex in running if str(ex.get("id", "")).upper() == first_ready.id.upper())
    elif first_ready and has_agent and len(running) < max_p:
        prev_status = first_ready.status
        if prev_status != "in_progress":
            with roadmap_lock(roadmap_path):
                set_item_status(roadmap_path, first_ready.id, "in_progress", None, None)
        _spawn_fn = resolve_override("spawn_agent_for_ticket", spawn_agent_for_ticket)
        run_info = _spawn_fn(roadmap_path, first_ready)
        if not run_info and prev_status != "in_progress":
            with roadmap_lock(roadmap_path):
                set_item_status(roadmap_path, first_ready.id, prev_status, None, None)

    chained_ids = [it.id for it in seq_items]
    added_note = f"Added {len(added)} new ticket(s), c" if added else "C"
    if run_info and first_ready:
        msg = f"{added_note}hained {len(chained_ids)} ticket(s) in sequence and started {first_ready.id}."
    elif not first_ready:
        msg = f"{added_note}hained {len(chained_ids)} ticket(s) in sequence and enabled Auto-Chain (no unblocked non-owner-gated ticket ready to auto-start)."
    elif not has_agent:
        msg = f"{added_note}hained {len(chained_ids)} ticket(s) in sequence and enabled Auto-Chain (configure an agent CLI in Agents to auto-run)."
    else:
        msg = f"{added_note}hained {len(chained_ids)} ticket(s) in sequence and enabled Auto-Chain ({first_ready.id} queued behind active run)."

    return {
        "ok": True,
        "file": target_rel or "",
        "added": added,
        "chained_ids": chained_ids,
        "edges_added": edges_added,
        "started": bool(run_info),
        "started_id": first_ready.id if (run_info and first_ready) else "",
        "target_id": first_ready.id if first_ready else "",
        "stage": run_info.get("stage") if run_info else None,
        "agent": run_info.get("agent") if run_info else None,
        "message": msg,
    }


def _resolve_default_branch(repo_root: Path) -> str | None:
    if not is_git_repo(repo_root):
        return None
    sym = _git_output(repo_root, ["symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD"]).strip()
    if sym.startswith("origin/"):
        cand = sym[len("origin/"):].strip()
        if cand and not cand.startswith("-") and not any(ch.isspace() for ch in cand):
            chk = subprocess.run(
                [git_exe(), "-C", str(repo_root), "show-ref", "--verify", "--quiet", f"refs/heads/{cand}"],
                check=False,
            )
            if chk.returncode == 0:
                return cand
    for cand in ("main", "master"):
        chk = subprocess.run(
            [git_exe(), "-C", str(repo_root), "show-ref", "--verify", "--quiet", f"refs/heads/{cand}"],
            check=False,
        )
        if chk.returncode == 0:
            return cand
    return None


def get_audit_branch_status(roadmap_path: Path) -> dict:
    """Inspect the latest local audit/run-* branch relative to the default branch."""
    repo_root = roadmap_path.resolve().parent
    empty = {
        "exists": False,
        "branch": "",
        "default_branch": "",
        "ahead": 0,
        "dirty": False,
        "has_origin": False,
    }
    if not is_git_repo(repo_root):
        return empty
    default_branch = _resolve_default_branch(repo_root) or "main"
    cur_branch = _git_output(repo_root, ["rev-parse", "--abbrev-ref", "HEAD"]).strip()
    audit_branch = ""
    if cur_branch.startswith("audit/run-"):
        audit_branch = cur_branch
    else:
        listed = _git_output(
            repo_root,
            ["branch", "--list", "audit/run-*", "--sort=-committerdate", "--format=%(refname:short)"],
        ).splitlines()
        for ln in listed:
            b = ln.strip()
            if b.startswith("audit/run-"):
                audit_branch = b
                break
    if not audit_branch:
        return empty
    ahead_raw = _git_output(repo_root, ["rev-list", "--count", f"{default_branch}..{audit_branch}"]).strip()
    try:
        ahead = int(ahead_raw)
    except ValueError:
        ahead = 0
    dirty = False
    if cur_branch == audit_branch:
        dirty = bool(_git_output(repo_root, ["status", "--porcelain"]).strip())
    has_origin = subprocess.run(
        [git_exe(), "-C", str(repo_root), "remote", "get-url", "origin"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    ).returncode == 0
    return {
        "exists": True,
        "branch": audit_branch,
        "default_branch": default_branch,
        "ahead": ahead,
        "dirty": dirty,
        "has_origin": has_origin,
    }


def _set_aside_report_copies(repo_root: Path, branch: str) -> dict[Path, bytes]:
    """Take away the loop's untracked report copies that the branch also holds, or git refuses the merge.

    Returns what was removed, so a failed merge can put it back.
    """
    folder = ["--", "docs/audits"]
    untracked = set(_git_output(repo_root, ["ls-files", "--others", "-z", *folder]).split("\0"))
    in_branch = set(_git_output(repo_root, ["ls-tree", "-r", "--name-only", "-z", branch, *folder]).split("\0"))
    removed: dict[Path, bytes] = {}
    for rel in (untracked & in_branch) - {""}:
        path = repo_root / rel
        if not re.fullmatch(r"audit-[\w-]+\.(md|html|live\.js)", path.name) or path.is_symlink() or not _is_safe_contained_path(path, repo_root):
            continue
        # A report that differs may hold something the branch lacks. Leave it, and let git refuse.
        # The page beside it is only drawn from the report.
        same = subprocess.run([git_exe(), "-C", str(repo_root), "show", f"{branch}:{rel}"], capture_output=True, check=False)
        content = path.read_bytes()
        if same.returncode != 0 or (path.suffix == ".md" and same.stdout.replace(b"\r\n", b"\n") != content.replace(b"\r\n", b"\n")):
            continue
        path.unlink()
        removed[path] = content
    return removed


def merge_and_push_audit_branch(
    roadmap_path: Path,
    branch: str | None = None,
    *,
    push: bool = True,
) -> dict:
    """Merge an audit/run-* branch into the default branch, optionally push to origin, and delete the audit branch."""
    repo_root = roadmap_path.resolve().parent
    if not is_git_repo(repo_root):
        return {"ok": False, "error": "Not a git repository."}
    st = get_audit_branch_status(roadmap_path)
    target_branch = (branch or st.get("branch") or "").strip()
    if not target_branch or not target_branch.startswith("audit/run-"):
        return {"ok": False, "error": "No audit/run-* branch found to merge."}
    if subprocess.run(
        [git_exe(), "-C", str(repo_root), "show-ref", "--verify", "--quiet", f"refs/heads/{target_branch}"],
        check=False,
    ).returncode != 0:
        return {"ok": False, "error": f"Audit branch '{target_branch}' does not exist."}

    default_branch = _resolve_default_branch(repo_root)
    if not default_branch:
        return {"ok": False, "error": "Could not determine default branch (main/master)."}
    if target_branch == default_branch:
        return {"ok": False, "error": "Audit branch cannot be the default branch."}

    with roadmap_lock(roadmap_path):
        cur_branch = _git_output(repo_root, ["rev-parse", "--abbrev-ref", "HEAD"]).strip()
        # Never commit the lock held right now: Windows cannot read it, or check out a branch that lacks it.
        leftovers = ["--", ".", ":(exclude).roadmap/merge.lock"]
        if cur_branch == target_branch and _git_output(repo_root, ["status", "--porcelain", "-uall", *leftovers]).strip():
            subprocess.run([git_exe(), "-C", str(repo_root), "add", "-A", *leftovers], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            c_res = subprocess.run(
                [git_exe(), "-C", str(repo_root), "commit", "-m", f"chore(audit): save audit artifacts from {target_branch}"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True, encoding="utf-8", errors="replace",
                check=False,
            )
            if c_res.returncode != 0:
                err = (c_res.stderr or c_res.stdout or "git commit failed").strip()
                return {"ok": False, "error": f"Could not commit remaining changes on {target_branch}: {err}"}

        co_res = subprocess.run(
            [git_exe(), "-C", str(repo_root), "checkout", default_branch],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace",
            check=False,
        )
        if co_res.returncode != 0:
            err = (co_res.stderr or co_res.stdout or "git checkout failed").strip()
            return {"ok": False, "error": f"Could not switch to {default_branch}: {err}"}

        set_aside = _set_aside_report_copies(repo_root, target_branch)
        m_res = subprocess.run(
            [git_exe(), "-C", str(repo_root), "merge", "--no-ff", target_branch, "-m", f"merge(audit): integrate {target_branch}"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace",
            check=False,
        )
        if m_res.returncode != 0:
            subprocess.run([git_exe(), "-C", str(repo_root), "merge", "--abort"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
            for path, content in set_aside.items():
                if not path.exists():
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(content)
            restore_branch = cur_branch if cur_branch and cur_branch != "HEAD" else default_branch
            if restore_branch and restore_branch != default_branch and not restore_branch.startswith("-"):
                subprocess.run([git_exe(), "-C", str(repo_root), "checkout", restore_branch], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
            err = (m_res.stderr or m_res.stdout or "merge conflict").strip()
            return {"ok": False, "error": f"Merge conflict integrating {target_branch} into {default_branch} (aborted): {err}"}

        # Remove any isolated audit worktree holding target_branch before deleting the branch
        wt_slug = target_branch.replace("/", "-")
        wt_path = repo_root / ".roadmap" / "worktrees" / wt_slug
        if wt_path.exists() and _is_safe_worktree_path(repo_root, wt_path):
            subprocess.run(
                [git_exe(), "-C", str(repo_root), "worktree", "remove", "--force", str(wt_path)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
        subprocess.run(
            [git_exe(), "-C", str(repo_root), "branch", "-d", target_branch],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )

    pushed = False
    push_note = ""
    has_origin = subprocess.run(
        [git_exe(), "-C", str(repo_root), "remote", "get-url", "origin"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    ).returncode == 0
    if push and has_origin:
        try:
            p_res = subprocess.run(
                [git_exe(), "-C", str(repo_root), "push", "origin", f"refs/heads/{default_branch}"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True, encoding="utf-8", errors="replace",
                timeout=30,
                check=False,
            )
            if p_res.returncode == 0:
                pushed = True
                push_note = f" and pushed to origin/{default_branch}"
            else:
                p_err = (p_res.stderr or p_res.stdout or "git push failed").strip()
                return {
                    "ok": False,
                    "merged": True,
                    "pushed": False,
                    "branch": target_branch,
                    "default_branch": default_branch,
                    "error": f"Merged {target_branch} into {default_branch}, but push failed: {p_err}",
                }
        except subprocess.TimeoutExpired:
            return {
                "ok": False,
                "merged": True,
                "pushed": False,
                "branch": target_branch,
                "default_branch": default_branch,
                "error": f"Merged {target_branch} into {default_branch}, but git push timed out.",
            }
    elif push and not has_origin:
        push_note = " (no origin remote configured)"
    return {
        "ok": True,
        "merged": True,
        "pushed": pushed,
        "branch": target_branch,
        "default_branch": default_branch,
        "message": f"Merged {target_branch} into {default_branch}{push_note}.",
    }


def run_audit_task(
    roadmap_path: Path,
    *,
    cli: str | None = None,
    model: str | None = None,
    scope: list[str] | None = None,
    depth: str | None = None,
    focus: str = "",
    mode: str = "readonly",
    max_passes: int | None = None,
    auto_merge_push: bool = False,
    auto_import: bool = False,
    auto_sequence: bool = False,
) -> int:
    cfg = load_config(roadmap_path)
    acfg = effective_audit_config(cfg)
    norm_mode = _normalize_audit_mode(mode)
    total_passes = _clamp_audit_max_passes(max_passes, norm_mode)
    chosen_cli = (cli or acfg["cli"] or "").strip().lower()
    chosen_model = _sanitize_model_id(model if model is not None else acfg["model"])
    if norm_mode == "bug-loop":
        chosen_scope = ["bugs"]
        chosen_depth = "deep"
    elif norm_mode == "loop":
        chosen_scope = ["bugs", "refactor"]
        chosen_depth = depth if depth in ("quick", "standard", "deep") else acfg["depth"]
    else:
        chosen_scope = scope if scope else acfg["scope"]
        chosen_depth = depth if depth in ("quick", "standard", "deep") else acfg["depth"]

    repo_root = roadmap_path.resolve().parent
    rdir = runs_dir_for(roadmap_path)
    log_path = audit_log_path_for(roadmap_path)
    ap = audit_active_path_for(roadmap_path)
    _ensure_safe_target(log_path, repo_root)
    rdir.mkdir(parents=True, exist_ok=True)

    _cmd_fn = resolve_override("command_for_cli", command_for_cli)
    audit_wt: Path | None = None
    audit_branch: str | None = None
    if norm_mode in ("bug-loop", "loop") and is_git_repo(repo_root):
        wt_info = _ensure_audit_loop_worktree(repo_root)
        if not wt_info:
            with open(log_path, "ab") as lf:
                lf.write(b"\n=== Aborted Audit Loop: could not create isolated audit/run-* worktree ===\n")
            return 1
        audit_wt, audit_branch = wt_info
    audit_cwd = audit_wt if audit_wt is not None else repo_root
    started_at = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    seen_sigs: set[tuple[tuple[str, str, str], ...]] = set()
    prev_pass_md: Path | None = None

    try:
        with open(log_path, "ab") as lf:
            if norm_mode != "readonly":
                br_tag = f" · branch {audit_branch}" if audit_branch else ""
                lf.write(f"=== Starting Audit Loop ({norm_mode} · max {total_passes} passes{br_tag}) ===\n".encode("utf-8"))
                lf.flush()

            last_rc = 0
            stage_timeout = int(cfg.get("stage_timeout_sec", 1800) or 0)
            auto_failover = bool(cfg.get("auto_failover", False))
            hb_sec = float(cfg.get("heartbeat_sec", 30.0) or 30.0)
            for pass_num in range(1, total_passes + 1):
                pass_root = audit_wt if audit_wt is not None else repo_root
                pass_target_md = _next_audit_target_path(pass_root)
                reports_before = _report_times(pass_root, repo_root)
                prompt = build_audit_prompt(
                    roadmap_path,
                    chosen_scope,
                    chosen_depth,
                    focus,
                    mode=norm_mode,
                    pass_num=pass_num,
                    max_passes=total_passes,
                    audit_branch=audit_branch,
                    target_file=pass_target_md,
                )
                cur_cli = chosen_cli
                cur_model = chosen_model
                tried_clis: set[str] = set()
                rc = 1
                while True:
                    tried_clis.add(cur_cli)
                    if _cmd_fn is command_for_cli:
                        resolved = (
                            _cmd_fn(cur_cli, prompt, model=cur_model, readonly=(norm_mode == "readonly"))
                            if cur_model
                            else _cmd_fn(cur_cli, prompt, readonly=(norm_mode == "readonly"))
                        )
                    else:
                        resolved = (
                            _cmd_fn(cur_cli, prompt, model=cur_model)
                            if cur_model
                            else _cmd_fn(cur_cli, prompt)
                        )
                    if not resolved:
                        lf.write(f"\n=== Audit CLI '{cur_cli}' unavailable ===\n".encode("utf-8"))
                        lf.flush()
                        rc = 1
                    else:
                        actual_cli, cmd = resolved
                        cur_model_tag = f" · {cur_model}" if cur_model else ""
                        info = {
                            "pid": os.getpid(),
                            "cli": actual_cli,
                            "model": cur_model,
                            "scope": chosen_scope,
                            "depth": chosen_depth,
                            "mode": norm_mode,
                            "pass_num": pass_num,
                            "max_passes": total_passes,
                            "branch": audit_branch or "",
                            "focus": focus.strip(),
                            "started_at": started_at,
                        }
                        write_text_atomic(ap, json.dumps(info, indent=2) + "\n", allowed_root=ap.parent)

                        if norm_mode == "readonly":
                            lf.write(f"=== Running Audit ({actual_cli}{cur_model_tag} · {chosen_depth} · {', '.join(chosen_scope)}) ===\n".encode("utf-8"))
                        else:
                            lf.write(f"\n=== Loop Pass {pass_num}/{total_passes} ({norm_mode} · {actual_cli}{cur_model_tag} · {chosen_depth} · {', '.join(chosen_scope)}) ===\n".encode("utf-8"))
                        lf.flush()

                        env = os.environ.copy()
                        env["PYTHONUNBUFFERED"] = "1"
                        env["NO_COLOR"] = "1"
                        proc = subprocess.Popen(
                            cmd,
                            cwd=str(audit_cwd),
                            stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT,
                            env=env,
                            start_new_session=(os.name != "nt"),
                        )
                        assert proc.stdout is not None
                        pass_captured: list[str] = []
                        timed_out = threading.Event()
                        timer = _start_timeout_timer(proc, stage_timeout, on_fire=timed_out)
                        try:
                            rc = _stream_process_output(
                                proc,
                                actual_cli,
                                lf,
                                stage_label=f"Audit Pass {pass_num}/{total_passes}: {actual_cli}",
                                stage_timeout=stage_timeout,
                                heartbeat_sec=hb_sec,
                                captured_lines=pass_captured,
                                max_captured_lines=10000 if norm_mode == "readonly" else 40,
                            )
                        finally:
                            if timer is not None:
                                timer.cancel()
                        if timed_out.is_set():
                            lf.write(f"\n=== Audit pass {pass_num} timed out after {stage_timeout}s ({actual_cli}) ===\n".encode("utf-8"))
                            lf.flush()
                            rc = 124

                    if rc == 0:
                        break
                    if auto_failover:
                        fallbacks = failover_candidates(cur_cli, roles=effective_roles(cfg), tried=tried_clis)
                        if fallbacks:
                            next_cli = fallbacks[0]
                            lf.write(f"\n=== Audit failover: {cur_cli} failed (exit {rc}), retrying with {next_cli} ===\n".encode("utf-8"))
                            lf.flush()
                            cur_cli = next_cli
                            cur_model = ""
                            continue
                    break

                last_rc = rc
                if rc != 0:
                    lf.write(f"\n=== Audit failed on pass {pass_num} (exit {rc}) ===\n".encode("utf-8"))
                    lf.flush()
                    return rc

                if norm_mode == "readonly" and not pass_target_md.exists():
                    extracted_md = _extract_readonly_audit_markdown(pass_captured)
                    if extracted_md:
                        write_text_atomic(pass_target_md, extracted_md, allowed_root=repo_root)
                        lf.write(f"=== Captured read-only audit report to {pass_target_md.relative_to(repo_root).as_posix()} ===\n".encode("utf-8"))
                        lf.flush()

                if norm_mode != "readonly":
                    latest_md = _report_written_since(reports_before, pass_target_md, pass_root, repo_root)
                    if latest_md and audit_wt is not None and _is_safe_contained_path(latest_md, audit_wt):
                        synced_md = repo_root / "docs" / "audits" / latest_md.name
                        write_text_atomic(
                            synced_md,
                            latest_md.read_text(encoding="utf-8", errors="replace"),
                            allowed_root=repo_root,
                        )
                        latest_md = synced_md
                else:
                    latest_md = latest_audit_md_path(roadmap_path)
                renderer = _audit_renderer_path()
                if latest_md and renderer.exists():
                    render_cmd = [sys.executable, "-B", str(renderer), str(latest_md)]
                    compare_md = prev_pass_md if (norm_mode != "readonly" and prev_pass_md and prev_pass_md != latest_md) else previous_audit_md_path(roadmap_path, exclude=latest_md)
                    if compare_md:
                        render_cmd.extend(["--compare", str(compare_md)])
                    subprocess.run(
                        render_cmd,
                        cwd=str(repo_root),
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        check=False,
                    )

                if norm_mode == "readonly":
                    if (auto_import or auto_sequence) and latest_md:
                        parsed_ro = parse_audit_markdown_file(latest_md, repo_root)
                        open_nums = [int(f["num"]) for f in (parsed_ro.get("findings") or []) if not f.get("done")]
                        rel_ro = parsed_ro.get("file", "")
                        if auto_sequence and open_nums:
                            seq_res = run_audit_sequence(roadmap_path, rel_file=rel_ro, nums=open_nums)
                            lf.write(f"=== Auto-sequence: {seq_res.get('message') or seq_res.get('error', '')} ===\n".encode("utf-8"))
                        elif auto_import and open_nums:
                            added_ro = import_audit_findings_to_roadmap(roadmap_path, open_nums, rel_file=rel_ro)
                            if added_ro:
                                lf.write(f"=== Auto-added {len(added_ro)} finding(s) to ROADMAP.md: {', '.join(added_ro)} ===\n".encode("utf-8"))
                    lf.write(f"\n=== Audit complete ({latest_md.name if latest_md else 'done'}) ===\n".encode("utf-8"))
                    lf.flush()
                    return 0

                # Evaluate convergence / stagnation / cycle guard for loop modes
                if latest_md is None:
                    lf.write(f"\n=== Audit loop pass {pass_num}/{total_passes} produced no report file; refusing false convergence ===\n".encode("utf-8"))
                    lf.flush()
                    return 1
                parsed = parse_audit_markdown_file(latest_md, repo_root)
                findings = parsed.get("findings") or []
                total_f = len(findings)
                fixed_f = sum(1 for f in findings if f.get("done"))
                open_f = total_f - fixed_f
                lf.write(
                    f"=== Pass {pass_num}/{total_passes} summary: {total_f} found, {fixed_f} fixed, {open_f} open ({latest_md.name if latest_md else 'no file'}) ===\n".encode("utf-8")
                )
                lf.flush()
                prev_pass_md = latest_md

                if total_f == 0 and not _audit_report_is_clean(latest_md.read_text(encoding="utf-8", errors="replace"), chosen_scope):
                    lf.write(f"\n=== Could not read the findings in {latest_md.name}; stopping without merging. Check the report by hand ===\n".encode("utf-8"))
                    lf.flush()
                    return 1
                if total_f == 0:
                    lf.write(f"\n=== Converged clean on pass {pass_num}/{total_passes} (0 surviving findings) ===\n".encode("utf-8"))
                    lf.flush()
                    if auto_merge_push and audit_branch:
                        res_mp = merge_and_push_audit_branch(roadmap_path, branch=audit_branch, push=True)
                        if res_mp.get("ok"):
                            lf.write(f"=== Auto-merge & push: {res_mp.get('message')} ===\n".encode("utf-8"))
                        else:
                            lf.write(f"=== Auto-merge & push skipped/failed: {res_mp.get('error')} ===\n".encode("utf-8"))
                        lf.flush()
                    return 0

                pass_sig = _audit_finding_signature(findings, only_open=False)
                is_cycle = pass_sig in seen_sigs
                is_stopping = is_cycle or (fixed_f == 0) or (pass_num == total_passes)
                seen_sigs.add(pass_sig)
                sync_res = sync_audit_loop_findings_to_roadmap(
                    roadmap_path,
                    findings,
                    rel_file=parsed.get("file", ""),
                    include_open=is_stopping,
                )
                if sync_res["fixed"] or sync_res["open"]:
                    lf.write(
                        f"=== Synced audit loop tickets to ROADMAP.md ({len(sync_res['fixed'])} done, {len(sync_res['open'])} open) ===\n".encode("utf-8")
                    )
                    lf.flush()

                if is_cycle:
                    lf.write(f"\n=== Stopped on cycle guard (pass {pass_num} repeated an earlier finding set) ===\n".encode("utf-8"))
                    lf.flush()
                    return 0

                if fixed_f == 0:
                    lf.write(f"\n=== Stopped on stagnation (pass {pass_num} landed 0 fixes; {open_f} remaining) ===\n".encode("utf-8"))
                    lf.flush()
                    return 0

                if pass_num == total_passes:
                    lf.write(f"\n=== Audit loop reached pass cap ({total_passes}/{total_passes}) ===\n".encode("utf-8"))
                    lf.flush()
                    return 0
            return last_rc
    finally:
        if ap.exists() and not ap.is_symlink():
            try:
                cur = json.loads(ap.read_text(encoding="utf-8"))
                if int(cur.get("pid", 0)) == os.getpid():
                    ap.unlink()
            except Exception:
                pass


_AUDIT_SPAWN_LOCK = threading.Lock()


def spawn_audit_task(
    roadmap_path: Path,
    *,
    cli: str | None = None,
    model: str | None = None,
    scope: list[str] | None = None,
    depth: str | None = None,
    focus: str = "",
    mode: str = "readonly",
    max_passes: int | None = None,
    auto_merge_push: bool = False,
    auto_import: bool = False,
    auto_sequence: bool = False,
) -> dict | None:
    with _AUDIT_SPAWN_LOCK:
        return _spawn_audit_task_locked(
            roadmap_path,
            cli=cli,
            model=model,
            scope=scope,
            depth=depth,
            focus=focus,
            mode=mode,
            max_passes=max_passes,
            auto_merge_push=auto_merge_push,
            auto_import=auto_import,
            auto_sequence=auto_sequence,
        )


def _spawn_audit_task_locked(
    roadmap_path: Path,
    *,
    cli: str | None = None,
    model: str | None = None,
    scope: list[str] | None = None,
    depth: str | None = None,
    focus: str = "",
    mode: str = "readonly",
    max_passes: int | None = None,
    auto_merge_push: bool = False,
    auto_import: bool = False,
    auto_sequence: bool = False,
) -> dict | None:
    running = active_audit_info(roadmap_path)
    if running:
        return running
    cfg = load_config(roadmap_path)
    acfg = effective_audit_config(cfg)
    chosen_cli = (cli or acfg["cli"] or "").strip().lower()
    if not chosen_cli or chosen_cli == "none":
        return None
    norm_mode = _normalize_audit_mode(mode)
    total_passes = _clamp_audit_max_passes(max_passes, norm_mode)
    chosen_model = _sanitize_model_id(model if model is not None else acfg["model"])
    if norm_mode == "bug-loop":
        chosen_scope = ["bugs"]
        chosen_depth = "deep"
    elif norm_mode == "loop":
        chosen_scope = ["bugs", "refactor"]
        chosen_depth = depth if depth in ("quick", "standard", "deep") else acfg["depth"]
    else:
        chosen_scope = scope if scope else acfg["scope"]
        chosen_depth = depth if depth in ("quick", "standard", "deep") else acfg["depth"]

    repo_root = roadmap_path.resolve().parent
    rdir = runs_dir_for(roadmap_path)
    log_path = audit_log_path_for(roadmap_path)
    _ensure_safe_target(log_path, repo_root)
    rdir.mkdir(parents=True, exist_ok=True)
    mode_lbl = f"{norm_mode} (max {total_passes})" if norm_mode != "readonly" else "readonly"
    with open(log_path, "wb") as lf:
        lf.write(f"=== Starting Audit ({mode_lbl} · {chosen_cli} · {chosen_depth} · {', '.join(chosen_scope)}) ===\n".encode("utf-8"))

    cmd = [
        sys.executable,
        "-B",
        str(ROADMAP_SCRIPT),
        "_run-audit",
        str(roadmap_path.resolve()),
        "--cli", chosen_cli,
        "--depth", chosen_depth,
        "--scope", ",".join(chosen_scope),
        "--mode", norm_mode,
        "--max-passes", str(total_passes),
    ]
    if chosen_model:
        cmd.extend(["--model", chosen_model])
    if focus.strip():
        cmd.extend(["--focus", focus.strip()])
    if auto_merge_push and norm_mode != "readonly":
        cmd.append("--auto-merge-push")
    if auto_import and norm_mode == "readonly":
        cmd.append("--auto-import")
    if auto_sequence and norm_mode == "readonly":
        cmd.append("--auto-sequence")
    proc = subprocess.Popen(
        cmd,
        cwd=str(roadmap_path.resolve().parent),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        **_detached_popen_kwargs(),
    )
    info = {
        "pid": proc.pid,
        "cli": chosen_cli,
        "model": chosen_model,
        "scope": chosen_scope,
        "depth": chosen_depth,
        "mode": norm_mode,
        "pass_num": 1,
        "max_passes": total_passes,
        "focus": focus.strip(),
        "started_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    ap = audit_active_path_for(roadmap_path)
    if not ap.exists():
        write_text_atomic(ap, json.dumps(info, indent=2) + "\n", allowed_root=ap.parent)
    threading.Thread(target=proc.wait, daemon=True).start()
    return info


def cancel_active_audit(roadmap_path: Path) -> tuple[bool, str]:
    act = active_audit_info(roadmap_path)
    if not act:
        return False, "No active audit is running."
    pid = int(act.get("pid", 0))
    _terminate_pid(pid, group=True)
    ap = audit_active_path_for(roadmap_path)
    if ap.exists():
        try:
            ap.unlink()
        except OSError:
            pass
    lp = audit_log_path_for(roadmap_path)
    repo_root = roadmap_path.resolve().parent
    if lp.exists() and _is_safe_contained_path(lp, repo_root):
        try:
            with open(lp, "ab") as lf:
                lf.write(b"\n=== Audit cancelled by user ===\n")
        except OSError:
            pass
    return True, "Cancelled active audit run."


