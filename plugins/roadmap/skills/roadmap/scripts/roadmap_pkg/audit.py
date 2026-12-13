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
    git_exe,
    _sanitize_model_id,
    command_for_cli,
    detect_installed_clis,
    effective_audit_config,
    effective_models,
    effective_roles,
    failover_candidates,
)
from .git_ops import (
    _is_safe_worktree_path,
    is_git_repo,
    worktree_branch_for,
    worktree_path_for,
)
from .parser import (
    CHECKBOX_RE,
    RoadmapItem,
    _clean_display_title,
    _extract_blocked_block,
    _extract_completed_block,
    _extract_structured_sections,
    _split_file_loc_list,
    analyze_dependencies,
    derive_project_prefix,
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


def _ensure_audit_loop_branch(repo_root: Path) -> str | None:
    wt_info = _ensure_audit_loop_worktree(repo_root)
    return wt_info[1] if wt_info else None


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
    r"^\s*-\s+\[(?P<done>[ xX])\]\s+"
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
            current_item = {
                "num": int(m.group("num")),
                "sev": m.group("sev"),
                "section": current_section,
                "category": m.group("cat").strip(),
                "title": m.group("title").strip(),
                "done": m.group("done").lower() == "x",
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


_FILE_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_./-])`?([A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+\.[A-Za-z0-9]{1,8})(?::\d+)?(?:`|\b)"
)


def _extract_ticket_paths(it: RoadmapItem) -> tuple[set[str], set[str]]:
    """Return (exact_files, subsystem_modules) referenced in a ticket's title and details."""
    blob = " ".join([it.title] + list(it.details or []))
    files: set[str] = set()
    modules: set[str] = set()
    for m in _FILE_PATH_RE.finditer(blob):
        fp = m.group(1).strip("./").lower()
        if fp.startswith("docs/audits/"):
            continue
        files.add(fp)
        parts = fp.split("/")
        if len(parts) >= 3:
            # e.g. src/backend/contracts/router.py -> src/backend/contracts
            #      src/frontend/src/contracts/Page.tsx -> src/frontend/src/contracts
            if len(parts) >= 4 and parts[0] == "src" and parts[2] == "src":
                modules.add("/".join(parts[:4]))
            else:
                modules.add("/".join(parts[:3]))
        elif len(parts) == 2:
            modules.add(parts[0])
    return files, modules


def _ticket_build_phase(it: RoadmapItem, files: set[str]) -> tuple[int, int]:
    """Return (phase_rank, sev_rank) for safe dependency ordering within shared files/modules.

    Phase order:
      0 = schema / models / migrations / seed
      1 = P0/P1 security & bugs
      2 = P2/P3 bugs & planned backlog
      3 = refactor / dead code / architecture
      4 = feature / gap / ux
    """
    tags_lower = [t.strip().lower() for t in (it.tags or [])]
    tags_joined = " ".join(tags_lower)
    title_lower = (it.title or "").lower()

    sev = 2
    for t in tags_lower:
        m = re.match(r"^p([0-3])\b", t)
        if m:
            p = int(m.group(1))
            sev = p if p <= 1 else p + 1
            break

    is_schema = any(
        any(tok in f for tok in ("models.py", "migration", "alembic", "seed_data", "schema"))
        for f in files
    ) or bool(re.search(r"\b(migration|alembic|schema|seed_data)\b", title_lower))
    is_refactor = bool(re.search(r"\b(refactor|dead code|architecture)\b", tags_joined))
    is_feature = bool(re.search(r"\b(feature|gap|ux)\b", tags_joined))
    is_bug_or_sec = bool(re.search(r"\b(security|bug|performance)\b", tags_joined))

    if is_schema and not is_feature and not is_refactor:
        phase = 0
    elif is_bug_or_sec and sev <= 1:
        phase = 1
    elif is_refactor:
        phase = 3
    elif is_feature:
        phase = 4
    else:
        phase = 2
    return (phase, sev)


def _append_depends_to_line(line: str, new_deps: list[str]) -> str:
    """Merge new_deps into a ticket's [depends: ...] tag without losing existing dependencies."""
    if not new_deps:
        return line
    m = re.search(r"\[depends:\s*([^\]]+)\]", line, re.IGNORECASE)
    if m:
        existing = [d.strip() for d in re.split(r"[\s,]+", m.group(1).strip()) if d.strip()]
        seen = {d.upper() for d in existing}
        merged = list(existing)
        for d in new_deps:
            if d.upper() not in seen:
                merged.append(d)
                seen.add(d.upper())
        return line[:m.start()] + f"[depends: {', '.join(merged)}]" + line[m.end():]
    return f"{line.rstrip()} [depends: {', '.join(new_deps)}]"


def _apply_dependency_edges(
    roadmap_path: Path,
    proposed_edges: list[tuple[str, str, str]],
) -> list[dict]:
    """Safely apply (target_id, dep_id, reason) edges to ROADMAP.md while preventing cycles."""
    if not proposed_edges:
        return []
    with roadmap_lock(roadmap_path):
        items = parse_roadmap(roadmap_path)
        by_id = {it.id.upper(): it for it in items}
        # Build current reachability graph: adj[u] = set of nodes that u depends on
        deps_map: dict[str, set[str]] = {
            it.id.upper(): {d.upper() for d in it.depends_on if d.upper() in by_id}
            for it in items
        }

        def reaches(start: str, goal: str) -> bool:
            stack = [start]
            seen: set[str] = set()
            while stack:
                cur = stack.pop()
                if cur == goal:
                    return True
                if cur in seen:
                    continue
                seen.add(cur)
                stack.extend(deps_map.get(cur, ()))
            return False

        added_by_target: dict[str, list[tuple[str, str]]] = {}
        for target_raw, dep_raw, reason in proposed_edges:
            tu = target_raw.strip().upper()
            du = dep_raw.strip().upper()
            if tu == du or tu not in by_id or du not in by_id:
                continue
            if by_id[tu].status in ("done", "archived"):
                continue
            if du in deps_map[tu]:
                continue
            # Reject if dep already depends (transitively) on target -> would create cycle
            if reaches(du, tu):
                continue
            deps_map[tu].add(du)
            added_by_target.setdefault(tu, []).append((by_id[du].id, reason))

        if not added_by_target:
            return []

        lines = roadmap_path.read_text(encoding="utf-8").splitlines()
        applied: list[dict] = []
        for tu, dep_entries in added_by_target.items():
            it = by_id[tu]
            idx = it.line - 1
            if 0 <= idx < len(lines):
                dep_ids = [d for d, _ in dep_entries]
                lines[idx] = _append_depends_to_line(lines[idx], dep_ids)
                applied.append({
                    "id": it.id,
                    "added": dep_ids,
                    "reasons": sorted({r for _, r in dep_entries if r}),
                })
        write_text_atomic(roadmap_path, "\n".join(lines) + "\n")
        return applied


