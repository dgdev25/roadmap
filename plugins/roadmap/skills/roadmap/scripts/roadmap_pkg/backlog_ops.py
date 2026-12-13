"""Backlog re-sequencing, stale-ticket detection, and LLM ticket enrichment (stdlib only)."""

from __future__ import annotations

import datetime
import json
import os
import re
import subprocess
from pathlib import Path

from . import resolve_override
from .cli_models import (
    _sanitize_model_id,
    command_for_cli,
    detect_installed_clis,
    effective_models,
    effective_roles,
    git_exe,
)
from .git_ops import is_git_repo, worktree_branch_for, worktree_path_for
from .parser import (
    CHECKBOX_RE,
    RoadmapItem,
    _clean_display_title,
    _extract_blocked_block,
    _extract_completed_block,
    _extract_completed_sha,
    _extract_structured_sections,
    analyze_dependencies,
    parse_roadmap,
)
from .storage import (
    _is_safe_contained_path,
    load_config,
    roadmap_lock,
    write_text_atomic,
)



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
    from .runner import active_runs_info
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


