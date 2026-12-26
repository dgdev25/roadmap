"""Deterministic ROADMAP.md parser, dependency analyzer, and status updater (stdlib only)."""

from __future__ import annotations

import datetime
import heapq
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

from .git_ops import check_ticket_branch_merged
from .storage import record_completion_time, roadmap_lock, write_text_atomic

CHECKBOX_RE = re.compile(r"^(\s*-\s*)\[([ xX~!/pP-])\]\s+(.*)$")
STORY_HEADING_RE = re.compile(r"^(#{3,4})\s+`?([A-Z][A-Z0-9]+-\d+)`?\s*[—–-]\s*(.+)$")
ID_PREFIX_RE = re.compile(r"^`?([A-Z][A-Z0-9]+-\d+)`?[\s:—–-]+(.+)$")
TAG_RE = re.compile(r"\[([^\]]+)\]")
DEP_TAG_RE = re.compile(r"^(?:depends(?:-on)?|blocked(?:-by)?|requires|after)\s*:\s*(.+)$", re.IGNORECASE)
DEP_LINE_RE = re.compile(r"(?:depends\s+on|blocked\s+by|requires)\s*:\s*(.+)$", re.IGNORECASE)
ID_TOKEN_RE = re.compile(r"\b([A-Z][A-Z0-9]+-\d+)\b")

_TLD_RE = re.compile(r"\.(?:com|io|dev|app|org|net|co|ai|uk|gg|xyz|sh|tech|cloud)$", re.IGNORECASE)
_COMPOUND_PREFIXES = (
    "my", "get", "go", "pro", "open", "auto", "super", "meta",
    "dev", "web", "app", "cloud", "smart", "fast", "quick", "easy",
)
_COMPOUND_SUFFIXES = (
    "cms", "app", "hub", "kit", "lab", "ops", "cli", "api", "pro", "bot",
    "pay", "sync", "flow", "desk", "base", "grid", "core", "map", "studio",
    "cloud", "forge", "stack", "shop", "mail", "docs", "board",
)


def derive_project_prefix(project_name: str) -> str:
    """Derive a crisp 2-4 letter uppercase ticket prefix from a repo/project name (e.g. ForgeCMS -> FC, mycalenda.com -> MC)."""
    cleaned = _TLD_RE.sub("", (project_name or "").strip())
    # Split on separators and camelCase / acronym boundaries
    raw_tokens = [t for t in re.split(r"[^A-Za-z0-9]+", cleaned) if t]
    words: list[str] = []
    for tok in raw_tokens:
        parts = re.findall(r"[A-Z]+(?=[A-Z][a-z]|$)|[A-Z]?[a-z]+|[0-9]+", tok)
        words.extend(p for p in parts if p and p[0].isalpha())
    if len(words) == 1:
        w = words[0].lower()
        split_done = False
        for pref in _COMPOUND_PREFIXES:
            if w.startswith(pref) and len(w) - len(pref) >= 3:
                words = [pref, w[len(pref):]]
                split_done = True
                break
        if not split_done:
            for suf in _COMPOUND_SUFFIXES:
                if w.endswith(suf) and len(w) - len(suf) >= 3:
                    words = [w[:-len(suf)], suf]
                    break
    if len(words) >= 2:
        return "".join(w[0].upper() for w in words[:4])
    if len(words) == 1:
        letters = re.sub(r"[^A-Za-z]", "", words[0]).upper()
        if len(letters) >= 2:
            return letters[:2]
        if len(letters) == 1:
            return letters + "X"
    return "PR"


@dataclass
class RoadmapItem:
    id: str
    title: str
    section: str
    status: str  # todo | in_progress | blocked | parked | done | archived
    tags: list[str]
    line: int
    kind: str  # checkbox | story_heading
    details: list[str] = field(default_factory=list)
    depends_on: list[str] = field(default_factory=list)
    missing_depends: list[str] = field(default_factory=list)
    waiting_on: list[str] = field(default_factory=list)
    order: int = 0
    completed_summary: str = ""
    completed_details: list[str] = field(default_factory=list)
    blocked_reason: str = ""
    blocked_resolve: str = ""


def extract_deps(tags: list[str], details: list[str], self_id: str) -> list[str]:
    deps: list[str] = []
    for t in tags:
        m = DEP_TAG_RE.match(t.strip())
        if m:
            deps.extend(ID_TOKEN_RE.findall(m.group(1).upper()))
    for line in details:
        m = DEP_LINE_RE.search(line)
        if m:
            deps.extend(ID_TOKEN_RE.findall(m.group(1).upper()))
    seen: set[str] = set()
    out: list[str] = []
    for d in deps:
        if d != self_id and d not in seen:
            seen.add(d)
            out.append(d)
    return out