def resequence_backlog_dependencies(roadmap_path: Path) -> dict:
    """Deterministically wire safe [depends: ...] edges across open tickets sharing files or modules."""
    items = parse_roadmap(roadmap_path)
    open_items = [it for it in items if it.status not in ("done", "archived")]
    if len(open_items) < 2:
        return {
            "ok": True,
            "mode": "deterministic",
            "edges_added": [],
            "added_count": 0,
            "open_count": len(open_items),
            "cycles": [],
            "drift_notes": [],
            "message": "Not enough open tickets to re-sequence.",
        }

    meta: dict[str, tuple[RoadmapItem, int, set[str], set[str], tuple[int, int]]] = {}
    by_file: dict[str, list[str]] = {}
    by_module: dict[str, list[str]] = {}
    for pos, it in enumerate(open_items):
        files, modules = _extract_ticket_paths(it)
        phase_key = _ticket_build_phase(it, files)
        uid = it.id.upper()
        meta[uid] = (it, pos, files, modules, phase_key)
        for fp in files:
            by_file.setdefault(fp, []).append(uid)
        for mod in modules:
            by_module.setdefault(mod, []).append(uid)

    proposed: list[tuple[str, str, str]] = []

    # 1. Exact file overlap: chain sequentially in (phase, sev, doc_order) so workers never collide
    for fp, uids in sorted(by_file.items()):
        if len(uids) < 2:
            continue
        ordered = sorted(uids, key=lambda u: (meta[u][4][0], meta[u][4][1], meta[u][1]))
        for prev_u, cur_u in zip(ordered, ordered[1:]):
            proposed.append((cur_u, prev_u, f"shared file {fp}"))

    # 2. Same subsystem module across distinct build phases:
    #    chain each later phase to the highest-priority ticket in the immediately preceding phase
    for mod, uids in sorted(by_module.items()):
        if len(uids) < 2:
            continue
        by_phase: dict[int, list[str]] = {}
        for u in uids:
            by_phase.setdefault(meta[u][4][0], []).append(u)
        phases = sorted(by_phase.keys())
        if len(phases) < 2:
            continue
        for p_prev, p_next in zip(phases, phases[1:]):
            prev_group = sorted(by_phase[p_prev], key=lambda u: (meta[u][4][1], meta[u][1]))
            # Wire each ticket in the later phase to depend on the preceding phase's tickets in the same module
            for nxt_u in by_phase[p_next]:
                for prv_u in prev_group:
                    proposed.append((nxt_u, prv_u, f"module {mod} phase {p_prev}->{p_next}"))

    applied = _apply_dependency_edges(roadmap_path, proposed)
    refreshed = parse_roadmap(roadmap_path)
    analysis = analyze_dependencies(refreshed)
    total_edges = sum(len(a["added"]) for a in applied)
    msg = (
        f"Wired {total_edges} dependency edge(s) across {len(applied)} ticket(s)."
        if total_edges
        else "Backlog order is already clean — no new dependency edges needed."
    )
    return {
        "ok": True,
        "mode": "deterministic",
        "edges_added": applied,
        "added_count": total_edges,
        "open_count": len(open_items),
        "cycles": analysis.get("cycles", []),
        "drift_notes": [],
        "message": msg,
    }


def _extract_json_with_key(raw_out: str, expected_key: str, *, require_list: bool = False) -> dict | None:
    """Extract the last JSON object containing `expected_key` from plain or stream-json CLI output."""
    candidates = [raw_out]
    for line in raw_out.splitlines():
        s = line.strip()
        if s.startswith("{") and s.endswith("}"):
            try:
                ev = json.loads(s)
                if isinstance(ev, dict):
                    if expected_key in ev and (not require_list or isinstance(ev[expected_key], list)):
                        return ev
                    txt = ev.get("result") or ev.get("text") or ""
                    if isinstance(txt, str) and "{" in txt:
                        candidates.append(txt)
            except Exception:
                pass
    decoder = json.JSONDecoder()
    needle = f'"{expected_key}"'
    for cand in reversed(candidates):
        if needle not in cand:
            continue
        pos = cand.find("{")
        while pos != -1:
            try:
                obj, _end = decoder.raw_decode(cand, pos)
                if isinstance(obj, dict) and expected_key in obj and (not require_list or isinstance(obj[expected_key], list)):
                    return obj
            except Exception:
                pass
            pos = cand.find("{", pos + 1)
    return None


def _run_planner_llm_json(
    repo_root: Path,
    cli: str,
    model: str,
    prompt: str,
    expected_key: str,
    *,
    timeout: int = 90,
    require_list: bool = False,
) -> tuple[dict | None, str | None]:
    """Run a read-only Planner CLI call and extract structured JSON containing `expected_key`."""
    _cmd_fn = resolve_override("command_for_cli", command_for_cli)
    if _cmd_fn is command_for_cli:
        resolved = _cmd_fn(cli, prompt, model=model, readonly=True) if model else _cmd_fn(cli, prompt, readonly=True)
    else:
        resolved = _cmd_fn(cli, prompt, model=model) if model else _cmd_fn(cli, prompt)
    if not resolved:
        return None, f"CLI '{cli}' unavailable."
    _, cmd = resolved
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(repo_root),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            check=False,
        )
        raw_out = proc.stdout.decode("utf-8", errors="replace")
    except Exception as exc:
        return None, str(exc)
    return _extract_json_with_key(raw_out, expected_key, require_list=require_list), None


def resequence_backlog_llm(roadmap_path: Path) -> dict:
    """Run deterministic dependency wiring, then ask the Planner CLI for semantic edges & drift notes."""
    base = resequence_backlog_dependencies(roadmap_path)
    cfg = load_config(roadmap_path)
    installed = detect_installed_clis()
    roles = effective_roles(cfg, installed)
    models = effective_models(cfg)
    planner_cli = (roles.get("planner") or "").strip().lower()
    planner_model = _sanitize_model_id(models.get("planner", ""))
    if not planner_cli or planner_cli == "none":
        planner_cli = (roles.get("builder") or "").strip().lower()
        planner_model = _sanitize_model_id(models.get("builder", ""))
    if not planner_cli or planner_cli == "none":
        base["message"] = f"{base['message']} (No CLI available for semantic pass.)"
        return base

    items = parse_roadmap(roadmap_path)
    open_items = [it for it in items if it.status not in ("done", "archived")]
    if len(open_items) < 2:
        return base

    ticket_lines = []
    for it in open_items[:80]:
        deps = f" [depends: {', '.join(it.depends_on)}]" if it.depends_on else ""
        tags = f" [{', '.join(it.tags)}]" if it.tags else ""
        ticket_lines.append(f"- {it.id} ({it.section}){tags}{deps}: {it.title}")
    prompt = (
        "You are a software architect reviewing an open ROADMAP.md backlog after new audit tickets were added.\n"
        "Analyze the open tickets below and identify ONLY concrete, high-confidence missing semantic dependencies "
        "(where ticket B must be built AFTER ticket A to avoid drift, rework, or broken assumptions) and any "
        "obvious drift/duplicate tickets.\n\n"
        "OPEN TICKETS:\n" + "\n".join(ticket_lines) + "\n\n"
        "Respond with ONLY valid JSON (no markdown fences, no commentary) matching this exact schema:\n"
        '{"add_depends": [{"id": "TICKET_B", "depends_on": ["TICKET_A"], "reason": "short reason"}], '
        '"drift_notes": [{"id": "TICKET_X", "note": "short drift/duplicate note"}]}\n'
        "If none are needed, return {\"add_depends\": [], \"drift_notes\": []}."
    )
    parsed_obj, _err = _run_planner_llm_json(
        roadmap_path.resolve().parent,
        planner_cli,
        planner_model,
        prompt,
        "add_depends",
        timeout=90,
    )
    if not parsed_obj:
        return base

    llm_edges: list[tuple[str, str, str]] = []
    for entry in parsed_obj.get("add_depends") or []:
        if not isinstance(entry, dict):
            continue
        tid = str(entry.get("id", "")).strip()
        reason = str(entry.get("reason", "semantic dependency")).strip() or "semantic dependency"
        deps = entry.get("depends_on") or []
        if isinstance(deps, str):
            deps = [deps]
        for d in deps:
            if tid and str(d).strip():
                llm_edges.append((tid, str(d).strip(), reason))

    llm_applied = _apply_dependency_edges(roadmap_path, llm_edges)
    drift_notes = [
        {"id": str(n.get("id", "")).strip(), "note": str(n.get("note", "")).strip()}
        for n in (parsed_obj.get("drift_notes") or [])
        if isinstance(n, dict) and str(n.get("id", "")).strip() and str(n.get("note", "")).strip()
    ]
    all_applied = list(base["edges_added"]) + llm_applied
    total_edges = sum(len(a["added"]) for a in all_applied)
    refreshed = parse_roadmap(roadmap_path)
    analysis = analyze_dependencies(refreshed)
    return {
        "ok": True,
        "mode": "llm",
        "edges_added": all_applied,
        "added_count": total_edges,
        "open_count": base["open_count"],
        "cycles": analysis.get("cycles", []),
        "drift_notes": drift_notes,
        "message": (
            f"Re-sequenced backlog ({planner_cli}): wired {total_edges} dependency edge(s)"
            + (f", flagged {len(drift_notes)} drift note(s)." if drift_notes else ".")
        ),
    }


_STALE_PATH_RE = re.compile(
    r"(?<!://)(?<![A-Za-z0-9_./-])`?((?:\./)?[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+\.[A-Za-z0-9]{1,8})(:\d+)?(?:`|\b)"
)
_CREATE_VERB_RE = re.compile(
    r"\b(?:add|adding|create|creating|new|write|writing|introduce|introducing|scaffold|scaffolding|generate|generating|save|saving|output)\s+(?:a\s+|an\s+|the\s+)?(?:new\s+)?(?:file\s+)?$",
    re.IGNORECASE,
)
_URL_HOST_PREFIX_RE = re.compile(
    r"^(?:www\.|[a-z0-9-]+\.(?:com|org|net|io|dev|app|ai|edu|gov|co)/)",
    re.IGNORECASE,
)
_ROADMAP_CHORE_RE = re.compile(r"^(?:chore|docs)\(roadmap\):", re.IGNORECASE)


def _extract_ticket_file_refs(it: RoadmapItem, repo_root: Path | None = None) -> list[tuple[str, bool, bool]]:
    """Return list of (posix_rel_path, has_line_num, preceded_by_create_verb) preserving case."""
    seen: dict[str, tuple[bool, bool]] = {}
    repo_prefix = (repo_root.resolve().as_posix().rstrip("/") + "/") if repo_root is not None else ""
    chunks = [it.title or ""] + list(it.details or [])
    for chunk in chunks:
        for m in _STALE_PATH_RE.finditer(chunk):
            start = m.start()
            # Skip URLs (e.g. https://host/a/b.js or user@host/path.py)
            before = chunk[max(0, start - 12):start]
            if "://" in before or before.endswith("@"):
                continue
            raw_fp = m.group(1)
            if raw_fp.startswith("./"):
                raw_fp = raw_fp[2:]
            fp = raw_fp.replace("\\", "/")
            # Handle absolute POSIX paths (e.g. /data/dev/repo/start.sh) without false-positive missing-file flags
            if start > 0 and chunk[start - 1] == "/":
                abs_fp = "/" + fp.lstrip("/")
                if repo_prefix and abs_fp.startswith(repo_prefix):
                    fp = abs_fp[len(repo_prefix):]
                else:
                    continue
            if not fp or _URL_HOST_PREFIX_RE.match(fp):
                continue
            fp_lower = fp.lower()
            if fp_lower.startswith(("docs/audits/", "docs/mockups/", ".roadmap/")):
                continue
            has_line = bool(m.group(2))
            prefix_ctx = chunk[max(0, start - 40):start]
            is_create = bool(_CREATE_VERB_RE.search(prefix_ctx))
            prev = seen.get(fp)
            if prev is None:
                seen[fp] = (has_line, is_create)
            else:
                # If any reference has a line number or isn't a create verb, keep the stronger signal
                seen[fp] = (prev[0] or has_line, prev[1] and is_create)
    return [(fp, info[0], info[1]) for fp, info in seen.items()]