def analyze_dependencies(items: list[RoadmapItem]) -> dict:
    """Detect unknown dependency IDs, dependency cycles, and the longest open critical path."""
    by_id = {it.id.upper(): it for it in items}
    missing_deps: list[dict] = []
    indeg: dict[str, int] = {it.id.upper(): 0 for it in items}
    children: dict[str, list[str]] = {it.id.upper(): [] for it in items}
    for it in items:
        uid = it.id.upper()
        missing = list(it.missing_depends)
        for dep in it.depends_on:
            du = dep.upper()
            if du not in by_id:
                if dep not in missing:
                    missing.append(dep)
            elif du != uid:
                children[du].append(uid)
                indeg[uid] += 1
        if missing:
            missing_deps.append({"id": it.id, "missing": missing})

    q = [uid for uid, deg in indeg.items() if deg == 0]
    visited = 0
    while q:
        u = q.pop()
        visited += 1
        for v in children[u]:
            indeg[v] -= 1
            if indeg[v] == 0:
                q.append(v)
    cycle_ids = [by_id[uid].id for uid, deg in indeg.items() if deg > 0]

    # Longest open dependency chain (iterative topological DP — O(V+E), no RecursionError)
    open_ids = {it.id.upper() for it in items if it.status not in ("done", "archived") and it.id not in cycle_ids}
    open_indeg: dict[str, int] = {uid: 0 for uid in open_ids}
    for uid in open_ids:
        for ch in children.get(uid, []):
            if ch in open_ids:
                open_indeg[ch] += 1
    topo: list[str] = [uid for uid, deg in open_indeg.items() if deg == 0]
    t_idx = 0
    while t_idx < len(topo):
        u = topo[t_idx]
        t_idx += 1
        for ch in children.get(u, []):
            if ch in open_ids:
                open_indeg[ch] -= 1
                if open_indeg[ch] == 0:
                    topo.append(ch)
    best_len: dict[str, int] = {}
    next_hop: dict[str, str | None] = {}
    for uid in reversed(topo):
        b_len = 1
        b_next: str | None = None
        for ch in children.get(uid, []):
            if ch in best_len and best_len[ch] + 1 > b_len:
                b_len = best_len[ch] + 1
                b_next = ch
        best_len[uid] = b_len
        next_hop[uid] = b_next
    best_start = max(best_len, key=lambda u: best_len[u], default=None)
    critical_path: list[str] = []
    cur_u = best_start
    while cur_u is not None:
        critical_path.append(by_id[cur_u].id)
        cur_u = next_hop.get(cur_u)

    return {
        "missing_deps": missing_deps,
        "cycles": cycle_ids,
        "critical_path": critical_path,
    }


def _priority_sort_key(it: RoadmapItem, idx: int) -> tuple[int, int, int]:
    """Return (horizon_rank, severity_rank, doc_order) for priority-aware topological sorting.

    Severity ranks within a horizon:
      P0 -> 0, P1 -> 1, untagged/planned -> 2, P2 -> 3, P3 -> 4.
    """
    sec = (it.section or "").strip().lower()
    if sec.startswith("now"):
        horizon = 0
    elif sec.startswith("next"):
        horizon = 1
    elif sec.startswith("later"):
        horizon = 2
    elif sec.startswith("shipped"):
        horizon = 3
    else:
        horizon = 0

    sev = 2
    for tag in it.tags:
        m = re.match(r"^P([0-3])\b", tag.strip(), re.IGNORECASE)
        if m:
            p = int(m.group(1))
            sev = p if p <= 1 else p + 1
            break
    return (horizon, sev, idx)


def sort_dev_order(items: list[RoadmapItem]) -> list[RoadmapItem]:
    """Topological sort by explicit dependencies, breaking ties by (horizon, severity, doc_order)."""
    by_id = {it.id.upper(): idx for idx, it in enumerate(items)}
    n = len(items)
    in_deg = [0] * n
    adj: list[list[int]] = [[] for _ in range(n)]

    for idx, it in enumerate(items):
        valid_deps: list[str] = []
        missing: list[str] = []
        for dep in it.depends_on:
            dep_u = dep.upper()
            if dep_u in by_id:
                dep_idx = by_id[dep_u]
                adj[dep_idx].append(idx)
                in_deg[idx] += 1
                valid_deps.append(items[dep_idx].id)
            else:
                missing.append(dep)
        it.depends_on = valid_deps
        it.missing_depends = missing

    keys = [_priority_sort_key(it, i) for i, it in enumerate(items)]
    heap: list[tuple[tuple[int, int, int], int]] = [(keys[i], i) for i in range(n) if in_deg[i] == 0]
    heapq.heapify(heap)
    ordered_indices: list[int] = []
    visited = [False] * n

    while len(ordered_indices) < n:
        if not heap:
            # Break any dependency cycle deterministically by priority/document order
            next_unvisited = min((i for i in range(n) if not visited[i]), key=lambda i: keys[i])
            heapq.heappush(heap, (keys[next_unvisited], next_unvisited))
        _, u = heapq.heappop(heap)
        if visited[u]:
            continue
        visited[u] = True
        ordered_indices.append(u)
        for v in adj[u]:
            in_deg[v] -= 1
            if in_deg[v] == 0 and not visited[v]:
                heapq.heappush(heap, (keys[v], v))

    done_ids = {it.id.upper() for it in items if it.status in ("done", "archived")}
    result: list[RoadmapItem] = []
    for pos, idx in enumerate(ordered_indices, 1):
        it = items[idx]
        it.order = pos
        it.waiting_on = [d for d in it.depends_on if d.upper() not in done_ids]
        result.append(it)
    return result