def _git_output(repo_root: Path, args: list[str], *, timeout: int = 10) -> str:
    try:
        res = subprocess.run(
            [git_exe(), "-C", str(repo_root), *args],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
        return res.stdout if res.returncode == 0 else ""
    except Exception:
        return ""


def _worktree_is_dirty(wt: Path) -> bool:
    if not (wt.exists() and (wt / ".git").exists()):
        return False
    out = _git_output(wt, ["status", "--porcelain"])
    for ln in out.splitlines():
        if ln.strip():
            return True
    return False


def _build_stale_summary(signals: list[dict]) -> str:
    if not signals:
        return "Marked done via stale check."
    top = signals[0].get("summary", "").strip()
    if len(signals) == 1:
        return f"Marked done via stale check: {top}"
    return f"Marked done via stale check: {top} (+{len(signals) - 1} more signal(s))"


def check_stale_tickets(roadmap_path: Path) -> dict:
    """Fast deterministic scan of open tickets against git branches, commit history, and repo files."""
    if roadmap_path.is_symlink():
        return {"ok": False, "error": "Refusing to modify symlinked ROADMAP.md", "applied": [], "count": 0, "errors": []}
    resolved_rm = roadmap_path.resolve()
    repo_root = resolved_rm.parent
    items = parse_roadmap(resolved_rm)
    open_items = [it for it in items if it.status not in ("done", "archived")]
    checked_at = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    if not open_items:
        return {
            "ok": True,
            "mode": "deterministic",
            "open_count": 0,
            "stale": [],
            "stale_count": 0,
            "checked_at": checked_at,
            "message": "No open tickets to check.",
        }

    in_git = is_git_repo(repo_root)
    active_ids = {str(r.get("id", "")).upper() for r in active_runs_info(resolved_rm) if r.get("id")}

    head_sha = ""
    head_subject = ""
    merged_branches: dict[str, str] = {}
    merge_commits: list[tuple[str, str]] = []
    recent_commits: list[tuple[str, str]] = []

    if in_git:
        head_line = _git_output(repo_root, ["log", "-n", "1", "--format=%h%x09%s"]).strip()
        if "\t" in head_line:
            head_sha, head_subject = head_line.split("\t", 1)
        elif head_line:
            head_sha = head_line

        for ln in _git_output(
            repo_root,
            ["branch", "--merged", "HEAD", "--format=%(refname:short)\t%(objectname:short)"],
        ).splitlines():
            parts = ln.split("\t", 1)
            if len(parts) == 2 and parts[0].strip():
                merged_branches[parts[0].strip()] = parts[1].strip()

        for ln in _git_output(repo_root, ["log", "-n", "200", "--merges", "--format=%h%x09%s"]).splitlines():
            parts = ln.split("\t", 1)
            if len(parts) == 2:
                merge_commits.append((parts[0].strip(), parts[1].strip()))

        for ln in _git_output(repo_root, ["log", "-n", "300", "--format=%h%x09%s"]).splitlines():
            parts = ln.split("\t", 1)
            if len(parts) == 2:
                subj = parts[1].strip()
                if not _ROADMAP_CHORE_RE.match(subj):
                    recent_commits.append((parts[0].strip(), subj))

    deleted_cache: dict[str, tuple[str, str] | None] = {}

    def lookup_deleted_in_git(fp: str) -> tuple[str, str] | None:
        if not in_git:
            return None
        if fp in deleted_cache:
            return deleted_cache[fp]
        out = _git_output(
            repo_root,
            ["log", "-n", "1", "--diff-filter=D", "--format=%h%x09%s", "--", fp],
        ).strip()
        if out:
            parts = out.split("\t", 1)
            val = (parts[0].strip(), parts[1].strip() if len(parts) > 1 else "")
        else:
            val = None
        deleted_cache[fp] = val
        return val

    stale_entries: list[dict] = []

    for it in open_items:
        uid = it.id.upper()
        signals: list[dict] = []
        id_re = re.compile(rf"(?<![A-Za-z0-9_-]){re.escape(it.id)}(?![A-Za-z0-9_-])", re.IGNORECASE)

        # 1. Already-merged ticket branch (local branch or merge commit in HEAD)
        if in_git and uid not in active_ids:
            branch = worktree_branch_for(it.id)
            wt = worktree_path_for(repo_root, it.id)
            wt_dirty = _worktree_is_dirty(wt)
            found_merge = False
            if branch in merged_branches and not wt_dirty:
                b_sha = merged_branches[branch]
                wt_exists = wt.exists() and (wt / ".git").exists()
                # Avoid flagging a brand-new worktree just branched at HEAD with 0 commits
                if b_sha != head_sha or not wt_exists or bool(id_re.search(head_subject)):
                    signals.append({
                        "kind": "merged_branch",
                        "summary": f"Ticket branch '{branch}' is already merged into HEAD ({b_sha})",
                        "sha": b_sha or None,
                        "path": None,
                    })
                    found_merge = True
            if not found_merge:
                branch_re = re.compile(rf"(?<![A-Za-z0-9/_-]){re.escape(branch)}(?![A-Za-z0-9/_-])", re.IGNORECASE)
                for m_sha, m_subj in merge_commits:
                    if branch_re.search(m_subj):
                        signals.append({
                            "kind": "merged_branch",
                            "summary": f"Merge commit {m_sha} merged '{branch}': {m_subj}",
                            "sha": m_sha or None,
                            "path": None,
                        })
                        break

        # 2. Git log commit references matching ticket ID
        if in_git:
            matched_commits = [(c_sha, c_subj) for c_sha, c_subj in recent_commits if id_re.search(c_subj)]
            if matched_commits:
                top_sha, top_subj = matched_commits[0]
                extra = f" (+{len(matched_commits) - 1} more)" if len(matched_commits) > 1 else ""
                signals.append({
                    "kind": "commit_ref",
                    "summary": f"Referenced in commit {top_sha}: {top_subj}{extra}",
                    "sha": top_sha,
                    "path": None,
                })

        # 3. Missing / deleted file paths referenced in open tickets
        for fp, has_line, is_create in _extract_ticket_file_refs(it, repo_root=repo_root):
            target = repo_root / fp
            if target.exists():
                continue
            del_info = lookup_deleted_in_git(fp)
            if del_info:
                d_sha, d_subj = del_info
                signals.append({
                    "kind": "deleted_file",
                    "summary": f"Referenced file '{fp}' was deleted in commit {d_sha}" + (f" ({d_subj})" if d_subj else ""),
                    "sha": d_sha or None,
                    "path": fp,
                })
            elif has_line or not is_create:
                signals.append({
                    "kind": "missing_file",
                    "summary": f"Referenced file '{fp}' does not exist in the repository",
                    "sha": None,
                    "path": fp,
                })

        # 4. Historical match against previously archived or completed tickets in ROADMAP.md
        def _title_tokens(txt: str) -> set[str]:
            clean, _ = _clean_display_title(txt or "")
            return {w for w in re.findall(r"[a-z0-9]{3,}", clean.lower()) if w not in ("the", "and", "for", "with", "from", "that", "this", "into")}

        my_toks = _title_tokens(it.title)
        if len(my_toks) >= 3:
            for prev in items:
                if prev.id.upper() == uid or prev.status not in ("archived", "done"):
                    continue
                prev_toks = _title_tokens(prev.title)
                if not prev_toks:
                    continue
                overlap = len(my_toks & prev_toks) / max(len(my_toks), len(prev_toks))
                if overlap >= 0.75:
                    prev_lbl = "archived" if prev.status == "archived" else "completed"
                    signals.append({
                        "kind": "history_match",
                        "summary": f"Matches previously {prev_lbl} ticket {prev.id}: {prev.title}",
                        "sha": None,
                        "path": None,
                    })
                    break

        if signals:
            high_kinds = {"merged_branch", "commit_ref", "deleted_file"}
            confidence = "high" if any(s["kind"] in high_kinds for s in signals) else "medium"
            suggested_sha = next((s["sha"] for s in signals if s.get("sha")), None)
            stale_entries.append({
                "id": it.id,
                "title": it.title,
                "status": it.status,
                "section": it.section,
                "confidence": confidence,
                "signals": signals,
                "suggested_sha": suggested_sha,
                "suggested_summary": _build_stale_summary(signals),
            })

    msg = (
        f"Found {len(stale_entries)} potentially stale ticket(s) out of {len(open_items)} open."
        if stale_entries
        else f"All {len(open_items)} open ticket(s) look current — no stale signals detected."
    )
    return {
        "ok": True,
        "mode": "deterministic",
        "open_count": len(open_items),
        "stale": stale_entries,
        "stale_count": len(stale_entries),
        "checked_at": checked_at,
        "message": msg,
    }


def check_stale_tickets_llm(roadmap_path: Path) -> dict:
    """Run deterministic stale check, then ask the Planner CLI to flag semantically shipped/obsolete tickets."""
    base = check_stale_tickets(roadmap_path)
    if roadmap_path.is_symlink():
        return {"ok": False, "error": "Refusing to modify symlinked ROADMAP.md", "applied": [], "count": 0, "errors": []}
    resolved_rm = roadmap_path.resolve()
    repo_root = resolved_rm.parent
    items = parse_roadmap(resolved_rm)
    open_items = [it for it in items if it.status not in ("done", "archived")]
    if not open_items:
        return base

    cfg = load_config(resolved_rm)
    installed = detect_installed_clis()
    roles = effective_roles(cfg, installed)
    models = effective_models(cfg)
    planner_cli = (roles.get("planner") or "").strip().lower()
    planner_model = _sanitize_model_id(models.get("planner", ""))
    if not planner_cli or planner_cli == "none":
        planner_cli = (roles.get("builder") or "").strip().lower()
        planner_model = _sanitize_model_id(models.get("builder", ""))
    if not planner_cli or planner_cli == "none":
        base["message"] = f"{base['message']} (No CLI available for LLM review.)"
        return base

    recent_log = _git_output(repo_root, ["log", "-n", "40", "--oneline"]).strip() if is_git_repo(repo_root) else ""
    ticket_lines = []
    for it in open_items[:60]:
        tags = f" [{', '.join(it.tags)}]" if it.tags else ""
        details_snip = (" — " + " | ".join(it.details[:2])) if it.details else ""
        ticket_lines.append(f"- {it.id} ({it.status}, {it.section}){tags}: {it.title}{details_snip}")

    det_notes = [
        f"- {s['id']}: " + "; ".join(sig["summary"] for sig in s["signals"])
        for s in base["stale"]
    ]
    prompt = (
        "You are a software architect reviewing open ROADMAP.md tickets against recent repository activity.\n"
        "Identify ONLY open tickets that are clearly already shipped, superseded, or obsolete based on the "
        "recent git log and codebase context. Do not flag tickets that are still genuinely unbuilt.\n\n"
        + (f"RECENT GIT LOG:\n{recent_log}\n\n" if recent_log else "")
        + "OPEN TICKETS:\n" + "\n".join(ticket_lines) + "\n\n"
        + (f"DETERMINISTIC SIGNALS ALREADY FOUND:\n" + "\n".join(det_notes) + "\n\n" if det_notes else "")
        + "Respond with ONLY valid JSON (no markdown fences, no commentary) matching this exact schema:\n"
        '{"stale": [{"id": "TICKET_ID", "confidence": "high|medium", "reason": "short concrete reason", "sha": "optional short sha"}]}\n'
        'If no tickets look stale, return {"stale": []}.'
    )
    parsed_obj, err = _run_planner_llm_json(
        repo_root,
        planner_cli,
        planner_model,
        prompt,
        "stale",
        timeout=90,
        require_list=True,
    )
    if err is not None:
        return base
    if not parsed_obj:
        base["mode"] = "llm"
        base["message"] = f"{base['message']} (LLM review returned no structured findings.)"
        return base

    open_by_id = {it.id.upper(): it for it in open_items}
    stale_by_id: dict[str, dict] = {entry["id"].upper(): entry for entry in base["stale"]}
    merged_stale: list[dict] = list(base["stale"])

    for raw in parsed_obj.get("stale") or []:
        if not isinstance(raw, dict):
            continue
        tid = str(raw.get("id", "")).strip().upper()
        reason = str(raw.get("reason", "")).strip()
        if not tid or tid not in open_by_id or not reason:
            continue
        conf = str(raw.get("confidence", "medium")).strip().lower()
        if conf not in ("high", "medium"):
            conf = "medium"
        sha_raw = str(raw.get("sha") or "").strip()
        sha_val = sha_raw if re.fullmatch(r"[0-9a-fA-F]{6,40}", sha_raw) else None
        sig = {
            "kind": "llm_review",
            "summary": f"LLM review ({planner_cli}): {reason}",
            "sha": sha_val,
            "path": None,
        }
        if tid in stale_by_id:
            entry = stale_by_id[tid]
            entry["signals"].append(sig)
            if conf == "high":
                entry["confidence"] = "high"
            if not entry.get("suggested_sha") and sha_val:
                entry["suggested_sha"] = sha_val
        else:
            it = open_by_id[tid]
            entry = {
                "id": it.id,
                "title": it.title,
                "status": it.status,
                "section": it.section,
                "confidence": conf,
                "signals": [sig],
                "suggested_sha": sha_val,
                "suggested_summary": _build_stale_summary([sig]),
            }
            stale_by_id[tid] = entry
            merged_stale.append(entry)

    msg = (
        f"Stale check ({planner_cli}): flagged {len(merged_stale)} ticket(s) out of {len(open_items)} open."
        if merged_stale
        else f"Stale check ({planner_cli}): all {len(open_items)} open ticket(s) look current."
    )
    return {
        "ok": True,
        "mode": "llm",
        "open_count": base["open_count"],
        "stale": merged_stale,
        "stale_count": len(merged_stale),
        "checked_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "message": msg,
    }


def _choose_enrichment_cli(roadmap_path: Path) -> tuple[str, str]:
    cfg = load_config(roadmap_path)
    installed = detect_installed_clis()
    roles = effective_roles(cfg, installed)
    models = effective_models(cfg)
    cli = (roles.get("planner") or "").strip().lower()
    model = _sanitize_model_id(models.get("planner", ""))
    if not cli or cli == "none":
        cli = (roles.get("builder") or "").strip().lower()
        model = _sanitize_model_id(models.get("builder", ""))
    return (cli if cli != "none" else ""), model


def find_thin_tickets(roadmap_path: Path) -> dict:
    """Deterministically detect open tickets that lack User Story, Technical Context, Files, or Verify."""
    if roadmap_path.is_symlink():
        return {"ok": False, "error": "Refusing to modify symlinked ROADMAP.md", "applied": [], "count": 0, "errors": []}
    resolved_rm = roadmap_path.resolve()
    items = parse_roadmap(resolved_rm)
    open_items = [it for it in items if it.status not in ("done", "archived")]
    thin: list[dict] = []
    for it in open_items:
        _, _, overview = _extract_completed_block(it.details)
        _, _, overview = _extract_blocked_block(overview)
        sec = _extract_structured_sections(it.title, overview)
        missing: list[str] = []
        if not sec["is_user_story"]:
            missing.append("Story")
        if not sec["technical_context"]:
            missing.append("Technical Context")
        if not sec["files"]:
            missing.append("Files")
        if not sec["verify"]:
            missing.append("Verify")
        if "Story" in missing or len(missing) >= 2:
            thin.append({
                "id": it.id,
                "title": sec["display_title"],
                "raw_title": it.title,
                "status": it.status,
                "section": it.section,
                "missing": missing,
            })
    cli, _ = _choose_enrichment_cli(resolved_rm)
    return {
        "ok": True,
        "open_count": len(open_items),
        "thin": thin,
        "thin_count": len(thin),
        "planner_cli": cli,
        "message": (
            f"Found {len(thin)} basic ticket(s) out of {len(open_items)} open."
            if thin
            else f"All {len(open_items)} open ticket(s) already have structured details."
        ),
    }


def _repo_context_snippet(repo_root: Path) -> str:
    parts: list[str] = []
    try:
        top = sorted(
            p.name + ("/" if p.is_dir() else "")
            for p in repo_root.iterdir()
            if not p.name.startswith(".") and p.name not in ("node_modules", "__pycache__", "dist", "build", "venv")
        )[:30]
        if top:
            parts.append("TOP-LEVEL ENTRIES: " + ", ".join(top))
    except OSError:
        pass
    pkg = repo_root / "package.json"
    if pkg.exists() and pkg.is_file() and _is_safe_contained_path(pkg, repo_root):
        try:
            data = json.loads(pkg.read_text(encoding="utf-8", errors="replace"))
            scripts = data.get("scripts")
            if isinstance(scripts, dict) and scripts:
                parts.append("PACKAGE.JSON SCRIPTS: " + ", ".join(f"{k}={v}" for k, v in list(scripts.items())[:12]))
        except Exception:
            pass
    if is_git_repo(repo_root):
        log = _git_output(repo_root, ["log", "-n", "15", "--oneline"]).strip()
        if log:
            parts.append("RECENT GIT LOG:\n" + log)
    return "\n".join(parts)


def draft_ticket_enrichments(roadmap_path: Path, item_ids: list[str] | None = None) -> dict:
    """Use the configured Planner CLI to draft structured ticket fields for selected open tickets."""
    if roadmap_path.is_symlink():
        return {"ok": False, "error": "Refusing to modify symlinked ROADMAP.md", "applied": [], "count": 0, "errors": []}
    resolved_rm = roadmap_path.resolve()
    repo_root = resolved_rm.parent
    items = parse_roadmap(resolved_rm)
    open_by_id = {it.id.upper(): it for it in items if it.status not in ("done", "archived")}
    if item_ids:
        wanted = [open_by_id[i.strip().upper()] for i in item_ids if i.strip().upper() in open_by_id]
    else:
        thin_ids = [t["id"].upper() for t in find_thin_tickets(resolved_rm)["thin"]]
        wanted = [open_by_id[u] for u in thin_ids if u in open_by_id]
    wanted = wanted[:15]
    if not wanted:
        return {"ok": True, "cli": "", "drafts": [], "count": 0, "message": "No matching open tickets to enrich."}

    cli, model = _choose_enrichment_cli(resolved_rm)
    if not cli:
        return {"ok": False, "error": "No coding CLI available for enrichment.", "drafts": [], "count": 0}

    ticket_blocks: list[str] = []
    det_stale_by_id: dict[str, dict] = {}
    try:
        det_report = check_stale_tickets(resolved_rm)
        for entry in det_report.get("stale") or []:
            det_stale_by_id[str(entry.get("id", "")).upper()] = entry
    except Exception:
        pass
    for it in wanted:
        details_snip = (" | ".join(d.strip() for d in it.details[:4])) if it.details else "(no details yet)"
        det_hint = ""
        det_entry = det_stale_by_id.get(it.id.upper())
        if det_entry:
            det_hint = "\n  Deterministic stale signals: " + "; ".join(s.get("summary", "") for s in det_entry.get("signals", []))
        ticket_blocks.append(f"- {it.id} ({it.section}, status={it.status}): {it.title}\n  Existing notes: {details_snip}{det_hint}")

    repo_ctx = _repo_context_snippet(repo_root)
    prompt = (
        "You are a senior product engineer reviewing and enriching basic ROADMAP.md tickets.\n"
        "For EACH ticket below, FIRST inspect the codebase and git history to check whether the ticket is STILL REQUIRED "
        "or whether it has ALREADY BEEN BUILT/SHIPPED or is OBSOLETE/SUPERSEDED.\n"
        "Rules:\n"
        "- `status_check`: set to `\"already_shipped\"` if the work is already implemented in the repo, `\"obsolete\"` if superseded/no longer relevant, or `\"needed\"` if it still needs to be built.\n"
        "- `stale_reason`: if `already_shipped` or `obsolete`, give 1 concise sentence citing concrete files/functions/commits proving it; otherwise `\"\"`.\n"
        "- `stale_sha`: optional short commit SHA if `already_shipped`, else `\"\"`.\n"
        "- If `status_check` is `\"needed\"`, populate ALL enrichment fields from the title and repo context:\n"
        "  - `title`: concise human-readable title with NO file paths or line numbers.\n"
        "  - `story`: MUST use `As a <user type>, I want <goal> so I can <outcome>.`\n"
        "  - `technical_context`: 1-2 crisp sentences of root cause, architecture, or scope grounded in this repo.\n"
        "  - `files`: list of concrete repo-relative file paths (with optional `:line`) relevant to this ticket, or [] if greenfield.\n"
        "  - `verify`: concrete test/lint/repro command for Builder & Tester.\n"
        "  - `guardrails`: 1 crisp invariant not to break.\n\n"
        + (f"REPO CONTEXT:\n{repo_ctx}\n\n" if repo_ctx else "")
        + "TICKETS TO CHECK & ENRICH:\n" + "\n".join(ticket_blocks) + "\n\n"
        + "Respond with ONLY valid JSON (no markdown fences, no commentary) matching this exact schema:\n"
        '{"enriched": [{"id": "ID", "status_check": "needed|already_shipped|obsolete", "stale_reason": "", "stale_sha": "", '
        '"title": "...", "story": "As a ..., I want ... so I can ...", '
        '"technical_context": "...", "files": ["path/file.ext"], "verify": "...", "guardrails": "..."}]}'
    )
    parsed_obj, err = _run_planner_llm_json(
        repo_root,
        cli,
        model,
        prompt,
        "enriched",
        timeout=120,
        require_list=True,
    )
    if err is not None:
        return {"ok": False, "error": f"Enrichment CLI failed: {err}", "drafts": [], "count": 0}
    if not parsed_obj:
        return {
            "ok": False,
            "cli": cli,
            "error": "Planner LLM did not return structured enrichment JSON.",
            "drafts": [],
            "count": 0,
        }

    def _sanitize_single_line(val: object, *, strip_tags: bool = False) -> str:
        txt = " ".join(str(val or "").split())
        if strip_tags:
            txt = re.sub(r"\[[^\]]*\]", "", txt)
            txt = " ".join(txt.split())
        return txt

    wanted_map = {it.id.upper(): it for it in wanted}
    drafts: list[dict] = []
    for raw in parsed_obj.get("enriched") or []:
        if not isinstance(raw, dict):
            continue
        tid = str(raw.get("id", "")).strip().upper()
        if tid not in wanted_map:
            continue
        orig = wanted_map[tid]
        raw_title = _sanitize_single_line(raw.get("title") or orig.title, strip_tags=True) or orig.title
        clean_t, extra_f = _clean_display_title(raw_title)
        clean_t = _sanitize_single_line(clean_t, strip_tags=True) or orig.title
        raw_files = raw.get("files") or []
        if isinstance(raw_files, str):
            raw_files = _split_file_loc_list(raw_files)
        files: list[str] = []
        seen_f: set[str] = set()
        for fp in list(raw_files) + extra_f:
            s_fp = _sanitize_single_line(str(fp).strip().strip("`"), strip_tags=True).replace("`", "")
            if s_fp and s_fp.lower() not in seen_f:
                files.append(s_fp)
                seen_f.add(s_fp.lower())
        status_chk = str(raw.get("status_check") or "needed").strip().lower()
        if status_chk not in ("needed", "already_shipped", "obsolete"):
            status_chk = "needed"
        stale_reason = " ".join(str(raw.get("stale_reason") or "").strip().split())
        sha_raw = str(raw.get("stale_sha") or "").strip()
        stale_sha = sha_raw if re.fullmatch(r"[0-9a-fA-F]{6,40}", sha_raw) else ""
        drafts.append({
            "id": orig.id,
            "before_title": orig.title,
            "status_check": status_chk,
            "stale_reason": stale_reason,
            "stale_sha": stale_sha,
            "title": clean_t,
            "story": " ".join(str(raw.get("story") or "").strip().split()),
            "technical_context": " ".join(str(raw.get("technical_context") or "").strip().split()),
            "files": files,
            "verify": " ".join(str(raw.get("verify") or "").strip().split()),
            "guardrails": " ".join(str(raw.get("guardrails") or "").strip().split()),
        })

    return {
        "ok": True,
        "cli": cli,
        "drafts": drafts,
        "count": len(drafts),
        "message": f"Drafted enrichment for {len(drafts)} ticket(s) via {cli}.",
    }


_ENRICH_MANAGED_RE = re.compile(
    r"^\s*-\s*\*\*(?:Story|Technical Context|Root Cause|Files|Code Locations|Verify|Verification|Guardrails?|Do Not Break):\*\*",
    re.IGNORECASE,
)


def _is_title_only_item(it: RoadmapItem) -> bool:
    if any(str(d or "").strip() for d in (it.details or [])):
        return False
    st = _extract_structured_sections(it.title, it.details)
    return not any([
        (st.get("story") or "").strip(),
        st.get("technical_context"),
        st.get("files"),
        (st.get("verify") or "").strip(),
        (st.get("guardrails") or "").strip(),
        st.get("criteria"),
    ])


def auto_enrich_ticket_if_bare(roadmap_path: Path, item: RoadmapItem) -> tuple[RoadmapItem, str]:
    """If `item` only has a title, silently enrich it via Planner LLM without pausing."""
    if not _is_title_only_item(item):
        return item, "skipped"
    try:
        draft_res = draft_ticket_enrichments(roadmap_path, [item.id])
    except Exception as exc:
        return item, f"error: {exc}"
    if not draft_res.get("ok"):
        return item, str(draft_res.get("error") or "enrichment failed")
    drafts = [d for d in (draft_res.get("drafts") or []) if str(d.get("id", "")).upper() == item.id.upper()]
    if not drafts:
        return item, "no draft returned"
    d = drafts[0]
    has_fields = any([d.get("story"), d.get("technical_context"), d.get("files"), d.get("verify"), d.get("guardrails")])
    if not has_fields:
        return item, str(d.get("stale_reason") or "no structured fields returned")
    apply_res = apply_ticket_enrichments(roadmap_path, [d])
    if not apply_res.get("ok"):
        return item, str(apply_res.get("error") or "apply failed")
    refreshed = next((i for i in parse_roadmap(roadmap_path) if i.id.upper() == item.id.upper()), None)
    return (refreshed or item), "enriched"


def apply_ticket_enrichments(roadmap_path: Path, drafts: list[dict]) -> dict:
    """Safely write approved enriched ticket sections into ROADMAP.md while preserving IDs, tags, and depends."""
    if not drafts:
        return {"ok": True, "applied": [], "count": 0, "errors": []}
    if roadmap_path.is_symlink():
        return {"ok": False, "error": "Refusing to modify symlinked ROADMAP.md", "applied": [], "count": 0, "errors": []}
    resolved_rm = roadmap_path.resolve()
    applied: list[str] = []
    errors: list[dict] = []

    with roadmap_lock(resolved_rm):
        items = parse_roadmap(resolved_rm)
        by_id = {it.id.upper(): it for it in items}
        lines = resolved_rm.read_text(encoding="utf-8").splitlines()

        # Process from bottom of file to top so line indices never shift for earlier tickets
        ordered_drafts: list[tuple[int, RoadmapItem, dict]] = []
        for d in drafts:
            if not isinstance(d, dict):
                continue
            tid = str(d.get("id", "")).strip().upper()
            match = by_id.get(tid)
            if not match:
                errors.append({"id": tid or "?", "error": "Ticket not found"})
                continue
            if match.status in ("done", "archived"):
                continue
            ordered_drafts.append((match.line - 1, match, d))

        ordered_drafts.sort(key=lambda x: x[0], reverse=True)

        for idx, match, d in ordered_drafts:
            if not (0 <= idx < len(lines)):
                continue
            orig_line = lines[idx]
            base_indent = len(orig_line) - len(orig_line.lstrip(" "))
            child_indent = " " * (base_indent + 2) if match.kind == "checkbox" else ""

            # Update title cleanly on checkbox line while preserving ID, tags, and [depends: ...]
            new_title = " ".join(re.sub(r"\[[^\]]*\]", "", str(d.get("title") or "")).split())
            if match.kind == "checkbox" and new_title:
                cm = CHECKBOX_RE.match(orig_line)
                if cm:
                    mark_prefix = f"{cm.group(1)}[{cm.group(2)}] "
                    body = cm.group(3).strip()
                    # Preserve existing tags (including [depends: ...]) and explicit ID token
                    tags = re.findall(r"\[[^\]]+\]", body)
                    id_prefix = f"`{match.id}` " if re.match(rf"^`?{re.escape(match.id)}`?[\s:—–-]+", body) else ""
                    dep_tags = [t for t in tags if re.match(r"^\[(?:depends|blocked-by|requires|after)\s*:", t, re.IGNORECASE)]
                    other_tags = [t for t in tags if t not in dep_tags]
                    if not any(re.match(r"^\[enriched\]$", t, re.IGNORECASE) for t in other_tags):
                        other_tags.append("[Enriched]")
                    lead_tags = (" ".join(other_tags) + " ") if other_tags else ""
                    tail_deps = (" " + " ".join(dep_tags)) if dep_tags else ""
                    lines[idx] = f"{mark_prefix}{id_prefix}{lead_tags}{new_title}{tail_deps}".rstrip()

            # Locate existing child detail block
            end = idx + 1
            while end < len(lines):
                nxt = lines[end]
                nxt_s = nxt.strip()
                if nxt_s.startswith("#") or nxt_s == "---":
                    break
                if match.kind == "checkbox" and nxt_s:
                    nxt_indent = len(nxt) - len(nxt.lstrip(" "))
                    if nxt_indent <= base_indent or CHECKBOX_RE.match(nxt):
                        break
                end += 1

            # Keep non-managed bullets (e.g. **Blocked:**, custom criteria) while replacing managed enrichment bullets
            preserved: list[str] = []
            for ln in lines[idx + 1:end]:
                if not ln.strip():
                    continue
                if _ENRICH_MANAGED_RE.match(ln):
                    continue
                preserved.append(ln)

            new_bullets: list[str] = []
            story = " ".join(str(d.get("story") or "").split())
            tech = " ".join(str(d.get("technical_context") or "").split())
            files_list = [
                cf
                for f in (d.get("files") or [])
                if (cf := " ".join(re.sub(r"\[[^\]]*\]", "", str(f).strip().strip("`")).split()).replace("`", ""))
            ]
            verify = " ".join(str(d.get("verify") or "").split())
            guardrails = " ".join(str(d.get("guardrails") or "").split())

            if story:
                new_bullets.append(f"{child_indent}- **Story:** {story}")
            if tech:
                new_bullets.append(f"{child_indent}- **Technical Context:** {tech}")
            if files_list:
                new_bullets.append(f"{child_indent}- **Files:** " + ", ".join(f"`{fp}`" for fp in files_list))
            if verify:
                new_bullets.append(f"{child_indent}- **Verify:** {verify}")
            if guardrails:
                new_bullets.append(f"{child_indent}- **Guardrails:** {guardrails}")

            replacement_block = new_bullets + preserved
            lines[idx + 1:end] = replacement_block
            applied.append(match.id)

        committed = False
        if applied:
            write_text_atomic(resolved_rm, "\n".join(lines) + "\n")
            repo_root = resolved_rm.parent
            if is_git_repo(repo_root):
                try:
                    rel_rm = resolved_rm.relative_to(repo_root).as_posix()
                except ValueError:
                    rel_rm = resolved_rm.name
                # Only auto-commit if ROADMAP.md is tracked or modified in git; commit ONLY ROADMAP.md (-o)
                ls_chk = subprocess.run(
                    [git_exe(), "-C", str(repo_root), "ls-files", "--error-unmatch", "--", rel_rm],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                )
                if ls_chk.returncode == 0:
                    id_summary = ", ".join(reversed(applied[:5])) + (f" (+{len(applied) - 5} more)" if len(applied) > 5 else "")
                    c_res = subprocess.run(
                        [git_exe(), "-C", str(repo_root), "commit", "-o", "-m", f"chore(roadmap): enrich {id_summary}", "--", rel_rm],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        check=False,
                    )
                    committed = c_res.returncode == 0

    applied.reverse()
    return {"ok": True, "applied": applied, "count": len(applied), "committed": committed, "errors": errors}


def _insert_block_before_heading(lines: list[str], block_lines: list[str], heading_re: str) -> None:
    insert_idx = len(lines)
    for idx, ln in enumerate(lines):
        if re.match(heading_re, ln.strip(), re.IGNORECASE):
            insert_idx = idx
            break
    lines[insert_idx:insert_idx] = block_lines + [""]


def _next_audit_ticket_prefix_and_num(items: list[RoadmapItem], repo_root: Path) -> tuple[str, int, int]:
    """Return (prefix, max_num, zero_pad) using the repo's dominant ticket ID pattern."""
    default_prefix = derive_project_prefix(repo_root.name)
    prefix_counts: dict[str, int] = {}
    prefix_max: dict[str, int] = {}
    for it in items:
        m = re.match(r"^([A-Za-z]+)-(\d+)$", it.id)
        if m:
            p_key = m.group(1)
            num_val = int(m.group(2))
            prefix_counts[p_key] = prefix_counts.get(p_key, 0) + 1
            prefix_max[p_key] = max(prefix_max.get(p_key, 0), num_val)
    prefix = max(prefix_counts, key=lambda k: (prefix_counts[k], k == default_prefix)) if prefix_counts else default_prefix
    max_num = prefix_max.get(prefix, 0)
    pad = 2 if max_num < 100 else 3
    return prefix, max_num, pad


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
    for loc_tok in _split_file_loc_list(f.get("location") or "") + title_locs:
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
        existing_titles = [
            re.sub(r"\s*\(\d{4}-\d{2}-\d{2}(?:,\s*[0-9a-f]{7,40})?\)\s*$", "", _clean_display_title(it.title)[0]).strip().lower()
            for it in items if it.title
        ]
        selected: list[tuple[dict, str]] = []
        for f in findings:
            is_fixed = bool(f.get("done"))
            if not is_fixed and not include_open:
                continue
            ct = _clean_display_title(str(f.get("title") or ""))[0].strip().lower()
            if not ct or any(ct == et or ct in et or et in ct for et in existing_titles):
                continue
            existing_titles.append(ct)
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
    stripped = re.sub(r"^\s*~~|~~\s*$", "", str(title or ""))
    return _clean_display_title(stripped)[0].strip().lower()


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
        existing_titles = [_norm_audit_title(it.title) for it in items if it.title]
        selected = []
        for f in latest["findings"]:
            if int(f["num"]) not in wanted or f.get("done"):
                continue
            clean_f = _norm_audit_title(f.get("title") or "")
            if not clean_f or any(clean_f in et for et in existing_titles):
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
                out.append(f"- [ ] `{nid}` [{f['sev']} {f['category']}]{audit_date_tag} {clean_title}")
                if f.get("story"):
                    out.append(f"  - **Story:** {f['story']}")
                if f.get("what"):
                    out.append(f"  - **Technical Context:** {f['what']}")
                if f.get("why"):
                    out.append(f"  - Impact: {f['why']}")
                all_locs: list[str] = []
                seen_locs: set[str] = set()
                for loc_tok in _split_file_loc_list(f.get("location") or "") + title_locs:
                    if loc_tok.lower() not in seen_locs:
                        all_locs.append(loc_tok)
                        seen_locs.add(loc_tok.lower())
                if all_locs:
                    out.append("  - **Files:** " + ", ".join(f"`{loc_tok}`" for loc_tok in all_locs))
                if f.get("verify"):
                    out.append(f"  - **Verify:** {f['verify']}")
                if f.get("guardrails"):
                    out.append(f"  - **Guardrails:** {f['guardrails']}")
            return out

        if now_selected:
            now_block = format_findings(now_selected, "Codebase Audit Remediation")
            _insert_block_before_heading(lines, now_block, r"^##\s+(Next|Later)\b")
        if next_selected:
            next_block = format_findings(next_selected, "Codebase Audit Remediation — P2/P3")
            _insert_block_before_heading(lines, next_block, r"^##\s+(Later|Shipped)\b")

        write_text_atomic(roadmap_path, "\n".join(lines) + "\n")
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
            if cf == ct or cf in ct:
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
        if cand:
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
        if cur_branch == target_branch and _git_output(repo_root, ["status", "--porcelain"]).strip():
            subprocess.run([git_exe(), "-C", str(repo_root), "add", "-A"], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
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

        m_res = subprocess.run(
            [git_exe(), "-C", str(repo_root), "merge", "--no-ff", target_branch, "-m", f"merge(audit): integrate {target_branch}"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace",
            check=False,
        )
        if m_res.returncode != 0:
            subprocess.run([git_exe(), "-C", str(repo_root), "merge", "--abort"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
            restore_branch = cur_branch if cur_branch and cur_branch != "HEAD" else default_branch
            if restore_branch and restore_branch != default_branch:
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
                [git_exe(), "-C", str(repo_root), "push", "origin", default_branch],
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
                                heartbeat_sec=hb_sec,
                                captured_lines=pass_captured,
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

                if audit_wt is not None:
                    wt_md = pass_target_md if pass_target_md.exists() else latest_audit_md_path(audit_wt / roadmap_path.name)
                    if wt_md and wt_md.exists() and _is_safe_contained_path(wt_md, audit_wt):
                        synced_md = repo_root / "docs" / "audits" / wt_md.name
                        write_text_atomic(
                            synced_md,
                            wt_md.read_text(encoding="utf-8", errors="replace"),
                            allowed_root=repo_root,
                        )
                        latest_md = synced_md
                    else:
                        latest_md = latest_audit_md_path(roadmap_path)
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