def parse_roadmap(path: Path) -> list[RoadmapItem]:
    lines = path.read_text(encoding="utf-8").splitlines()
    items: list[RoadmapItem] = []
    current_h2 = "Roadmap"
    current_h3 = ""
    auto_idx = 0

    i = 0
    total_lines = len(lines)
    while i < total_lines:
        raw = lines[i]
        lineno = i + 1
        stripped = raw.strip()

        if stripped.startswith("## ") and not stripped.startswith("### "):
            current_h2 = stripped[3:].strip()
            current_h3 = ""
            i += 1
            continue

        sm = STORY_HEADING_RE.match(stripped)
        if sm:
            item_id = sm.group(2)
            rest = sm.group(3).strip()
            status = "todo"
            if "✅" in rest or "[DONE]" in rest.upper():
                status = "done"
            elif "[IN PROGRESS]" in rest.upper() or "🔄" in rest:
                status = "in_progress"
            elif "[BLOCKED]" in rest.upper():
                status = "blocked"
            elif "[PARKED]" in rest.upper() or "⏸" in rest:
                status = "parked"
            elif "[ARCHIVED]" in rest.upper():
                status = "archived"
            tags = [t for t in TAG_RE.findall(rest) if t.upper() not in ("DONE", "IN PROGRESS", "BLOCKED", "PARKED", "ARCHIVED")]
            clean_title = re.sub(r"`\s*`", "", TAG_RE.sub("", rest)).replace("✅", "").replace("🔄", "").replace("⏸️", "").replace("⏸", "").strip()
            section = f"{current_h2} · {current_h3}" if current_h3 else current_h2

            details: list[str] = []
            j = i + 1
            while j < total_lines:
                nxt = lines[j].strip()
                if nxt.startswith("#") or nxt == "---":
                    break
                if nxt:
                    details.append(lines[j].rstrip())
                j += 1

            deps = extract_deps(tags, details, item_id)
            display_tags = [t for t in tags if not DEP_TAG_RE.match(t.strip())]
            items.append(RoadmapItem(item_id, clean_title, section, status, display_tags, lineno, "story_heading", details, deps))
            i = j
            continue

        if stripped.startswith("### "):
            current_h3 = stripped[4:].strip()
            i += 1
            continue

        cm = CHECKBOX_RE.match(raw)
        if cm:
            indent = len(raw) - len(raw.lstrip(" "))
            mark = cm.group(2)
            body = cm.group(3).strip()
            if mark in ("x", "X"):
                status = "done"
            elif mark in ("~", "/"):
                status = "in_progress"
            elif mark == "!":
                status = "blocked"
            elif mark in ("p", "P"):
                status = "parked"
            elif mark == "-":
                status = "archived"
            else:
                status = "todo"
            tags = TAG_RE.findall(body)
            if status == "todo" and any(
                t.lower().startswith("blocked") and not DEP_TAG_RE.match(t.strip())
                for t in tags
            ):
                status = "blocked"
            elif status == "todo" and any(t.strip().lower() == "parked" for t in tags):
                status = "parked"
            elif status == "todo" and any(t.strip().lower() == "archived" for t in tags):
                status = "archived"
            im = ID_PREFIX_RE.match(body)
            if im:
                item_id = im.group(1)
                clean_title = re.sub(r"`\s*`", "", TAG_RE.sub("", im.group(2))).strip()
            else:
                auto_idx += 1
                item_id = f"RM-{auto_idx:02d}"
                clean_title = re.sub(r"`\s*`", "", TAG_RE.sub("", body)).strip()
            section = f"{current_h2} · {current_h3}" if current_h3 else current_h2

            details = []
            j = i + 1
            while j < total_lines:
                nxt_raw = lines[j]
                nxt = nxt_raw.strip()
                if not nxt:
                    j += 1
                    continue
                nxt_indent = len(nxt_raw) - len(nxt_raw.lstrip(" "))
                if nxt.startswith("#") or nxt == "---" or nxt_indent <= indent:
                    break
                if CHECKBOX_RE.match(nxt_raw):
                    break
                details.append(nxt_raw.rstrip())
                j += 1

            deps = extract_deps(tags, details, item_id)
            display_tags = [t for t in tags if not DEP_TAG_RE.match(t.strip())]
            items.append(RoadmapItem(item_id, clean_title, section, status, display_tags, lineno, "checkbox", details, deps))
            i = j
            continue

        i += 1

    return sort_dev_order(items)


def set_item_status(
    path: Path,
    target_id: str,
    new_status: str,
    sha: str | None,
    summary: str | None = None,
    done_details: list[str] | None = None,
    blocked_reason: str | None = None,
    blocked_resolve: str | None = None,
) -> bool:
    items = parse_roadmap(path)
    match = next((it for it in items if it.id.lower() == target_id.lower()), None)
    if not match:
        return False

    if new_status == "done":
        merged_ok, merge_err = check_ticket_branch_merged(path.resolve().parent, match.id)
        if not merged_ok:
            raise RuntimeError(merge_err)
    if new_status == "blocked":
        if not (blocked_reason and blocked_reason.strip()) or not (blocked_resolve and blocked_resolve.strip()):
            raise RuntimeError(
                "Moving a ticket to blocked requires both a simple reason (--reason) and what it will take to resolve (--resolve)."
            )

    lines = path.read_text(encoding="utf-8").splitlines()
    idx = match.line - 1
    orig = lines[idx]
    today = datetime.date.today().isoformat()
    stamp = f" ({today}, {sha[:7]})" if sha else f" ({today})"

    if match.kind == "checkbox":
        mark_map = {"todo": " ", "in_progress": "~", "blocked": "!", "parked": "p", "done": "x", "archived": "-"}
        m = CHECKBOX_RE.match(orig)
        if not m:
            return False
        body = re.sub(r"\s*\(\d{4}-\d{2}-\d{2}(?:,\s*[0-9a-f]{7,40})?\)\s*$", "", m.group(3)).strip()
        suffix = stamp if new_status == "done" else ""
        lines[idx] = f"{m.group(1)}[{mark_map[new_status]}] {body}{suffix}"
        child_indent = " " * (len(orig) - len(orig.lstrip(" ")) + 2)
    else:
        cleaned = re.sub(r"\s*(\[DONE\]|\[IN PROGRESS\]|\[BLOCKED\]|\[PARKED\]|\[ARCHIVED\]|✅|🔄|⏸️|⏸)\s*", " ", orig).strip()
        badge = {"todo": "", "in_progress": " [IN PROGRESS]", "blocked": " [BLOCKED]", "parked": " [PARKED]", "done": " ✅", "archived": " [ARCHIVED]"}[new_status]
        lines[idx] = f"{cleaned}{badge}"
        child_indent = ""

    if new_status == "done" and summary and summary.strip():
        clean_sum = " ".join(summary.strip().split())
        new_block = [f"{child_indent}- **Completed:** {clean_sum}{stamp}"]
        for d in (done_details or []):
            ds = " ".join(d.strip().split())
            if ds:
                new_block.append(f"{child_indent}  - {ds}")
        end = idx + 1
        existing_start = None
        existing_end = None
        base_indent = len(orig) - len(orig.lstrip(" "))
        while end < len(lines):
            nxt = lines[end]
            nxt_s = nxt.strip()
            if nxt_s.startswith("#") or nxt_s == "---":
                break
            if match.kind == "checkbox" and nxt_s:
                nxt_indent = len(nxt) - len(nxt.lstrip(" "))
                if nxt_indent <= base_indent or CHECKBOX_RE.match(nxt):
                    break
            if re.match(r"^\s*-\s*\*\*Completed:\*\*", nxt, re.IGNORECASE):
                existing_start = end
                comp_indent = len(nxt) - len(nxt.lstrip(" "))
                j = end + 1
                while j < len(lines) and lines[j].strip() and (len(lines[j]) - len(lines[j].lstrip(" "))) > comp_indent:
                    j += 1
                existing_end = j
            end += 1
        if existing_start is not None and existing_end is not None:
            lines[existing_start:existing_end] = new_block
        else:
            insert_at = end
            while insert_at > idx + 1 and not lines[insert_at - 1].strip():
                insert_at -= 1
            lines[insert_at:insert_at] = new_block

    # Manage - **Blocked:** block (write/replace when blocked, remove when unblocked)
    base_indent = len(orig) - len(orig.lstrip(" "))
    b_end = idx + 1
    b_start = None
    b_stop = None
    while b_end < len(lines):
        nxt = lines[b_end]
        nxt_s = nxt.strip()
        if nxt_s.startswith("#") or nxt_s == "---":
            break
        if match.kind == "checkbox" and nxt_s:
            nxt_indent = len(nxt) - len(nxt.lstrip(" "))
            if nxt_indent <= base_indent or CHECKBOX_RE.match(nxt):
                break
        if re.match(r"^\s*-\s*\*\*Blocked:\*\*", nxt, re.IGNORECASE):
            b_start = b_end
            blk_indent = len(nxt) - len(nxt.lstrip(" "))
            j = b_end + 1
            while j < len(lines) and lines[j].strip() and (len(lines[j]) - len(lines[j].lstrip(" "))) > blk_indent:
                j += 1
            b_stop = j
            break
        b_end += 1

    if new_status == "blocked":
        clean_reason = " ".join((blocked_reason or "").strip().split())
        clean_resolve = " ".join((blocked_resolve or "").strip().split())
        blk_lines = [
            f"{child_indent}- **Blocked:** {clean_reason}",
            f"{child_indent}  - **To resolve:** {clean_resolve}",
        ]
        if b_start is not None and b_stop is not None:
            lines[b_start:b_stop] = blk_lines
        else:
            insert_at = b_end
            while insert_at > idx + 1 and not lines[insert_at - 1].strip():
                insert_at -= 1
            lines[insert_at:insert_at] = blk_lines
    elif b_start is not None and b_stop is not None:
        del lines[b_start:b_stop]

    write_text_atomic(path, "\n".join(lines) + "\n")
    if new_status == "done":
        record_completion_time(path, match.id)
    return True



def render_terminal(items: list[RoadmapItem], roadmap_path: Path, board_url: str) -> str:
    use_color = sys.stdout.isatty() and not os.environ.get("NO_COLOR")
    c_reset = "\033[0m" if use_color else ""
    c_green = "\033[32m" if use_color else ""
    c_yellow = "\033[33m" if use_color else ""
    c_red = "\033[31m" if use_color else ""
    c_dim = "\033[2m" if use_color else ""
    c_bold = "\033[1m" if use_color else ""

    active_items = [i for i in items if i.status != "archived"]
    total = len(active_items)
    done = sum(1 for i in active_items if i.status == "done")
    in_prog = sum(1 for i in active_items if i.status == "in_progress")
    blocked = sum(1 for i in active_items if i.status == "blocked")
    parked = sum(1 for i in active_items if i.status == "parked")
    archived = len(items) - total
    pct = int(round((done / total) * 100)) if total else 0
    bar_w = 24
    filled = int(round((done / total) * bar_w)) if total else 0
    bar = "█" * filled + "░" * (bar_w - filled)
    parked_str = f"  {c_dim}parked: {parked}{c_reset}" if parked else ""
    archived_str = f"  {c_dim}archived: {archived}{c_reset}" if archived else ""

    out = [
        f"{c_bold}ROADMAP{c_reset}  [{c_green}{bar}{c_reset}] {done}/{total} ({pct}%)  "
        f"{c_yellow}in-progress: {in_prog}{c_reset}  {c_red}blocked: {blocked}{c_reset}{parked_str}{archived_str}  (dev order)",
        f"{c_dim}File:  file://{roadmap_path.resolve()}{c_reset}",
        f"{c_dim}Board: {board_url}{c_reset}",
        "",
    ]

    last_section = None
    glyph = {
        "done": f"{c_green}[x]{c_reset}",
        "in_progress": f"{c_yellow}[~]{c_reset}",
        "blocked": f"{c_red}[!]{c_reset}",
        "parked": f"{c_dim}[p]{c_reset}",
        "archived": f"{c_dim}[-]{c_reset}",
        "todo": "[ ]",
    }
    for it in active_items:
        if it.section != last_section:
            out.append(f"{c_bold}{it.section}{c_reset}")
            last_section = it.section
        dep_str = f" {c_yellow}(after: {', '.join(it.waiting_on)}){c_reset}" if it.waiting_on else ""
        tag_str = f" {c_dim}{' '.join('[' + t + ']' for t in it.tags)}{c_reset}" if it.tags else ""
        out.append(f"  {glyph[it.status]} #{it.order:<2} {it.id:<10} {it.title}{dep_str}{tag_str}")

    return "\n".join(out)


def _epic_slug_and_label(section: str) -> tuple[str, str]:
    label = section.split(" · ")[-1].strip() if " · " in section else section.strip()
    label = re.sub(r"\s*\([^)]*\)\s*$", "", label).strip() or "Roadmap"
    slug = re.sub(r"[^a-z0-9]+", "-", label.lower()).strip("-") or "roadmap"
    return slug, label


def _extract_blocked_block(details: list[str]) -> tuple[str, str, list[str]]:
    """Split ticket details into (blocked_reason, blocked_resolve, remaining_details)."""
    reason = ""
    resolve = ""
    overview: list[str] = []
    i = 0
    while i < len(details):
        line = details[i]
        m = re.match(r"^(\s*)-\s*\*\*Blocked:\*\*\s*(.+)$", line, re.IGNORECASE)
        if m:
            blk_indent = len(m.group(1))
            reason = m.group(2).strip()
            i += 1
            res_parts: list[str] = []
            while i < len(details):
                nxt = details[i]
                nxt_indent = len(nxt) - len(nxt.lstrip(" "))
                if nxt_indent > blk_indent:
                    rm = re.match(r"^\s*-\s*(?:\*\*To resolve:\*\*|To resolve:)\s*(.+)$", nxt, re.IGNORECASE)
                    res_parts.append(rm.group(1).strip() if rm else re.sub(r"^\s*-\s*", "", nxt).strip())
                    i += 1
                else:
                    break
            resolve = " ".join(p for p in res_parts if p).strip()
            continue
        overview.append(line)
        i += 1
    return reason, resolve, overview


def _extract_completed_block(details: list[str]) -> tuple[str, list[str], list[str]]:
    """Split ticket details into (completed_summary, completed_sub_bullets, remaining_overview_details)."""
    summary = ""
    comp_bullets: list[str] = []
    overview: list[str] = []
    i = 0
    while i < len(details):
        line = details[i]
        m = re.match(r"^(\s*)-\s*\*\*Completed:\*\*\s*(.+)$", line, re.IGNORECASE)
        if m:
            comp_indent = len(m.group(1))
            summary = m.group(2).strip()
            i += 1
            while i < len(details):
                nxt = details[i]
                nxt_indent = len(nxt) - len(nxt.lstrip(" "))
                if nxt_indent > comp_indent:
                    comp_bullets.append(re.sub(r"^\s*-\s*", "", nxt).strip())
                    i += 1
                else:
                    break
            continue
        overview.append(line)
        i += 1
    return summary, comp_bullets, overview


def _extract_completed_sha(summary: str) -> str:
    m = re.search(r"\(\d{4}-\d{2}-\d{2},\s*([0-9a-f]{7,40})\)", summary)
    return m.group(1) if m else ""


def _extract_story(details: list[str]) -> str:
    for line in details:
        m = re.match(r"^\s*-\s*\*\*Story:\*\*\s*(.+)$", line, re.IGNORECASE)
        if m:
            return m.group(1).strip()
    for line in details:
        if re.match(r"^\s*-\s*\*\*Completed:\*\*", line, re.IGNORECASE):
            continue
        s = re.sub(r"^\s*-\s*", "", line).strip()
        if s and not s.lower().startswith("**acceptance criteria"):
            return s
    return ""


_FILE_LOC_TOKEN_RE = re.compile(
    r"^(?:\./)?[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+\.[A-Za-z0-9]{1,8}(?::\d+(?:(?:,|-)\d+)*)?$"
)
_USER_STORY_RE = re.compile(r"^as\s+(?:a|an)\s+.+,\s*i\s+want\b", re.IGNORECASE)
_INLINE_REPRO_RE = re.compile(r"\(repro:\s*([^)]+)\)\.?\s*$", re.IGNORECASE)


def _split_file_loc_list(raw: str) -> list[str]:
    """Split a comma/semicolon list of file[:line[,line]] references while keeping `file.ts:49,213` intact."""
    cleaned = raw.strip().strip("`").strip()
    if not cleaned:
        return []
    parts = re.split(
        r"\s*;\s*|\s*,\s*(?=`|(?:\./)?[A-Za-z0-9_.-]+/|(?:\./)?[A-Za-z_][A-Za-z0-9_.-]*\.[A-Za-z][A-Za-z0-9]{0,9}\b|\.[A-Za-z][A-Za-z0-9_.-]*\b|(?:Dockerfile|Makefile|Justfile|Procfile|Vagrantfile)\b)",
        cleaned,
    )
    out: list[str] = []
    for p in parts:
        tok = p.strip().strip("`").strip()
        if tok:
            out.append(tok)
    return out


def _one_line(value: object) -> str:
    """Join text onto one line. splitlines() is what the parser splits on, so nothing can start a new ticket."""
    return " ".join(part.strip() for part in str(value).splitlines() if part.strip())


def _clean_display_title(title: str) -> tuple[str, list[str]]:
    """Strip trailing `(path/to/file.ext:line, ...)` code locations from a ticket title for clean display."""
    t = (title or "").strip()
    m = re.search(r"\s*\(([^()]+)\)\s*$", t)
    if not m:
        return t, []
    tokens = _split_file_loc_list(m.group(1))
    if not tokens or not all(_FILE_LOC_TOKEN_RE.match(tok) for tok in tokens):
        return t, []
    clean = t[:m.start()].rstrip(" —-:")
    if not clean:
        return t, []
    return clean, tokens


def _extract_structured_sections(title: str, details: list[str]) -> dict:
    """Parse a ticket's title and overview detail bullets into structured display & LLM sections."""
    display_title, title_files = _clean_display_title(title)
    story = ""
    is_user_story = False
    technical_context: list[str] = []
    repro = ""
    files: list[str] = list(title_files)
    verify = ""
    guardrails = ""
    criteria: list[str] = []

    def add_files(raw_list: list[str]) -> None:
        seen = {f.lower() for f in files}
        for fp in raw_list:
            if fp and fp.lower() not in seen:
                files.append(fp)
                seen.add(fp.lower())

    def peel_inline_repro(text: str) -> str:
        nonlocal repro
        m_rep = _INLINE_REPRO_RE.search(text)
        if m_rep:
            if not repro:
                repro = m_rep.group(1).strip()
            stripped = text[:m_rep.start()].rstrip()
            if stripped and stripped[-1] not in ".!?":
                stripped += "."
            return stripped
        return text

    for raw_line in details:
        if re.match(r"^\s*-\s*\*\*Completed:\*\*", raw_line, re.IGNORECASE):
            continue
        if re.match(r"^\s*-\s*\*\*Blocked\b", raw_line, re.IGNORECASE):
            continue
        s = re.sub(r"^\s*-\s*", "", raw_line).strip()
        if not s:
            continue
        if re.match(r"^\*\*Acceptance Criteria:?\*\*$", s, re.IGNORECASE):
            continue

        m_story = re.match(r"^\*\*Story:\*\*\s*(.+)$", s, re.IGNORECASE)
        if m_story:
            story = m_story.group(1).strip()
            is_user_story = True
            continue

        m_tech = re.match(r"^\*\*(?:Technical Context|Root Cause|Context|What):\*\*\s*(.+)$", s, re.IGNORECASE)
        if m_tech:
            technical_context.append(peel_inline_repro(m_tech.group(1).strip()))
            continue

        m_repro = re.match(r"^\*\*Repro(?:duction)?:\*\*\s*(.+)$", s, re.IGNORECASE)
        if m_repro:
            repro = m_repro.group(1).strip()
            continue

        m_files = re.match(r"^\*\*(?:Files|Code Locations|Locations?):\*\*\s*(.+)$", s, re.IGNORECASE)
        if m_files:
            add_files(_split_file_loc_list(m_files.group(1)))
            continue

        m_verify = re.match(r"^\*\*(?:Verify|Verification|Test):\*\*\s*(.+)$", s, re.IGNORECASE)
        if m_verify:
            verify = m_verify.group(1).strip()
            continue

        m_guard = re.match(r"^\*\*(?:Guardrails?|Do Not Break|Invariants?):\*\*\s*(.+)$", s, re.IGNORECASE)
        if m_guard:
            guardrails = m_guard.group(1).strip()
            continue

        if not story and _USER_STORY_RE.match(s):
            story = s
            is_user_story = True
            continue

        # Legacy audit / technical prose bullets (e.g. "Impact: ...", inline "(repro: ...)", or first prose bullet when title had file paths)
        if (
            re.match(r"^(?:Impact|Root cause|Why|What):\s*", s, re.IGNORECASE)
            or _INLINE_REPRO_RE.search(s)
            or (title_files and not technical_context and not criteria)
        ):
            technical_context.append(peel_inline_repro(s))
            continue

        criteria.append(s)

    return {
        "display_title": display_title,
        "story": story,
        "is_user_story": is_user_story,
        "technical_context": technical_context,
        "repro": repro,
        "files": files,
        "verify": verify,
        "guardrails": guardrails,
        "criteria": criteria,
    }


def next_ticket_prefix_and_num(items: list[RoadmapItem], repo_root: Path, *, min_pad: int = 2) -> tuple[str, int, int]:
    """Return (prefix, max_num, zero_pad) using the repo's dominant ticket ID pattern."""
    default_prefix = derive_project_prefix(repo_root.name)
    prefix_counts: dict[str, int] = {}
    prefix_max: dict[str, int] = {}
    prefix_width: dict[str, int] = {}
    for it in items:
        m = re.match(r"^([A-Za-z][A-Za-z0-9]*)-(\d+)$", it.id)
        if m:
            p_key = m.group(1)
            num_s = m.group(2)
            num_val = int(num_s)
            prefix_counts[p_key] = prefix_counts.get(p_key, 0) + 1
            prefix_max[p_key] = max(prefix_max.get(p_key, 0), num_val)
            prefix_width[p_key] = max(prefix_width.get(p_key, 0), len(num_s))
    prefix = (
        max(prefix_counts, key=lambda k: (prefix_counts[k], k == default_prefix, k))
        if prefix_counts
        else default_prefix
    )
    max_num = prefix_max.get(prefix, 0)
    pad = max(min_pad, prefix_width.get(prefix, min_pad), 3 if (max_num + 1) >= 100 else min_pad)
    return prefix, max_num, pad


def add_roadmap_ticket(
    roadmap_path: Path,
    title: str,
    *,
    epic: str | None = None,
    depends: list[str] | None = None,
    tags: list[str] | None = None,
    parked: bool = False,
    notes: str | None = None,
    story: str | None = None,
    technical_context: str | None = None,
    files: list[str] | None = None,
    verify: str | None = None,
    guardrails: str | None = None,
) -> dict:
    """Atomically append a new ticket to ROADMAP.md with a consistent prefix and minimal diff."""
    clean_title = re.sub(r"\s+", " ", (title or "").replace("\r", " ").replace("\n", " ")).strip()
    if not clean_title:
        return {"ok": False, "error": "Ticket title cannot be empty."}

    clean_epic = re.sub(r"\s+", " ", (epic or "").replace("\r", " ").replace("\n", " ")).strip()
    clean_notes = re.sub(r"\s+", " ", (notes or "").replace("\r", " ").replace("\n", " ")).strip()

    with roadmap_lock(roadmap_path):
        raw = roadmap_path.read_text(encoding="utf-8")
        items = parse_roadmap(roadmap_path)

        prefix, max_num, pad = next_ticket_prefix_and_num(items, roadmap_path.resolve().parent, min_pad=3)
        next_num = max_num + 1
        new_id = f"{prefix}-{next_num:0{pad}d}"

        # Format checkbox line
        marker = "P" if parked else " "
        parts: list[str] = [f"- [{marker}] `{new_id}` {clean_title}"]
        clean_tags: list[str] = []
        for t in tags or []:
            tok = re.sub(r"[\[\]]+", "", _one_line(t)).strip()
            if tok and tok not in clean_tags:
                clean_tags.append(tok)
                parts.append(f"[{tok}]")
        clean_deps: list[str] = []
        for d in depends or []:
            for tok in re.split(r"[\s,]+", str(d).strip()):
                tok = tok.strip().upper()
                if re.match(r"^[A-Z][A-Z0-9]+-\d+$", tok) and tok not in clean_deps:
                    clean_deps.append(tok)
        if clean_deps:
            parts.append(f"[depends: {', '.join(clean_deps)}]")

        ticket_lines = [" ".join(parts)]
        if story and str(story).strip():
            ticket_lines.append(f"  - **Story:** {_one_line(story)}")
        if technical_context and str(technical_context).strip():
            ticket_lines.append(f"  - **Technical Context:** {_one_line(technical_context)}")
        if files:
            clean_files = [name for f in files if (name := _one_line(f).replace("`", "").strip())]
            if clean_files:
                ticket_lines.append("  - **Files:** " + ", ".join(f"`{f}`" for f in clean_files))
        if verify and str(verify).strip():
            ticket_lines.append(f"  - **Verify:** {_one_line(verify)}")
        if guardrails and str(guardrails).strip():
            ticket_lines.append(f"  - **Guardrails:** {_one_line(guardrails)}")
        if clean_notes:
            ticket_lines.append(f"  - {clean_notes}")
        ticket_block = "\n".join(ticket_lines)

        lines = raw.splitlines()
        h2_indices = [i for i, ln in enumerate(lines) if ln.startswith("## ")]

        target_h2: int | None = None
        if clean_epic:
            ep_low = clean_epic.lower()
            for idx in h2_indices:
                heading = lines[idx][3:].strip().lower()
                if heading == ep_low or ep_low in heading:
                    target_h2 = idx
                    break
        elif h2_indices:
            target_h2 = h2_indices[-1]

        if target_h2 is not None:
            # Find the next ## heading after target_h2 (or EOF)
            next_h2 = next((i for i in h2_indices if i > target_h2), len(lines))
            insert_at = next_h2
            while insert_at > target_h2 + 1 and not lines[insert_at - 1].strip():
                insert_at -= 1
            new_lines = lines[:insert_at] + ticket_lines + lines[insert_at:]
            new_text = "\n".join(new_lines) + ("\n" if raw.endswith("\n") or not raw else "")
            section_name = lines[target_h2][3:].strip()
        else:
            sep = "\n\n" if raw.strip() else ""
            if clean_epic:
                new_text = raw.rstrip("\n") + f"{sep}## {clean_epic}\n\n{ticket_block}\n"
                section_name = clean_epic
            else:
                new_text = raw.rstrip("\n") + (("\n" if raw.strip() else "") + f"{ticket_block}\n")
                section_name = "General"

        write_text_atomic(roadmap_path, new_text, allowed_root=roadmap_path.resolve().parent)

    return {
        "ok": True,
        "id": new_id,
        "title": clean_title,
        "section": section_name,
        "status": "parked" if parked else "todo",
        "depends_on": clean_deps,
        "tags": clean_tags,
    }


def update_roadmap_ticket(
    roadmap_path: Path,
    item_id: str,
    *,
    title: str | None = None,
    tags: list[str] | None = None,
    depends: list[str] | None = None,
    story: str | None = None,
    technical_context: str | None = None,
    files: list[str] | None = None,
    verify: str | None = None,
    guardrails: str | None = None,
) -> dict:
    """Atomically update an existing ticket's title, tags, [depends:], and optional structured fields."""
    if roadmap_path.is_symlink():
        return {"ok": False, "error": "Refusing to modify symlinked ROADMAP.md"}
    target_u = (item_id or "").strip().upper()
    if not target_u:
        return {"ok": False, "error": "Missing ticket ID."}

    with roadmap_lock(roadmap_path):
        raw = roadmap_path.read_text(encoding="utf-8")
        items = parse_roadmap(roadmap_path)
        item = next((i for i in items if i.id.upper() == target_u), None)
        if item is None:
            return {"ok": False, "error": f"Ticket '{item_id}' not found."}

        lines = raw.splitlines()
        idx = item.line - 1
        if idx < 0 or idx >= len(lines):
            return {"ok": False, "error": f"Ticket line out of range for '{item_id}'."}
        orig_line = lines[idx]

        cm = CHECKBOX_RE.match(orig_line)
        hm = None if cm else STORY_HEADING_RE.match(orig_line)
        if not cm and not hm:
            return {"ok": False, "error": f"Unsupported ticket format for inline editing ('{item.id}')."}

        new_title = item.title if title is None else re.sub(r"\s+", " ", str(title).replace("\r", " ").replace("\n", " ")).strip()
        new_title = re.sub(r"[\[\]]+", "", new_title).strip()
        if not new_title:
            return {"ok": False, "error": "Ticket title cannot be empty."}

        use_tags = item.tags if tags is None else tags
        clean_tags: list[str] = []
        for t in use_tags:
            tok = re.sub(r"[\[\]]+", "", _one_line(t)).strip()
            if tok and tok.lower() != "depends" and not tok.lower().startswith("depends:") and tok not in clean_tags:
                clean_tags.append(tok)

        use_deps = item.depends_on if depends is None else depends
        clean_deps: list[str] = []
        for d in use_deps:
            tok = re.sub(r"[^A-Za-z0-9._-]", "", str(d)).strip().upper()
            if tok and tok != item.id.upper() and tok not in clean_deps:
                clean_deps.append(tok)

        if cm:
            indent, marker, body = cm.group(1), cm.group(2), cm.group(3)
            id_m = re.match(rf"^(`?){re.escape(item.id)}(`?)(\s+)", body)
            if id_m:
                id_prefix = f"{id_m.group(1)}{item.id}{id_m.group(2)}{id_m.group(3)}"
            else:
                id_prefix = f"`{item.id}` "
            parts = [f"{indent}[{marker}] {id_prefix}{new_title}"]
            bullet_prefix = "  - "
        else:
            assert hm is not None
            hashes = hm.group(1)
            parts = [f"{hashes} {hm.group(2)} — {new_title}"]
            bullet_prefix = "- "

        for t in clean_tags:
            parts.append(f"[{t}]")
        if clean_deps:
            parts.append(f"[depends: {', '.join(clean_deps)}]")
        lines[idx] = " ".join(parts)

        # Optionally update or insert structured detail bullets directly below the ticket line
        field_updates: list[tuple[str, str | None]] = []
        if story is not None:
            field_updates.append(("Story", _one_line(story)))
        if technical_context is not None:
            field_updates.append(("Technical Context", _one_line(technical_context)))
        if files is not None:
            clean_files = [name for f in files if (name := _one_line(f).replace("`", "").strip())]
            field_updates.append(("Files", ", ".join(f"`{f}`" for f in clean_files)))
        if verify is not None:
            field_updates.append(("Verify", _one_line(verify)))
        if guardrails is not None:
            field_updates.append(("Guardrails", _one_line(guardrails)))

        if field_updates:
            end_idx = idx + 1
            while end_idx < len(lines):
                ln = lines[end_idx]
                if not ln.strip():
                    if hm:
                        end_idx += 1
                        continue
                    break
                if CHECKBOX_RE.match(ln) or STORY_HEADING_RE.match(ln) or re.match(r"^#{1,6}\s+", ln):
                    break
                if cm and not ln.startswith(("  ", "\t")):
                    break
                end_idx += 1
            block = lines[idx + 1 : end_idx]
            for label, val in field_updates:
                pat = re.compile(rf"^\s*-\s+\*\*{re.escape(label)}:\*\*\s*(.*)$", re.IGNORECASE)
                replaced = False
                for bi, bln in enumerate(block):
                    if pat.match(bln):
                        if val:
                            block[bi] = f"{bullet_prefix}**{label}:** {val}"
                        else:
                            block.pop(bi)
                        replaced = True
                        break
                if not replaced and val:
                    block.append(f"{bullet_prefix}**{label}:** {val}")
            lines[idx + 1 : end_idx] = block

        new_text = "\n".join(lines) + ("\n" if raw.endswith("\n") else "")
        write_text_atomic(roadmap_path, new_text, allowed_root=roadmap_path.resolve().parent)

    return {
        "ok": True,
        "id": item.id,
        "title": new_title,
        "tags": clean_tags,
        "depends_on": clean_deps,
    }

