#!/usr/bin/env python3
"""Deterministic ROADMAP.md parser, dependency-sorted terminal checklist, and F1 Williams live Kanban.

Zero external dependencies (Python stdlib only); serves a lightweight localhost Kanban + SSE console.
- Parses both checkbox roadmaps and Jira/Epic story headings with full body text.
- Sorts tasks in topological development order (respecting depends/blocked-by/requires tags).
- Atomically regenerates `.roadmap/board.html` styled with the Atlassian Williams Racing tokens,
  clickable ticket detail modals, and quiet 3-second auto-refresh (auto-paused while modal is open).
"""

from __future__ import annotations

import argparse
import contextlib
import datetime
try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None  # type: ignore[assignment]
import hashlib
import heapq
import hmac
import html
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass, field
from pathlib import Path

CHECKBOX_RE = re.compile(r"^(\s*-\s*)\[([ xX~!/])\]\s+(.*)$")
STORY_HEADING_RE = re.compile(r"^(#{3,4})\s+`?([A-Z][A-Z0-9]+-\d+)`?\s*[—–-]\s*(.+)$")
ID_PREFIX_RE = re.compile(r"^`?([A-Z][A-Z0-9]+-\d+)`?[\s:—–-]+(.+)$")
TAG_RE = re.compile(r"\[([^\]]+)\]")
DEP_TAG_RE = re.compile(r"^(?:depends(?:-on)?|blocked(?:-by)?|requires|after)\s*:\s*(.+)$", re.IGNORECASE)
DEP_LINE_RE = re.compile(r"(?:depends\s+on|blocked\s+by|requires)\s*:\s*(.+)$", re.IGNORECASE)
ID_TOKEN_RE = re.compile(r"\b([A-Z][A-Z0-9]+-\d+)\b")


@dataclass
class RoadmapItem:
    id: str
    title: str
    section: str
    status: str  # todo | in_progress | blocked | done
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

    # Longest open dependency chain (ignoring cycles)
    open_ids = {it.id.upper() for it in items if it.status != "done" and it.id not in cycle_ids}
    memo: dict[str, list[str]] = {}

    def longest_from(uid: str) -> list[str]:
        if uid in memo:
            return memo[uid]
        best: list[str] = []
        for ch in children.get(uid, []):
            if ch in open_ids:
                cand = longest_from(ch)
                if len(cand) > len(best):
                    best = cand
        memo[uid] = [by_id[uid].id] + best
        return memo[uid]

    critical_path: list[str] = []
    for uid in open_ids:
        chain = longest_from(uid)
        if len(chain) > len(critical_path):
            critical_path = chain

    return {
        "missing_deps": missing_deps,
        "cycles": cycle_ids,
        "critical_path": critical_path,
    }


def sort_dev_order(items: list[RoadmapItem]) -> list[RoadmapItem]:
    """Topological sort by explicit dependencies, breaking ties by original document order."""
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

    heap: list[int] = [i for i in range(n) if in_deg[i] == 0]
    heapq.heapify(heap)
    ordered_indices: list[int] = []
    visited = [False] * n

    while len(ordered_indices) < n:
        if not heap:
            # Break any dependency cycle deterministically by document order
            next_unvisited = next(i for i in range(n) if not visited[i])
            heapq.heappush(heap, next_unvisited)
        u = heapq.heappop(heap)
        if visited[u]:
            continue
        visited[u] = True
        ordered_indices.append(u)
        for v in adj[u]:
            in_deg[v] -= 1
            if in_deg[v] == 0 and not visited[v]:
                heapq.heappush(heap, v)

    done_ids = {it.id.upper() for it in items if it.status == "done"}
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
            tags = [t for t in TAG_RE.findall(rest) if t.upper() not in ("DONE", "IN PROGRESS", "BLOCKED")]
            clean_title = re.sub(r"`\s*`", "", TAG_RE.sub("", rest)).replace("✅", "").replace("🔄", "").strip()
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
            else:
                status = "todo"
            tags = TAG_RE.findall(body)
            if status == "todo" and any(
                t.lower().startswith("blocked") and not DEP_TAG_RE.match(t.strip())
                for t in tags
            ):
                status = "blocked"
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
        mark_map = {"todo": " ", "in_progress": "~", "blocked": "!", "done": "x"}
        m = CHECKBOX_RE.match(orig)
        if not m:
            return False
        body = re.sub(r"\s*\(\d{4}-\d{2}-\d{2}(?:,\s*[0-9a-f]{7,40})?\)\s*$", "", m.group(3)).strip()
        suffix = stamp if new_status == "done" else ""
        lines[idx] = f"{m.group(1)}[{mark_map[new_status]}] {body}{suffix}"
        child_indent = " " * (len(orig) - len(orig.lstrip(" ")) + 2)
    else:
        cleaned = re.sub(r"\s*(\[DONE\]|\[IN PROGRESS\]|\[BLOCKED\]|✅|🔄)\s*", " ", orig).strip()
        badge = {"todo": "", "in_progress": " [IN PROGRESS]", "blocked": " [BLOCKED]", "done": " ✅"}[new_status]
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


def server_state_path(roadmap_path: Path) -> Path:
    return roadmap_path.resolve().parent / ".roadmap" / "server.json"


def _server_alive(port: int, expected_roadmap: Path | None = None) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=0.4) as r:
            if r.status != 200:
                return False
            if expected_roadmap is None:
                return True
            data = json.loads(r.read().decode("utf-8", errors="replace"))
            return isinstance(data, dict) and data.get("roadmap") == str(expected_roadmap.resolve())
    except Exception:
        return False


def _pick_free_port(preferred: int = 47950) -> int:
    for p in range(preferred, preferred + 50):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", p))
                return p
            except OSError:
                continue
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _detached_popen_kwargs() -> dict:
    if sys.platform.startswith("win"):
        flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(subprocess, "DETACHED_PROCESS", 0)
        return {"creationflags": flags}
    return {"start_new_session": True}


def _terminate_pid(pid: int, *, group: bool = False) -> bool:
    if pid <= 0 or not _pid_is_alive(pid):
        return False
    try:
        if group and hasattr(os, "killpg") and not sys.platform.startswith("win"):
            os.killpg(pid, signal.SIGTERM)
        else:
            os.kill(pid, signal.SIGTERM)
        return True
    except OSError:
        return False


def stop_server(roadmap_path: Path) -> tuple[bool, str]:
    sp = server_state_path(roadmap_path)
    if not sp.exists() or sp.is_symlink():
        return False, "No running board server found."
    try:
        info = json.loads(sp.read_text(encoding="utf-8"))
        pid = int(info.get("pid", 0))
    except Exception:
        pid = 0
    stopped = _terminate_pid(pid)
    try:
        sp.unlink()
    except OSError:
        pass
    if stopped:
        return True, f"Stopped board server (PID {pid})."
    return False, "Removed stale server.json (server was not running)."


def cancel_active_run(roadmap_path: Path, item_id: str | None = None) -> tuple[bool, str]:
    act = active_run_info(roadmap_path, item_id=item_id)
    if not act:
        return False, "No active agent pipeline is running."
    pid = int(act.get("pid", 0))
    killed = _terminate_pid(pid, group=True)
    rdir = runs_dir_for(roadmap_path)
    tid = str(act.get("id", "run"))
    log_path = rdir / f"{tid}.log"
    if _is_safe_contained_path(log_path, rdir):
        try:
            with open(log_path, "ab") as lf:
                lf.write(f"\n=== Pipeline cancelled by user (PID {pid}) ===\n".encode("utf-8"))
        except OSError:
            pass
    for ap in (active_run_path_for(roadmap_path, tid), rdir / "active.json"):
        if ap.exists() and not ap.is_symlink():
            try:
                cur = json.loads(ap.read_text(encoding="utf-8"))
                if str(cur.get("id", "")).upper() == tid.upper():
                    ap.unlink()
            except Exception:
                pass
    if act.get("id"):
        record_run_status(roadmap_path, tid, "cancelled", stage=act.get("stage"), message="Cancelled by user")
    return killed, f"Cancelled active pipeline for {tid} (PID {pid})."


def prune_orphan_worktrees(roadmap_path: Path, *, force: bool = False) -> list[str]:
    repo_root = roadmap_path.resolve().parent
    if not is_git_repo(repo_root):
        return []
    wt_root = repo_root / ".roadmap" / "worktrees"
    if not wt_root.exists():
        return []
    items = {it.id.upper(): it for it in parse_roadmap(roadmap_path)}
    act = active_run_info(roadmap_path)
    active_id = act.get("id", "").upper() if act else ""
    removed: list[str] = []
    for entry in sorted(wt_root.iterdir()):
        if not entry.is_dir() or entry.is_symlink():
            continue
        eid = entry.name.upper()
        if eid == active_id:
            continue
        it = items.get(eid)
        if it is not None and it.status == "in_progress" and not force:
            continue
        if not force:
            st = subprocess.run(["git", "-C", str(entry), "status", "--porcelain"], capture_output=True, text=True, check=False)
            dirty = [ln for ln in (st.stdout or "").splitlines() if ln.strip() and not ln[3:].strip().startswith(".roadmap/")]
            if dirty:
                continue
        cmd = ["git", "-C", str(repo_root), "worktree", "remove"]
        if force:
            cmd.append("--force")
        cmd.append(str(entry))
        res = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
        if res.returncode == 0:
            removed.append(entry.name)
            branch = worktree_branch_for(entry.name)
            subprocess.run(["git", "-C", str(repo_root), "branch", "-d", branch], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    subprocess.run(["git", "-C", str(repo_root), "worktree", "prune"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    return removed


def ensure_server_running(roadmap_path: Path) -> str:
    """Start (or reuse) a detached local HTTP bridge for this repo so UI toggles work with zero flags."""
    sp = server_state_path(roadmap_path)
    if sp.exists():
        try:
            info = json.loads(sp.read_text(encoding="utf-8"))
            port = int(info.get("port", 0))
            if port and _server_alive(port, expected_roadmap=roadmap_path):
                return f"http://127.0.0.1:{port}/"
        except Exception:
            pass

    port = _pick_free_port(47950)
    cmd = [sys.executable, "-B", str(Path(__file__).resolve()), "serve", str(roadmap_path.resolve()), "--port", str(port)]
    if sys.platform.startswith("linux") and shutil.which("setsid"):
        subprocess.run(
            ["setsid", "-f", *cmd],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
    else:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            **_detached_popen_kwargs(),
        )
        threading.Thread(target=proc.wait, daemon=True).start()

    for _ in range(20):
        if _server_alive(port, expected_roadmap=roadmap_path):
            return f"http://127.0.0.1:{port}/"
        time.sleep(0.1)
    return (roadmap_path.resolve().parent / ".roadmap" / "board.html").as_uri()


def render_terminal(items: list[RoadmapItem], roadmap_path: Path, board_url: str) -> str:
    use_color = sys.stdout.isatty() and not os.environ.get("NO_COLOR")
    c_reset = "\033[0m" if use_color else ""
    c_green = "\033[32m" if use_color else ""
    c_yellow = "\033[33m" if use_color else ""
    c_red = "\033[31m" if use_color else ""
    c_dim = "\033[2m" if use_color else ""
    c_bold = "\033[1m" if use_color else ""

    total = len(items)
    done = sum(1 for i in items if i.status == "done")
    in_prog = sum(1 for i in items if i.status == "in_progress")
    blocked = sum(1 for i in items if i.status == "blocked")
    pct = int(round((done / total) * 100)) if total else 0
    bar_w = 24
    filled = int(round((done / total) * bar_w)) if total else 0
    bar = "█" * filled + "░" * (bar_w - filled)

    out = [
        f"{c_bold}ROADMAP{c_reset}  [{c_green}{bar}{c_reset}] {done}/{total} ({pct}%)  "
        f"{c_yellow}in-progress: {in_prog}{c_reset}  {c_red}blocked: {blocked}{c_reset}  (dev order)",
        f"{c_dim}File:  file://{roadmap_path.resolve()}{c_reset}",
        f"{c_dim}Board: {board_url}{c_reset}",
        "",
    ]

    last_section = None
    glyph = {
        "done": f"{c_green}[x]{c_reset}",
        "in_progress": f"{c_yellow}[~]{c_reset}",
        "blocked": f"{c_red}[!]{c_reset}",
        "todo": "[ ]",
    }
    for it in items:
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


def history_path_for(roadmap_path: Path) -> Path:
    return roadmap_path.resolve().parent / ".roadmap" / "history.json"


def load_history(roadmap_path: Path) -> dict[str, str]:
    hp = history_path_for(roadmap_path)
    if hp.exists():
        try:
            data = json.loads(hp.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return {str(k).upper(): str(v) for k, v in data.items()}
        except Exception:
            pass
    return {}


def _is_safe_contained_path(path: Path, allowed_root: Path) -> bool:
    """Return True only if `path` (and parents inside `allowed_root`) contains no symlinks and resolves inside `allowed_root`."""
    try:
        root_real = allowed_root.resolve()
        if path.is_symlink():
            return False
        cur = path.parent
        while cur != cur.parent:
            if cur.is_symlink():
                return False
            if cur.resolve() == root_real:
                break
            cur = cur.parent
        resolved = path.resolve()
        return resolved == root_real or resolved.is_relative_to(root_real)
    except OSError:
        return False


def _ensure_safe_target(path: Path, allowed_root: Path) -> None:
    if not _is_safe_contained_path(path, allowed_root):
        raise ValueError(f"Refusing unsafe or symlinked path outside {allowed_root}: {path}")


_FILE_LOCK = threading.Lock()


def write_text_atomic(path: Path, text: str, *, allowed_root: Path | None = None) -> None:
    """Atomically write UTF-8 text via mkstemp + os.replace, refusing symlinks."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if allowed_root is not None:
        _ensure_safe_target(path, allowed_root)
    elif path.is_symlink():
        raise ValueError(f"Refusing to overwrite symlink: {path}")
    with _FILE_LOCK:
        fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(text)
            os.replace(tmp_name, path)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise


MAX_PARALLEL_LIMIT = 4


def clamp_max_parallel(value: object) -> int:
    try:
        n = int(value or 1)
    except (TypeError, ValueError):
        n = 1
    return max(1, min(MAX_PARALLEL_LIMIT, n))


@contextlib.contextmanager
def roadmap_lock(roadmap_path: Path):
    """Cross-process exclusive lock serializing git merges and ROADMAP.md mutations."""
    rdir = runs_dir_for(roadmap_path).parent
    rdir.mkdir(parents=True, exist_ok=True)
    lock_path = rdir / "merge.lock"
    with open(lock_path, "a+", encoding="utf-8") as fh:
        if fcntl is not None:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            if fcntl is not None:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def record_completion_time(roadmap_path: Path, item_id: str) -> None:
    hist = load_history(roadmap_path)
    hist[item_id.upper()] = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    hp = history_path_for(roadmap_path)
    write_text_atomic(hp, json.dumps(hist, indent=2, sort_keys=True) + "\n", allowed_root=hp.parent)


def user_state_dir_for(roadmap_path: Path) -> Path:
    """Return a user-local state directory outside the git working tree for security-sensitive config & approvals."""
    base_env = os.environ.get("ROADMAP_STATE_DIR") or os.environ.get("XDG_STATE_HOME")
    base = Path(base_env) if base_env else (Path.home() / ".local" / "state")
    key = hashlib.sha256(str(roadmap_path.resolve()).encode("utf-8")).hexdigest()[:16]
    return base / "roadmap" / key


def config_path_for(roadmap_path: Path) -> Path:
    return user_state_dir_for(roadmap_path) / "config.json"


def load_config(roadmap_path: Path) -> dict:
    cp = config_path_for(roadmap_path)
    if cp.exists():
        try:
            data = json.loads(cp.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                out = dict(data)
                out["auto_start"] = bool(out.get("auto_start", False))
                out["worktrees"] = bool(out.get("worktrees", True))
                out["plan_approval"] = bool(out.get("plan_approval", False))
                out["mockup_first"] = bool(out.get("mockup_first", True))
                out["auto_push"] = bool(out.get("auto_push", False))
                return out
        except Exception:
            pass
    return {"auto_start": False, "worktrees": True, "plan_approval": False, "mockup_first": True, "auto_push": False}


def save_config(roadmap_path: Path, updates: dict) -> dict:
    cp = config_path_for(roadmap_path)
    merged = load_config(roadmap_path)
    merged.update(updates)
    merged["auto_start"] = bool(merged.get("auto_start", False))
    merged["worktrees"] = bool(merged.get("worktrees", True))
    merged["plan_approval"] = bool(merged.get("plan_approval", False))
    merged["mockup_first"] = bool(merged.get("mockup_first", True))
    merged["auto_push"] = bool(merged.get("auto_push", False))
    write_text_atomic(cp, json.dumps(merged, indent=2) + "\n", allowed_root=cp.parent)
    return merged


def is_git_repo(repo_root: Path) -> bool:
    try:
        out = subprocess.check_output(
            ["git", "-C", str(repo_root), "rev-parse", "--is-inside-work-tree"],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=5,
        ).strip()
        return out == "true"
    except Exception:
        return False


def worktree_path_for(repo_root: Path, item_id: str) -> Path:
    return repo_root / ".roadmap" / "worktrees" / item_id


def worktree_branch_for(item_id: str) -> str:
    slug = re.sub(r"[^a-z0-9._-]+", "-", item_id.lower()).strip("-") or "ticket"
    return f"roadmap/{slug}"


def ensure_ticket_worktree(repo_root: Path, item_id: str) -> tuple[Path, str] | None:
    if not is_git_repo(repo_root):
        return None
    wt = worktree_path_for(repo_root, item_id)
    branch = worktree_branch_for(item_id)
    if (wt / ".git").exists():
        return wt, branch
    wt.parent.mkdir(parents=True, exist_ok=True)
    branch_exists = subprocess.run(
        ["git", "-C", str(repo_root), "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"],
        check=False,
    ).returncode == 0
    cmd = (
        ["git", "-C", str(repo_root), "worktree", "add", str(wt), branch]
        if branch_exists
        else ["git", "-C", str(repo_root), "worktree", "add", "-b", branch, str(wt), "HEAD"]
    )
    res = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    if res.returncode != 0:
        return None
    return wt, branch


def check_ticket_branch_merged(repo_root: Path, item_id: str) -> tuple[bool, str]:
    if not is_git_repo(repo_root):
        return True, ""
    wt = worktree_path_for(repo_root, item_id)
    branch = worktree_branch_for(item_id)
    if wt.exists() and (wt / ".git").exists():
        status_res = subprocess.run(
            ["git", "-C", str(wt), "status", "--porcelain"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=False,
        )
        dirty_lines = [
            ln for ln in (status_res.stdout or "").splitlines()
            if ln.strip() and not ln[3:].strip().startswith(".roadmap/")
        ]
        if dirty_lines:
            return (
                False,
                f"Cannot mark {item_id} done: worktree {wt} has uncommitted changes ({len(dirty_lines)} path(s)). Commit and merge branch '{branch}' first or run 'roadmap.py finish'.",
            )
    branch_exists = subprocess.run(
        ["git", "-C", str(repo_root), "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"],
        check=False,
    ).returncode == 0
    if not branch_exists:
        return True, ""
    anc_res = subprocess.run(
        ["git", "-C", str(repo_root), "merge-base", "--is-ancestor", branch, "HEAD"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    if anc_res.returncode != 0:
        return (
            False,
            f"Cannot mark {item_id} done: branch '{branch}' has unmerged commits not in HEAD. Merge it first or run 'roadmap.py finish'.",
        )
    return True, ""


def merge_and_cleanup_worktree(repo_root: Path, item_id: str) -> tuple[bool, str]:
    if not is_git_repo(repo_root):
        return True, ""
    wt = worktree_path_for(repo_root, item_id)
    branch = worktree_branch_for(item_id)
    branch_exists = subprocess.run(
        ["git", "-C", str(repo_root), "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"],
        check=False,
    ).returncode == 0
    if not wt.exists() and not branch_exists:
        return True, ""
    if wt.exists() and (wt / ".git").exists():
        status_res = subprocess.run(
            ["git", "-C", str(wt), "status", "--porcelain"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=False,
        )
        dirty_lines = [
            ln for ln in (status_res.stdout or "").splitlines()
            if ln.strip() and not ln[3:].strip().startswith(".roadmap/")
        ]
        if dirty_lines:
            return False, f"Worktree {wt} has uncommitted changes ({len(dirty_lines)} path(s)); commit or stash them before finishing."
    if branch_exists:
        merge_res = subprocess.run(
            ["git", "-C", str(repo_root), "merge", "--no-edit", branch],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=False,
        )
        if merge_res.returncode != 0:
            err_msg = (merge_res.stderr or merge_res.stdout or "merge conflict").strip()
            subprocess.run(
                ["git", "-C", str(repo_root), "merge", "--abort"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
            return False, f"Failed to merge branch '{branch}': {err_msg}"
    if wt.exists():
        subprocess.run(
            ["git", "-C", str(repo_root), "worktree", "remove", str(wt)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
    if branch_exists:
        subprocess.run(
            ["git", "-C", str(repo_root), "branch", "-d", branch],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
    return True, ""


def git_short_head(repo_root: Path) -> str | None:
    try:
        out = subprocess.check_output(
            ["git", "-C", str(repo_root), "rev-parse", "--short", "HEAD"],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=5,
        ).strip()
        return out or None
    except Exception:
        return None


def runs_dir_for(roadmap_path: Path) -> Path:
    return roadmap_path.resolve().parent / ".roadmap" / "runs"


def run_status_path_for(roadmap_path: Path, item_id: str) -> Path:
    return runs_dir_for(roadmap_path) / f"{item_id}-status.json"


def record_run_status(
    roadmap_path: Path,
    item_id: str,
    state: str,
    *,
    stage: str | None = None,
    exit_code: int | None = None,
    message: str = "",
    question: str = "",
) -> None:
    rdir = runs_dir_for(roadmap_path)
    sp = run_status_path_for(roadmap_path, item_id)
    payload = {
        "id": item_id,
        "state": state,
        "stage": stage,
        "exit_code": exit_code,
        "message": message,
        "question": question.strip(),
        "updated_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    try:
        write_text_atomic(sp, json.dumps(payload, indent=2) + "\n", allowed_root=rdir)
    except Exception:
        pass


def load_run_statuses(roadmap_path: Path) -> dict[str, dict]:
    rdir = runs_dir_for(roadmap_path)
    out: dict[str, dict] = {}
    if not rdir.exists() or rdir.is_symlink():
        return out
    for p in rdir.glob("*-status.json"):
        if not _is_safe_contained_path(p, rdir):
            continue
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(d, dict) and d.get("id"):
                out[str(d["id"]).upper()] = d
        except Exception:
            continue
    return out


def _pid_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform.startswith("win"):
        try:
            import ctypes
            kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
            handle = kernel32.OpenProcess(0x1000, False, pid)
            if not handle:
                return False
            try:
                exit_code = ctypes.c_ulong()
                if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    return exit_code.value == 259  # STILL_ACTIVE
                return False
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return False
    if hasattr(os, "waitpid") and hasattr(os, "WNOHANG"):
        try:
            waited_pid, _ = os.waitpid(pid, os.WNOHANG)
            if waited_pid == pid:
                return False
        except ChildProcessError:
            pass
        except OSError:
            pass
    proc_stat = Path(f"/proc/{pid}/stat")
    if proc_stat.exists():
        try:
            stat_txt = proc_stat.read_text(encoding="utf-8", errors="replace")
            rparen = stat_txt.rfind(")")
            if rparen != -1:
                fields = stat_txt[rparen + 2:].split()
                if fields and fields[0] == "Z":
                    return False
        except OSError:
            pass
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except OSError:
        return False


def active_run_path_for(roadmap_path: Path, item_id: str) -> Path:
    return runs_dir_for(roadmap_path) / f"{item_id}-active.json"


def active_runs_info(roadmap_path: Path) -> list[dict]:
    """Return all currently alive per-ticket runs (plus legacy active.json if present)."""
    rdir = runs_dir_for(roadmap_path)
    if not rdir.exists() or rdir.is_symlink():
        return []
    seen: set[str] = set()
    runs: list[dict] = []
    candidates = sorted(rdir.glob("*-active.json"))
    legacy = rdir / "active.json"
    if legacy.exists():
        candidates.append(legacy)
    for ap in candidates:
        if not _is_safe_contained_path(ap, rdir):
            continue
        try:
            info = json.loads(ap.read_text(encoding="utf-8"))
            pid = int(info.get("pid", 0))
            tid = str(info.get("id", "")).upper()
            if tid and tid not in seen and _pid_is_alive(pid):
                seen.add(tid)
                runs.append(info)
        except Exception:
            continue
    return runs


def active_run_info(roadmap_path: Path, item_id: str | None = None) -> dict | None:
    runs = active_runs_info(roadmap_path)
    if item_id is not None:
        target = item_id.upper()
        return next((r for r in runs if str(r.get("id", "")).upper() == target), None)
    return runs[0] if runs else None


SUPPORTED_CLIS = ("claude", "codex", "agy", "grok")


def detect_installed_clis() -> list[str]:
    return [name for name in SUPPORTED_CLIS if shutil.which(name)]


def default_roles(installed: list[str]) -> dict[str, str]:
    if len(installed) >= 3:
        return {"planner": installed[0], "builder": installed[1], "tester": installed[2]}
    if len(installed) == 2:
        return {"planner": installed[0], "builder": installed[1], "tester": installed[0]}
    if len(installed) == 1:
        return {"planner": "none", "builder": installed[0], "tester": "none"}
    return {"planner": "none", "builder": "none", "tester": "none"}


def allowed_clis_for_role(role: str, installed: list[str]) -> set[str]:
    allowed = set(installed)
    if os.environ.get("ROADMAP_AGENT_CMD", "").strip():
        allowed.add("custom")
    if role != "builder":
        allowed.add("none")
    return allowed


def effective_roles(cfg: dict, installed: list[str] | None = None) -> dict[str, str]:
    avail = installed if installed is not None else detect_installed_clis()
    defaults = default_roles(avail)
    raw = cfg.get("roles") if isinstance(cfg.get("roles"), dict) else {}
    custom_env = bool(os.environ.get("ROADMAP_AGENT_CMD", "").strip())
    valid_opt = set(avail) | {"none"} | ({"custom"} if custom_env else set())
    valid_req = set(avail) | ({"custom"} if custom_env else set())
    out: dict[str, str] = {}
    for role in ("planner", "builder", "tester"):
        val = str(raw.get(role, "")).strip().lower()
        allowed = valid_req if role == "builder" else valid_opt
        if val in allowed:
            out[role] = val
        elif custom_env and role == "builder":
            out[role] = "custom"
        else:
            out[role] = defaults[role]
    return out


_MODEL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@-]{0,119}$")
_EFFORT_LABELS = {
    "low": "Low",
    "medium": "Medium",
    "high": "High",
    "xhigh": "XHigh",
    "max": "Max",
    "ultra": "Ultra",
}
_MODEL_CACHE_LOCK = threading.Lock()
_MODEL_CACHE: dict[str, tuple[float, list[dict[str, str]]]] = {}
_MODEL_CACHE_TTL_SEC = 900.0


def _sanitize_model_id(raw: object) -> str:
    val = str(raw or "").strip()
    if not val or val.lower() in ("default", "none", "auto"):
        return ""
    return val if _MODEL_ID_RE.fullmatch(val) else ""


def _split_model_effort(raw: str) -> tuple[str, str]:
    if "@" in raw:
        base, eff = raw.rsplit("@", 1)
        eff_low = eff.strip().lower()
        if base and re.fullmatch(r"[a-z0-9_-]{1,20}", eff_low):
            return base, eff_low
    return raw, ""


def _effort_label(effort: str) -> str:
    low = effort.strip().lower()
    return _EFFORT_LABELS.get(low, low.title())


def effective_models(cfg: dict) -> dict[str, str]:
    saved = cfg.get("models") if isinstance(cfg.get("models"), dict) else {}
    return {
        role: _sanitize_model_id(saved.get(role, ""))
        for role in ("planner", "builder", "tester")
    }


def effective_audit_config(cfg: dict, installed: list[str] | None = None) -> dict:
    clis = installed if installed is not None else detect_installed_clis()
    saved = cfg.get("audit") if isinstance(cfg.get("audit"), dict) else {}
    default_cli = "claude" if "claude" in clis else (clis[0] if clis else "none")
    raw_cli = str(saved.get("cli", "")).strip().lower()
    cli = raw_cli if raw_cli in clis else default_cli
    model = _sanitize_model_id(saved.get("model", ""))
    raw_scope = saved.get("scope")
    valid_scopes = ("bugs", "refactor", "features")
    if isinstance(raw_scope, list):
        scope = [s for s in (str(x).strip().lower() for x in raw_scope) if s in valid_scopes]
    else:
        scope = ["bugs", "refactor"]
    if not scope:
        scope = ["bugs", "refactor"]
    depth = str(saved.get("depth", "quick")).strip().lower()
    if depth not in ("quick", "deep"):
        depth = "quick"
    return {"cli": cli, "model": model, "scope": scope, "depth": depth}


def _discover_agy_models() -> list[dict[str, str]]:
    exe = shutil.which("agy")
    if not exe:
        return []
    try:
        res = subprocess.run([exe, "models"], capture_output=True, text=True, timeout=8, check=False)
    except Exception:
        return []
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for line in (res.stdout or "").splitlines():
        raw = line.strip()
        if not raw or raw.lower().startswith("fetching"):
            continue
        parts = [p.strip() for p in line.split("\t") if p.strip()]
        mid = _sanitize_model_id(parts[0] if parts else "")
        if not mid or mid in seen:
            continue
        label = parts[1] if len(parts) > 1 else mid
        seen.add(mid)
        out.append({"id": mid, "label": label})
    return out


def _discover_grok_models() -> list[dict[str, str]]:
    exe = shutil.which("grok")
    if not exe:
        return []
    try:
        res = subprocess.run([exe, "models"], capture_output=True, text=True, timeout=8, check=False)
    except Exception:
        return []
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for line in (res.stdout or "").splitlines():
        m = re.match(r"^\s*[*-]\s+([A-Za-z0-9][A-Za-z0-9._:/@-]+)(.*)$", line)
        if not m:
            continue
        mid = _sanitize_model_id(m.group(1))
        if not mid or mid in seen:
            continue
        seen.add(mid)
        for eff in ("low", "medium", "high"):
            out.append({"id": f"{mid}@{eff}", "label": f"{mid} ({_effort_label(eff)})"})
    return out


def _discover_codex_models() -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for p in (Path.home() / ".codex" / "models_cache.json", Path.home() / ".codex" / "models.json"):
        if not p.exists() or p.is_symlink():
            continue
        try:
            data = json.loads(p.read_text(encoding="utf-8", errors="replace"))
        except Exception:
            continue
        entries = data.get("models", []) if isinstance(data, dict) else (data if isinstance(data, list) else [])
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            if str(entry.get("visibility", "list")).lower() == "hide":
                continue
            mid = _sanitize_model_id(entry.get("slug") or entry.get("id") or "")
            if not mid or mid in seen:
                continue
            label = str(entry.get("display_name") or entry.get("name") or mid).strip() or mid
            seen.add(mid)
            levels = [
                str(lvl.get("effort", "")).strip().lower()
                for lvl in (entry.get("supported_reasoning_levels") or [])
                if isinstance(lvl, dict) and str(lvl.get("effort", "")).strip()
            ]
            if levels:
                for eff in levels:
                    out.append({"id": f"{mid}@{eff}", "label": f"{label} ({_effort_label(eff)})"})
            else:
                out.append({"id": mid, "label": label})
        if out:
            break
    return out


def _discover_claude_efforts() -> list[str]:
    default_efforts = ["low", "medium", "high", "xhigh", "max"]
    exe = shutil.which("claude")
    if not exe:
        return default_efforts
    try:
        res = subprocess.run([exe, "--help"], capture_output=True, text=True, timeout=5, check=False)
        txt = (res.stdout or "") + "\n" + (res.stderr or "")
        m = re.search(r"--effort\s+<[^>]+>.*?\(([a-z0-9_,\s-]+)\)", txt, re.IGNORECASE | re.DOTALL)
        if m:
            found = [tok.strip().lower() for tok in m.group(1).split(",") if tok.strip()]
            if found:
                return found
    except Exception:
        pass
    return default_efforts


def _discover_claude_models() -> list[dict[str, str]]:
    efforts = _discover_claude_efforts()
    base_models: list[tuple[str, str]] = [
        ("opus", "Opus"),
        ("sonnet", "Sonnet"),
        ("haiku", "Haiku"),
    ]
    seen = {mid for mid, _ in base_models}
    settings_path = Path.home() / ".claude" / "settings.json"
    if settings_path.exists() and not settings_path.is_symlink():
        try:
            sdata = json.loads(settings_path.read_text(encoding="utf-8", errors="replace"))
            sm = _sanitize_model_id(sdata.get("model", "")) if isinstance(sdata, dict) else ""
            if sm and sm not in seen:
                seen.add(sm)
                base_models.append((sm, sm))
        except Exception:
            pass
    api_key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    if api_key:
        try:
            req = urllib.request.Request(
                "https://api.anthropic.com/v1/models",
                headers={"x-api-key": api_key, "anthropic-version": "2023-06-01"},
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                payload = json.loads(resp.read().decode("utf-8", errors="replace"))
                for entry in payload.get("data", []) if isinstance(payload, dict) else []:
                    if not isinstance(entry, dict):
                        continue
                    mid = _sanitize_model_id(entry.get("id", ""))
                    if not mid or mid in seen:
                        continue
                    label = str(entry.get("display_name") or mid).strip() or mid
                    seen.add(mid)
                    base_models.append((mid, label))
        except Exception:
            pass
    out: list[dict[str, str]] = []
    for mid, label in base_models:
        for eff in efforts:
            out.append({"id": f"{mid}@{eff}", "label": f"{label} ({_effort_label(eff)})"})
    return out


def discover_models_for_cli(cli: str, *, force_refresh: bool = False) -> list[dict[str, str]]:
    name = cli.strip().lower()
    if name not in SUPPORTED_CLIS:
        return []
    now = time.time()
    with _MODEL_CACHE_LOCK:
        cached = _MODEL_CACHE.get(name)
        if cached and not force_refresh and (now - cached[0]) < _MODEL_CACHE_TTL_SEC:
            return list(cached[1])
    if name == "agy":
        found = _discover_agy_models()
    elif name == "grok":
        found = _discover_grok_models()
    elif name == "codex":
        found = _discover_codex_models()
    elif name == "claude":
        found = _discover_claude_models()
    else:
        found = []
    with _MODEL_CACHE_LOCK:
        _MODEL_CACHE[name] = (now, list(found))
    return found


def discover_all_models(installed_clis: list[str] | None = None, *, force_refresh: bool = False) -> dict:
    clis = installed_clis if installed_clis is not None else detect_installed_clis()
    models_by_cli = {c: discover_models_for_cli(c, force_refresh=force_refresh) for c in clis}
    return {
        "models": models_by_cli,
        "fetched_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


def command_for_cli(cli: str, prompt: str, model: str | None = None) -> tuple[str, list[str]] | None:
    custom = os.environ.get("ROADMAP_AGENT_CMD", "").strip()
    if custom:
        import shlex
        return (cli if cli and cli != "none" else "custom"), shlex.split(custom) + [prompt]
    name = cli.strip().lower()
    if name not in SUPPORTED_CLIS:
        return None
    exe = shutil.which(name)
    if not exe:
        return None
    m = _sanitize_model_id(model)
    base_m, effort = _split_model_effort(m)
    if name == "claude":
        cmd = [exe, "-p", prompt]
        if base_m:
            cmd.extend(["--model", base_m])
        if effort:
            cmd.extend(["--effort", effort])
        cmd.extend(["--dangerously-skip-permissions", "--output-format", "stream-json", "--verbose"])
        return "claude", cmd
    if name == "codex":
        cmd = [exe, "exec"]
        if base_m:
            cmd.extend(["-m", base_m])
        if effort:
            cmd.extend(["-c", f'model_reasoning_effort="{effort}"'])
        cmd.extend(["--dangerously-bypass-approvals-and-sandbox", "--skip-git-repo-check", prompt])
        return "codex", cmd
    if name == "agy":
        cmd = [exe, "-p", prompt]
        if m:
            cmd.extend(["--model", m])
        cmd.extend(["--dangerously-skip-permissions", "--output-format", "stream-json"])
        return "agy", cmd
    if name == "grok":
        cmd = [exe, "-p", prompt]
        if base_m:
            cmd.extend(["-m", base_m])
        if effort:
            cmd.extend(["--effort", effort])
        return "grok", cmd
    return None


def feedback_path_for(roadmap_path: Path, item_id: str) -> Path:
    return user_state_dir_for(roadmap_path) / "runs" / f"{item_id}-feedback.md"


def plan_path_for(roadmap_path: Path, item_id: str) -> Path:
    return user_state_dir_for(roadmap_path) / "runs" / f"{item_id}-plan.md"


def comments_path_for(roadmap_path: Path, item_id: str) -> Path:
    return user_state_dir_for(roadmap_path) / "runs" / f"{item_id}-comments.json"


def load_ticket_comments(roadmap_path: Path, item_id: str) -> list[dict]:
    cp = comments_path_for(roadmap_path, item_id)
    if not cp.exists() or cp.is_symlink() or not _is_safe_contained_path(cp, cp.parent):
        return []
    try:
        data = json.loads(cp.read_text(encoding="utf-8", errors="replace"))
        if isinstance(data, list):
            return [c for c in data if isinstance(c, dict) and c.get("body")]
    except Exception:
        pass
    return []


def add_ticket_comment(
    roadmap_path: Path,
    item_id: str,
    body: str,
    *,
    author: str = "Owner",
    role: str = "owner",
    kind: str = "comment",
) -> dict:
    clean_body = body.strip()
    if not clean_body:
        raise ValueError("Comment body cannot be empty")
    if len(clean_body) > 8000:
        clean_body = clean_body[:8000]
    comments = load_ticket_comments(roadmap_path, item_id)
    entry = {
        "id": f"c-{int(time.time() * 1000)}-{len(comments) + 1}",
        "kind": "activity" if kind == "activity" else "comment",
        "author": (author or "Owner").strip()[:64] or "Owner",
        "role": (role or "owner").strip()[:32] or "owner",
        "body": clean_body,
        "created_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    comments.append(entry)
    cp = comments_path_for(roadmap_path, item_id)
    write_text_atomic(cp, json.dumps(comments, indent=2) + "\n", allowed_root=cp.parent)
    return entry


def find_ticket_mockups(repo_root: Path, item_id: str) -> list[str]:
    slug_variants = {
        item_id.lower(),
        item_id.lower().replace("-", ""),
        item_id.lower().replace("_", ""),
    }
    found: list[str] = []
    search_dirs = [
        worktree_path_for(repo_root, item_id) / "docs" / "mockups",
        repo_root / "docs" / "mockups",
    ]
    for d in search_dirs:
        if not d.exists():
            continue
        for p in sorted(d.glob("*.html")):
            low = p.name.lower()
            if any(v in low for v in slug_variants) and p.name not in found:
                found.append(p.name)
    return found


def resolve_ticket_mockup(repo_root: Path, item_id: str, filename: str) -> Path | None:
    if not re.fullmatch(r"[A-Za-z0-9_-]+", item_id or ""):
        return None
    safe = Path(filename).name
    if not safe or not safe.lower().endswith(".html"):
        return None
    for d in (worktree_path_for(repo_root, item_id) / "docs" / "mockups", repo_root / "docs" / "mockups"):
        cand = d / safe
        if _is_safe_contained_path(cand, d) and cand.exists() and cand.is_file():
            return cand
    return None


def _requires_mockup_first(item: RoadmapItem, cfg: dict | None = None) -> bool:
    if cfg is not None and not cfg.get("mockup_first", True):
        return False
    return any("mockup" in t.lower() for t in (item.tags or []))


def _has_human_approval(roadmap_path: Path, item_id: str) -> bool:
    fb_path = feedback_path_for(roadmap_path, item_id)
    if not fb_path.exists() or fb_path.is_symlink():
        return False
    try:
        return "[APPROVED]" in fb_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False


def _extract_tail_question(tail_lines: list[str]) -> str:
    """Detect an explicit 'Question: ...' or human-approval question in the last lines of stage output."""
    cleaned = [ln.strip() for ln in tail_lines[-30:] if ln and ln.strip()]
    for line in reversed(cleaned):
        m = re.match(r"^(?:\*\*|__)?Question(?:\*\*|__)?\s*:\s*(.+)$", line, re.IGNORECASE)
        if m:
            q = re.sub(r"[*_`]+", "", m.group(1)).strip()
            if q and q.lower() not in ("none", "n/a", "none."):
                return q
    approval_cue = re.compile(
        r"\b(approv\w*|confirm\w*|proceed|cannot be closed|await\w*\s+approval|should i|do you want|would you like)\b",
        re.IGNORECASE,
    )
    for line in reversed(cleaned):
        if "?" in line and approval_cue.search(line):
            q = re.sub(r"[*_`]+", "", line).strip()
            if len(q) > 220:
                q = q[:219].rstrip() + "…"
            return q
    return ""


def _extract_plan_question(plan_path: Path) -> str:
    if not plan_path.exists() or plan_path.is_symlink():
        return ""
    try:
        for line in plan_path.read_text(encoding="utf-8", errors="replace").splitlines():
            m = re.match(r"^\s*(?:\*\*|__)?Question(?:\*\*|__)?\s*:\s*(.+)$", line, re.IGNORECASE)
            if m:
                q = re.sub(r"[*_`]+", "", m.group(1)).strip()
                if q:
                    return q
    except OSError:
        return ""
    return ""


def _has_plan_approval(roadmap_path: Path, item_id: str) -> bool:
    fb_path = feedback_path_for(roadmap_path, item_id)
    if not fb_path.exists() or fb_path.is_symlink():
        return False
    try:
        return "[PLAN APPROVED]" in fb_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False


def _stage_prompts(
    item: RoadmapItem,
    roadmap_path: Path,
    plan_path: Path,
    has_planner: bool,
    has_tester: bool,
) -> dict[str, str]:
    script_path = Path(__file__).resolve()
    details_txt = "\n".join(item.details) if item.details else "(see ROADMAP.md)"
    fb_path = feedback_path_for(roadmap_path, item.id)
    fb_block = ""
    if fb_path.exists() and not fb_path.is_symlink():
        fb_txt = fb_path.read_text(encoding="utf-8", errors="replace").strip()
        if fb_txt:
            fb_block = (
                "\nHUMAN APPROVAL & FEEDBACK (follow strictly; if mockup is approved, proceed directly to implementing production UI code):\n"
                + fb_txt
                + "\n\n"
            )
    comments_block = ""
    human_comments = [c for c in load_ticket_comments(roadmap_path, item.id) if c.get("kind") == "comment"]
    if human_comments:
        lines_c = [
            f"- [{c.get('created_at', '')}] {c.get('author', 'Owner')}: {c.get('body', '')}"
            for c in human_comments[-20:]
        ]
        comments_block = (
            "\nTICKET COMMENTS & HUMAN INSTRUCTIONS (follow strictly — these are direct answers and instructions from the owner):\n"
            + "\n".join(lines_c)
            + "\n\n"
        )
    cfg_prompt = load_config(roadmap_path)
    mockup_enabled = bool(cfg_prompt.get("mockup_first", True))
    awaiting_mockup_approval = _requires_mockup_first(item, cfg_prompt) and not _has_human_approval(roadmap_path, item.id)
    gate_tags_txt = (
        "[owner-gated], [needs-approval], [UI: HTML Mockup First]"
        if mockup_enabled
        else "[owner-gated], [needs-approval] (HTML mockup gates are DISABLED for this repo — build production UI directly without pausing for mockups)"
    )
    autonomy_policy = (
        "AUTONOMY & APPROVAL POLICY:\n"
        f"- Only pause for human approval on: (1) explicit gate tags ({gate_tags_txt}), "
        "(2) irreversible/external/financial/production actions (live deploys, billing/Stripe, DNS/SSL cut-overs, destructive DB deletes, missing owner secrets), "
        "or (3) material architectural/scope ambiguity not answered in the ticket or comments.\n"
        "- Routine features, UI screens, refactors, bugfixes, docs, and tests MUST run end-to-end without pausing for approval.\n"
        "- Whenever human approval IS genuinely required, end with one plain-English line: Question: <simple question> (never a wall of text).\n\n"
    )
    header = (
        f"Roadmap ticket {item.id}: {item.title}\n"
        f"Section: {item.section}\n"
        f"Details:\n{details_txt}\n\n"
        + fb_block
        + comments_block
        + autonomy_policy
    )
    finish_cmd = (
        f'python3 "{script_path}" finish '
        f'--id "{item.id}" '
        f'--summary "<concise summary of what was built>" '
        f'--detail "<deliverable 1>" --detail "<verification>" '
        f'"{roadmap_path.resolve()}"'
    )
    planner_prompt = (
        header
        + "Role: PLANNER (Stage 1).\n"
        + f"1. Inspect the codebase and acceptance criteria for {item.id}.\n"
        + f"2. Write a concise, human-scannable plan to: {plan_path}\n"
        + "   Use this exact compact structure (plain English, 1 short line per bullet, no walls of text):\n"
        + "   # <Short Plan Title>\n"
        + "   Goal: <1 crisp sentence>\n"
        + "   Question: <1 simple plain-English yes/no approval question for the human>\n"
        + "   ## Steps\n"
        + "   1. **<Action>** — <5-12 word summary>\n"
        + "   ## Verification\n"
        + "   - <short check 1>\n"
        + "   ## Risks\n"
        + "   - <short risk or 'None'>\n"
        + (
            f"   Note: This ticket is tagged [UI: HTML Mockup First]. Plan a standalone HTML mockup at docs/mockups/{item.id.lower()}-mockup.html first for human review.\n"
            if awaiting_mockup_approval
            else ""
        )
        + "3. Whenever anything needs human approval, state it in simple terms with 'Question: <question text>' — never a wall of text.\n"
        + "4. Do NOT edit production code or mark the ticket done; the Builder stage runs next.\n"
    )
    builder_steps = (
        f"1. Read the implementation plan at {plan_path} if it exists.\n"
        if has_planner
        else ""
    )
    if awaiting_mockup_approval:
        builder_tail = (
            f"2. This ticket is tagged [UI: HTML Mockup First] and has NOT been approved yet.\n"
            f"   Build ONLY a standalone HTML mockup at docs/mockups/{item.id.lower()}-mockup.html (self-contained HTML/CSS, no external CDN).\n"
            f"3. Do NOT implement production UI code and do NOT run roadmap.py finish yet — stop so the human can preview the mockup and approve it.\n"
            f"4. End with one short plain-English line: Question: <simple approval question for the human> (no wall of text).\n"
        )
    elif has_tester:
        builder_tail = (
            "2. Implement the ticket cleanly and make sure the project compiles and passes lints.\n"
            "3. Leave the working tree ready for the Tester stage (do NOT run roadmap.py finish yet).\n"
        )
    else:
        builder_tail = (
            "2. Implement the ticket cleanly and run all project tests/lints until passing.\n"
            "3. Commit your changes.\n"
            f"4. Finish the ticket by running:\n   {finish_cmd}\n"
        )
    builder_prompt = header + "Role: BUILDER.\n" + builder_steps + builder_tail
    tester_prompt = (
        header
        + "Role: TESTER (Final Verification Stage).\n"
        + "1. Review `git status` and `git diff` against the ticket acceptance criteria.\n"
        + "2. Run the project's test suite, typechecks, and linters; fix any issues you find.\n"
        + "3. Commit the verified changes cleanly.\n"
        + f"4. Finish the ticket by running:\n   {finish_cmd}\n"
    )
    return {"planner": planner_prompt, "builder": builder_prompt, "tester": tester_prompt}


def _summarize_tool_input(inp: object) -> str:
    if not isinstance(inp, dict):
        return str(inp)[:120] if inp else ""
    for k in ("command", "CommandLine", "file_path", "path", "Path", "TargetFile", "pattern", "query", "toolSummary"):
        v = inp.get(k)
        if v:
            s = str(v).replace("\n", " ").strip()
            return s[:140] + ("..." if len(s) > 140 else "")
    return ""


def _format_stream_line(cli_name: str, raw_line: str, delta_buf: list[str]) -> list[str]:
    stripped = raw_line.strip()
    if not stripped:
        return []
    if cli_name not in ("claude", "agy") or not stripped.startswith("{"):
        return [raw_line.rstrip("\r\n")]
    try:
        ev = json.loads(stripped)
    except Exception:
        return [raw_line.rstrip("\r\n")]
    if not isinstance(ev, dict):
        return []

    out: list[str] = []
    # Claude Code stream-json
    etype = ev.get("type")
    if etype == "system":
        return []
    if etype == "assistant":
        msg = ev.get("message") or {}
        for blk in msg.get("content") or []:
            if not isinstance(blk, dict):
                continue
            btype = blk.get("type")
            if btype == "tool_use":
                name = blk.get("name", "tool")
                arg = _summarize_tool_input(blk.get("input"))
                out.append(f"▸ {name} {arg}".strip())
            elif btype == "text":
                for ln in str(blk.get("text", "")).splitlines():
                    if ln.strip():
                        out.append(ln)
        return out
    if etype == "user":
        msg = ev.get("message") or {}
        for blk in msg.get("content") or []:
            if isinstance(blk, dict) and blk.get("type") == "tool_result" and blk.get("is_error"):
                snippet = str(blk.get("content", ""))[:180].replace("\n", " ")
                out.append(f"error: {snippet}")
        return out
    if etype == "result":
        if ev.get("is_error"):
            out.append(f"error: {str(ev.get('result', 'failed'))[:200]}")
        else:
            dur = ev.get("duration_ms")
            dur_s = f" ({dur / 1000:.1f}s)" if isinstance(dur, (int, float)) else ""
            out.append(f"✓ {cli_name} finished{dur_s}")
        return out

    # AGY CLI stream-json
    aev = ev.get("event")
    if aev == "init":
        return [f"[{cli_name}] session initialized"]
    if aev == "step_update":
        su = ev.get("step_update") or {}
        stype = str(su.get("step_type", ""))
        state = str(su.get("state", ""))
        delta = su.get("text_delta")
        if delta:
            delta_buf.append(str(delta))
            joined = "".join(delta_buf)
            if "\n" in joined:
                parts = joined.split("\n")
                for ln in parts[:-1]:
                    if ln.strip():
                        out.append(ln)
                delta_buf.clear()
                if parts[-1]:
                    delta_buf.append(parts[-1])
        elif stype and stype not in ("user_input", "agent_response", "thinking"):
            tname = su.get("tool_name") or stype
            arg = _summarize_tool_input(su.get("tool_input") or su.get("input") or su)
            if state in ("ACTIVE", "RUNNING", ""):
                out.append(f"▸ {tname} {arg}".strip())
        if state == "DONE" and delta_buf:
            rem = "".join(delta_buf).strip()
            delta_buf.clear()
            if rem:
                out.append(rem)
        return out
    if aev == "result":
        if delta_buf:
            rem = "".join(delta_buf).strip()
            delta_buf.clear()
            if rem:
                out.append(rem)
        res = ev.get("result") or {}
        status = str(res.get("status", "DONE"))
        dur = res.get("duration_seconds")
        dur_s = f" ({dur:.1f}s)" if isinstance(dur, (int, float)) else ""
        prefix = "✓" if status.upper() == "SUCCESS" else "error:"
        out.append(f"{prefix} {cli_name} {status.lower()}{dur_s}")
        return out
    return []


def run_ticket_pipeline(roadmap_path: Path, item_id: str, *, skip_planner: bool = False) -> int:
    items = parse_roadmap(roadmap_path)
    item = next((i for i in items if i.id.upper() == item_id.upper()), None)
    if not item:
        return 2
    cfg = load_config(roadmap_path)
    roles = effective_roles(cfg)
    stage_models = effective_models(cfg)
    stages: list[tuple[str, str]] = []
    if roles["planner"] != "none" and not (skip_planner and (roles["builder"] != "none" or roles["tester"] != "none")):
        stages.append(("planner", roles["planner"]))
    if roles["builder"] != "none":
        stages.append(("builder", roles["builder"]))
    if roles["tester"] != "none":
        stages.append(("tester", roles["tester"]))
    if not stages:
        return 1

    repo_root = roadmap_path.resolve().parent
    work_cwd = repo_root
    wt_branch: str | None = None
    if cfg.get("worktrees", True):
        wt_info = ensure_ticket_worktree(repo_root, item.id)
        if wt_info:
            work_cwd, wt_branch = wt_info

    rdir = runs_dir_for(roadmap_path)
    rdir.mkdir(parents=True, exist_ok=True)
    log_path = rdir / f"{item.id}.log"
    plan_path = plan_path_for(roadmap_path, item.id)
    plan_path.parent.mkdir(parents=True, exist_ok=True)
    prompts = _stage_prompts(
        item,
        roadmap_path,
        plan_path,
        has_planner=(roles["planner"] != "none"),
        has_tester=(roles["tester"] != "none"),
    )

    def write_active(stage_name: str, cli_name: str, idx: int) -> None:
        info = {
            "id": item.id,
            "stage": stage_name,
            "stage_index": idx + 1,
            "stage_total": len(stages),
            "agent": cli_name,
            "pid": os.getpid(),
            "started_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "log": str(log_path),
            "roles": roles,
            "worktree": str(work_cwd) if wt_branch else None,
            "branch": wt_branch,
        }
        ap = active_run_path_for(roadmap_path, item.id)
        write_text_atomic(ap, json.dumps(info, indent=2) + "\n", allowed_root=rdir)

    _ensure_safe_target(log_path, rdir)
    try:
        with open(log_path, "ab") as lf:
            if wt_branch:
                lf.write(f"=== Worktree: {work_cwd} (branch {wt_branch}) ===\n".encode("utf-8"))
                lf.flush()
            last_stage_lines: list[str] = []
            last_stage_name = stages[-1][0]
            for idx, (stage_name, cli_name) in enumerate(stages):
                if stage_name == "builder" and not skip_planner and cfg.get("plan_approval", False) and roles["planner"] != "none" and not _has_plan_approval(roadmap_path, item.id):
                    plan_q = _extract_plan_question(plan_path) or f"Approve this plan for {item.id} so Builder can implement it?"
                    lf.write(f"\n=== Paused before Builder: awaiting human plan approval for {item.id} ===\nQuestion: {plan_q}\n".encode("utf-8"))
                    lf.flush()
                    record_run_status(roadmap_path, item.id, "awaiting_approval", stage="planner", exit_code=0, message="Awaiting human plan approval", question=plan_q)
                    return 0
                if stage_name == "tester" and _requires_mockup_first(item, cfg) and not _has_human_approval(roadmap_path, item.id):
                    mockup_q = f"Approve the HTML mockup for {item.id} to build the production UI?"
                    lf.write(f"\n=== Paused before Tester: awaiting human mockup approval for {item.id} ===\nQuestion: {mockup_q}\n".encode("utf-8"))
                    lf.flush()
                    record_run_status(roadmap_path, item.id, "awaiting_approval", stage="builder", exit_code=0, message="Awaiting human mockup approval", question=mockup_q)
                    return 0
                if stage_name == "planner" and plan_path.exists() and plan_path.stat().st_size > 0:
                    lf.write(f"\n=== Stage {idx + 1}/{len(stages)}: Planner ({cli_name}) reused existing plan ===\n".encode("utf-8"))
                    lf.flush()
                    continue
                stage_model = stage_models.get(stage_name, "")
                resolved = (
                    command_for_cli(cli_name, prompts[stage_name], model=stage_model)
                    if stage_model
                    else command_for_cli(cli_name, prompts[stage_name])
                )
                if not resolved:
                    lf.write(f"\n=== Stage {idx + 1}/{len(stages)}: {stage_name.title()} ({cli_name}) unavailable ===\n".encode("utf-8"))
                    lf.flush()
                    record_run_status(roadmap_path, item.id, "failed", stage=stage_name, exit_code=1, message=f"CLI {cli_name} unavailable")
                    return 1
                actual_cli, cmd = resolved
                write_active(stage_name, actual_cli, idx)
                record_run_status(roadmap_path, item.id, "running", stage=stage_name)
                model_tag = f" · {stage_model}" if stage_model else ""
                lf.write(f"\n=== Stage {idx + 1}/{len(stages)}: {stage_name.title()} ({actual_cli}{model_tag}) ===\n".encode("utf-8"))
                lf.flush()
                env = os.environ.copy()
                env["PYTHONUNBUFFERED"] = "1"
                env["NO_COLOR"] = "1"
                if wt_branch and (repo_root / "Cargo.toml").exists() and "CARGO_TARGET_DIR" not in env:
                    env["CARGO_TARGET_DIR"] = str(repo_root / "target")
                proc = subprocess.Popen(
                    cmd,
                    cwd=str(work_cwd),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    env=env,
                    bufsize=1,
                )
                assert proc.stdout is not None
                timed_out = threading.Event()
                stage_timeout = int(cfg.get("stage_timeout_sec", 1800) or 0)
                timer: threading.Timer | None = None
                if stage_timeout > 0:
                    def _on_timeout(p: subprocess.Popen = proc) -> None:
                        timed_out.set()
                        try:
                            p.terminate()
                        except OSError:
                            pass
                    timer = threading.Timer(stage_timeout, _on_timeout)
                    timer.daemon = True
                    timer.start()
                last_stage_lines: list[str] = []
                last_stage_name = stage_name
                try:
                    delta_buf: list[str] = []
                    for raw_line in proc.stdout:
                        decoded = raw_line.decode("utf-8", errors="replace")
                        for formatted in _format_stream_line(actual_cli, decoded, delta_buf):
                            last_stage_lines.append(formatted)
                            if len(last_stage_lines) > 40:
                                del last_stage_lines[:-40]
                            lf.write((formatted + "\n").encode("utf-8"))
                            lf.flush()
                    if delta_buf:
                        rem = "".join(delta_buf).strip()
                        if rem:
                            last_stage_lines.append(rem)
                            lf.write((rem + "\n").encode("utf-8"))
                            lf.flush()
                    rc = proc.wait()
                finally:
                    if timer is not None:
                        timer.cancel()
                if timed_out.is_set():
                    lf.write(f"\n=== Stage {stage_name.title()} timed out after {stage_timeout}s — stopping pipeline ===\n".encode("utf-8"))
                    lf.flush()
                    record_run_status(roadmap_path, item.id, "failed", stage=stage_name, exit_code=124, message=f"{stage_name.title()} timed out after {stage_timeout}s")
                    return 124
                if rc != 0:
                    lf.write(f"\n=== Stage {stage_name.title()} failed (exit {rc}) — stopping pipeline ===\n".encode("utf-8"))
                    lf.flush()
                    record_run_status(roadmap_path, item.id, "failed", stage=stage_name, exit_code=rc, message=f"{stage_name.title()} exited with code {rc}")
                    return rc
            refreshed_items = parse_roadmap(roadmap_path)
            refreshed_it = next((i for i in refreshed_items if i.id.upper() == item.id.upper()), None)
            is_now_done = bool(refreshed_it and refreshed_it.status == "done")
            tail_q = "" if is_now_done else _extract_tail_question(last_stage_lines if stages else [])
            if not skip_planner and cfg.get("plan_approval", False) and roles["planner"] != "none" and not _has_plan_approval(roadmap_path, item.id):
                plan_q = _extract_plan_question(plan_path) or f"Approve this plan for {item.id} so Builder can implement it?"
                lf.write(f"\n=== Paused: awaiting human plan approval for {item.id} ===\nQuestion: {plan_q}\n".encode("utf-8"))
                lf.flush()
                record_run_status(roadmap_path, item.id, "awaiting_approval", stage="planner", exit_code=0, message="Awaiting human plan approval", question=plan_q)
            elif _requires_mockup_first(item, cfg) and not _has_human_approval(roadmap_path, item.id):
                mockup_q = f"Approve the HTML mockup for {item.id} to build the production UI?"
                lf.write(f"\n=== Paused: awaiting human mockup approval for {item.id} ===\nQuestion: {mockup_q}\n".encode("utf-8"))
                lf.flush()
                record_run_status(roadmap_path, item.id, "awaiting_approval", stage="builder", exit_code=0, message="Awaiting human mockup approval", question=mockup_q)
            elif tail_q:
                lf.write(f"\n=== Paused: {item.id} needs human approval ===\nQuestion: {tail_q}\n".encode("utf-8"))
                lf.flush()
                record_run_status(roadmap_path, item.id, "awaiting_approval", stage=last_stage_name, exit_code=0, message="Awaiting human approval", question=tail_q)
            elif is_now_done:
                lf.write(f"\n=== Pipeline finished — {item.id} is Done ===\n".encode("utf-8"))
                lf.flush()
                record_run_status(roadmap_path, item.id, "completed", exit_code=0)
            else:
                lf.write(f"\n=== Pipeline finished — {item.id} is still In Progress (review or mark Done) ===\n".encode("utf-8"))
                lf.flush()
                record_run_status(roadmap_path, item.id, "completed", exit_code=0)
        return 0
    finally:
        for ap in (active_run_path_for(roadmap_path, item.id), rdir / "active.json"):
            if ap.exists() and not ap.is_symlink():
                try:
                    cur = json.loads(ap.read_text(encoding="utf-8"))
                    if int(cur.get("pid", 0)) == os.getpid():
                        ap.unlink()
                except Exception:
                    pass


_SPAWN_LOCK = threading.Lock()


def spawn_agent_for_ticket(
    roadmap_path: Path,
    item: RoadmapItem,
    *,
    append_log: bool = False,
    skip_planner: bool = False,
) -> dict | None:
    """Spawn a detached pipeline runner (Planner -> Builder -> Tester) for `item`."""
    with _SPAWN_LOCK:
        running = active_runs_info(roadmap_path)
        for ex in running:
            if str(ex.get("id", "")).upper() == item.id.upper():
                return ex
        cfg = load_config(roadmap_path)
        max_parallel = clamp_max_parallel(cfg.get("max_parallel", 1)) if cfg.get("worktrees", True) else 1
        if len(running) >= max_parallel:
            return None
        roles = effective_roles(cfg)
        if roles["builder"] == "none" and not os.environ.get("ROADMAP_AGENT_CMD", "").strip():
            return None
        stage_names = ("builder", "tester") if (skip_planner and (roles["builder"] != "none" or roles["tester"] != "none")) else ("planner", "builder", "tester")
        stages = [
            (r, roles[r]) for r in stage_names
            if roles[r] != "none"
        ]
        if not stages:
            return None
        first_stage, first_cli = stages[0]

        rdir = runs_dir_for(roadmap_path)
        rdir.mkdir(parents=True, exist_ok=True)
        log_path = rdir / f"{item.id}.log"
        _ensure_safe_target(log_path, rdir)
        chain_str = " -> ".join(f"{r}:{c}" for r, c in stages)
        log_mode = "ab" if append_log else "wb"
        with open(log_path, log_mode) as lf:
            prefix = "\n" if append_log else ""
            lf.write(f"{prefix}=== Starting pipeline ({chain_str}) for {item.id}: {item.title} ===\n".encode("utf-8"))

        cmd = [
            sys.executable,
            "-B",
            str(Path(__file__).resolve()),
            "_run-ticket",
            item.id,
            str(roadmap_path.resolve()),
        ]
        if skip_planner:
            cmd.append("--skip-planner")
        proc = subprocess.Popen(
            cmd,
            cwd=str(roadmap_path.resolve().parent),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            **_detached_popen_kwargs(),
        )
        info = {
            "id": item.id,
            "stage": first_stage,
            "stage_index": 1,
            "stage_total": len(stages),
            "agent": first_cli,
            "pid": proc.pid,
            "started_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "log": str(log_path),
            "roles": roles,
        }
        ap = active_run_path_for(roadmap_path, item.id)
        _ensure_safe_target(ap, rdir)
        # Only write initial stub if the child has not already written richer state or exited.
        already_written = False
        if ap.exists():
            try:
                cur = json.loads(ap.read_text(encoding="utf-8"))
                if int(cur.get("pid", 0)) == proc.pid:
                    already_written = True
            except Exception:
                pass
        if not already_written and proc.poll() is None:
            write_text_atomic(ap, json.dumps(info, indent=2) + "\n", allowed_root=rdir)
        threading.Thread(target=proc.wait, daemon=True).start()
        return info


def resume_ticket(roadmap_path: Path, item_id: str, action: str, message: str) -> dict | None:
    items = parse_roadmap(roadmap_path)
    item = next((i for i in items if i.id.upper() == item_id.upper()), None)
    if not item:
        return None
    if item.status != "in_progress":
        set_item_status(roadmap_path, item.id, "in_progress", None, None)
    rdir = runs_dir_for(roadmap_path)
    rdir.mkdir(parents=True, exist_ok=True)
    ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    statuses = load_run_statuses(roadmap_path)
    cur_rs = statuses.get(item.id) or {}
    awaiting_plan = (
        cur_rs.get("state") == "awaiting_approval"
        and cur_rs.get("stage") == "planner"
    )
    if awaiting_plan:
        tag = "PLAN APPROVED" if action == "approve" else "PLAN FEEDBACK"
        note = message.strip() or (
            "Plan approved — proceed to Builder stage."
            if action == "approve"
            else "Please revise the implementation plan based on the feedback above."
        )
        if action != "approve":
            # Remove stale plan so Planner re-runs and revises it with feedback
            pp = plan_path_for(roadmap_path, item.id)
            if pp.exists() and not pp.is_symlink():
                try:
                    pp.unlink()
                except OSError:
                    pass
    else:
        tag = "APPROVED" if action == "approve" else "FEEDBACK"
        note = message.strip() or ("Approved — proceed with full implementation and verification." if action == "approve" else "Please address requested changes and re-run.")
    fb_path = feedback_path_for(roadmap_path, item.id)
    fb_path.parent.mkdir(parents=True, exist_ok=True)
    _ensure_safe_target(fb_path, fb_path.parent)
    with open(fb_path, "a", encoding="utf-8") as fh:
        fh.write(f"- [{ts}] [{tag}] {note}\n")
    try:
        if message.strip():
            add_ticket_comment(roadmap_path, item.id, message.strip(), author="Owner", role="owner", kind="comment")
        add_ticket_comment(
            roadmap_path,
            item.id,
            f"{tag}: {note}",
            author="System",
            role="system",
            kind="activity",
        )
    except Exception:
        pass
    log_path = rdir / f"{item.id}.log"
    _ensure_safe_target(log_path, rdir)
    with open(log_path, "ab") as lf:
        lf.write(f"\n=== Human {tag}: {note} ===\n".encode("utf-8"))
    # Clear stale active.json if previous process exited
    if active_run_info(roadmap_path) is None:
        ap = rdir / "active.json"
        if ap.exists():
            try:
                ap.unlink()
            except OSError:
                pass
    return spawn_agent_for_ticket(roadmap_path, item, append_log=True)


def start_next_ready(roadmap_path: Path, spawn: bool = False) -> tuple[RoadmapItem | None, dict | None]:
    with roadmap_lock(roadmap_path):
        items = parse_roadmap(roadmap_path)
        active_ids = {r.get("id", "").upper() for r in active_runs_info(roadmap_path)}
        statuses = load_run_statuses(roadmap_path)
        paused_states = {"awaiting_approval", "failed", "cancelled"}
        active = next(
            (
                i
                for i in items
                if i.status == "in_progress"
                and i.id.upper() not in active_ids
                and (statuses.get(i.id) or {}).get("state") not in paused_states
            ),
            None,
        )
        if active is None:
            # Don't start another ticket if an existing in_progress ticket is running or paused and we're at capacity
            cfg = load_config(roadmap_path)
            max_parallel = clamp_max_parallel(cfg.get("max_parallel", 1)) if cfg.get("worktrees", True) else 1
            in_prog_count = sum(1 for i in items if i.status == "in_progress")
            if in_prog_count >= max_parallel:
                return None, None
            active = next((i for i in items if i.status == "todo" and not i.waiting_on), None)
            if not active:
                return None, None
            set_item_status(roadmap_path, active.id, "in_progress", None, None)
    run_info = spawn_agent_for_ticket(roadmap_path, active) if spawn else None
    return active, run_info


def ensure_auto_started(roadmap_path: Path) -> tuple[RoadmapItem | None, dict | None]:
    """If auto_start is enabled and capacity is available, kick off ready tickets up to max_parallel."""
    cfg = load_config(roadmap_path)
    if not cfg.get("auto_start", False):
        return None, None
    max_parallel = clamp_max_parallel(cfg.get("max_parallel", 1)) if cfg.get("worktrees", True) else 1
    first_started: RoadmapItem | None = None
    first_run: dict | None = None
    for _ in range(max_parallel):
        if len(active_runs_info(roadmap_path)) >= max_parallel:
            break
        started, run_info = start_next_ready(roadmap_path, spawn=True)
        if not started:
            break
        if first_started is None:
            first_started, first_run = started, run_info
        if not run_info:
            break
    return first_started, first_run


def audit_log_path_for(roadmap_path: Path) -> Path:
    return runs_dir_for(roadmap_path) / "AUDIT.log"


def audit_active_path_for(roadmap_path: Path) -> Path:
    return runs_dir_for(roadmap_path) / "audit-active.json"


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
    return Path(__file__).resolve().parent.parent / "audit" / "WORKFLOW.md"


def _audit_renderer_path() -> Path:
    return Path(__file__).resolve().parent.parent / "audit" / "scripts" / "render_audit_html.py"


def build_audit_prompt(
    roadmap_path: Path,
    scope: list[str],
    depth: str,
    focus: str = "",
) -> str:
    repo_root = roadmap_path.resolve().parent
    wf_path = _audit_workflow_path()
    wf_text = wf_path.read_text(encoding="utf-8", errors="replace") if wf_path.exists() else ""
    today = datetime.date.today().isoformat()
    out_dir = repo_root / "docs" / "audits"
    target_file = out_dir / f"audit-{today}.md"
    suffix = 2
    while target_file.exists():
        target_file = out_dir / f"audit-{today}-{suffix}.md"
        suffix += 1
    rel_target = target_file.relative_to(repo_root)
    scope_csv = ", ".join(scope) if scope else "bugs, refactor"
    focus_line = focus.strip() or "full audit"
    return (
        f"You are running a standalone READ-ONLY codebase audit on: {repo_root}\n"
        f"Scope: {scope_csv}\n"
        f"Depth: {depth}\n"
        f"Focus: {focus_line}\n"
        f"Output file: {rel_target} (absolute: {target_file})\n\n"
        "STRICT RULES:\n"
        "- Do NOT edit any production source files, do NOT run git commit or git push.\n"
        "- Write ONLY the audit markdown file at the Output file path above using the exact checklist format below.\n"
        "- Print clear phase progress lines (=== Phase 0: Security ===, === Phase 1: Reconnaissance ===, === Phase 2: Synthesis ===, === Phase 3: Report ===) as you work.\n"
        "- Do NOT ask interactive questions; complete autonomously and exit 0.\n\n"
        + wf_text
    )


_AUDIT_ITEM_RE = re.compile(
    r"^\s*-\s+\[(?P<done>[ xX])\]\s+"
    r"(?:~~)?"
    r"\*\*\[(?P<num>\d+)\]\s+\[(?P<sev>P[0-3])\]\s+(?P<cat>[^*]+?)\*\*"
    r"\s*(?:—|--|-)\s*"
    r"(?P<title>.+?)"
    r"(?:~~(?:\s+\*\*COMPLETED\s+(?P<completed>[^*]+)\*\*)?)?\s*$"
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
        if s.startswith("Quick run (--quick):"):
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
                "what": "",
                "why": "",
                "location": "",
            }
            continue
        if current_item is not None and s:
            if s.startswith("📍"):
                current_item["location"] = s.lstrip("📍").strip()
            elif s.startswith("↳"):
                pass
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
        rel_file = str(md_path.relative_to(repo_root))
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


def latest_audit_md_path(roadmap_path: Path) -> Path | None:
    audits_dir = roadmap_path.resolve().parent / "docs" / "audits"
    if not audits_dir.exists() or audits_dir.is_symlink():
        return None
    files = [p for p in audits_dir.glob("audit-*.md") if p.is_file() and not p.is_symlink()]
    if not files:
        return None
    files.sort(key=lambda p: (p.stat().st_mtime, p.name), reverse=True)
    return files[0]


def parse_latest_audit(roadmap_path: Path) -> dict:
    repo_root = roadmap_path.resolve().parent
    latest = latest_audit_md_path(roadmap_path)
    if not latest:
        return {
            "exists": False,
            "file": "",
            "html_exists": False,
            "title": "",
            "focus": "",
            "quick_banner": "",
            "counts": {"P0": 0, "P1": 0, "P2": 0, "P3": 0, "total": 0},
            "findings": [],
        }
    return parse_audit_markdown_file(latest, repo_root)


def import_audit_findings_to_roadmap(roadmap_path: Path, finding_nums: list[int]) -> list[str]:
    latest = parse_latest_audit(roadmap_path)
    if not latest.get("exists"):
        return []
    wanted = {int(n) for n in finding_nums}
    selected = [f for f in latest["findings"] if int(f["num"]) in wanted]
    if not selected:
        return []
    items = parse_roadmap(roadmap_path)
    # Detect the repo's dominant ID prefix (default RM) and highest numeric suffix for that prefix
    prefix_counts: dict[str, int] = {}
    prefix_max: dict[str, int] = {}
    for it in items:
        m = re.match(r"^([A-Za-z]+)-(\d+)$", it.id)
        if m:
            p_key = m.group(1)
            num_val = int(m.group(2))
            prefix_counts[p_key] = prefix_counts.get(p_key, 0) + 1
            prefix_max[p_key] = max(prefix_max.get(p_key, 0), num_val)
    prefix = max(prefix_counts, key=lambda k: (prefix_counts[k], k == "RM")) if prefix_counts else "RM"
    max_num = prefix_max.get(prefix, 0)
    pad = 2 if max_num < 100 else 3
    new_ids: list[str] = []
    block_lines: list[str] = [f"\n### [Epic] Codebase Audit Remediation ({latest['file']})"]
    for f in selected:
        max_num += 1
        nid = f"{prefix}-{max_num:0{pad}d}"
        new_ids.append(nid)
        loc = f" (`{f['location']}`)" if f.get("location") else ""
        block_lines.append(f"- [ ] `{nid}` [{f['sev']} {f['category']}] {f['title']}{loc}")
        if f.get("what"):
            block_lines.append(f"  - {f['what']}")
        if f.get("why"):
            block_lines.append(f"  - Impact: {f['why']}")
    content = roadmap_path.read_text(encoding="utf-8")
    lines = content.splitlines()
    # Insert right before ## Next or ## Later if present, else append to end
    insert_idx = len(lines)
    for idx, ln in enumerate(lines):
        if re.match(r"^##\s+(Next|Later)\b", ln.strip(), re.IGNORECASE):
            insert_idx = idx
            break
    lines[insert_idx:insert_idx] = block_lines + [""]
    write_text_atomic(roadmap_path, "\n".join(lines) + "\n")
    return new_ids


def run_audit_task(
    roadmap_path: Path,
    *,
    cli: str | None = None,
    model: str | None = None,
    scope: list[str] | None = None,
    depth: str | None = None,
    focus: str = "",
) -> int:
    cfg = load_config(roadmap_path)
    acfg = effective_audit_config(cfg)
    chosen_cli = (cli or acfg["cli"] or "").strip().lower()
    chosen_model = _sanitize_model_id(model if model is not None else acfg["model"])
    chosen_scope = scope if scope else acfg["scope"]
    chosen_depth = depth if depth in ("quick", "deep") else acfg["depth"]

    rdir = runs_dir_for(roadmap_path)
    rdir.mkdir(parents=True, exist_ok=True)
    log_path = audit_log_path_for(roadmap_path)
    ap = audit_active_path_for(roadmap_path)
    repo_root = roadmap_path.resolve().parent

    prompt = build_audit_prompt(roadmap_path, chosen_scope, chosen_depth, focus)
    resolved = (
        command_for_cli(chosen_cli, prompt, model=chosen_model)
        if chosen_model
        else command_for_cli(chosen_cli, prompt)
    )
    _ensure_safe_target(log_path, rdir)
    if not resolved:
        with open(log_path, "ab") as lf:
            lf.write(f"\n=== Audit CLI '{chosen_cli}' unavailable ===\n".encode("utf-8"))
        return 1

    actual_cli, cmd = resolved
    info = {
        "pid": os.getpid(),
        "cli": actual_cli,
        "model": chosen_model,
        "scope": chosen_scope,
        "depth": chosen_depth,
        "focus": focus.strip(),
        "started_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    write_text_atomic(ap, json.dumps(info, indent=2) + "\n", allowed_root=rdir)
    try:
        with open(log_path, "ab") as lf:
            model_tag = f" · {chosen_model}" if chosen_model else ""
            lf.write(f"=== Running Audit ({actual_cli}{model_tag} · {chosen_depth} · {', '.join(chosen_scope)}) ===\n".encode("utf-8"))
            lf.flush()
            env = os.environ.copy()
            env["PYTHONUNBUFFERED"] = "1"
            env["NO_COLOR"] = "1"
            proc = subprocess.Popen(
                cmd,
                cwd=str(repo_root),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                env=env,
                bufsize=1,
            )
            assert proc.stdout is not None
            delta_buf: list[str] = []
            for raw_line in proc.stdout:
                decoded = raw_line.decode("utf-8", errors="replace")
                for formatted in _format_stream_line(actual_cli, decoded, delta_buf):
                    lf.write((formatted + "\n").encode("utf-8"))
                    lf.flush()
            if delta_buf:
                rem = "".join(delta_buf).strip()
                if rem:
                    lf.write((rem + "\n").encode("utf-8"))
                    lf.flush()
            rc = proc.wait()
            if rc == 0:
                latest_md = latest_audit_md_path(roadmap_path)
                renderer = _audit_renderer_path()
                if latest_md and renderer.exists():
                    subprocess.run(
                        [sys.executable, "-B", str(renderer), str(latest_md)],
                        cwd=str(repo_root),
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        check=False,
                    )
                lf.write(f"\n=== Audit complete ({latest_md.name if latest_md else 'done'}) ===\n".encode("utf-8"))
            else:
                lf.write(f"\n=== Audit failed (exit {rc}) ===\n".encode("utf-8"))
            lf.flush()
            return rc
    finally:
        if ap.exists() and not ap.is_symlink():
            try:
                cur = json.loads(ap.read_text(encoding="utf-8"))
                if int(cur.get("pid", 0)) == os.getpid():
                    ap.unlink()
            except Exception:
                pass


def spawn_audit_task(
    roadmap_path: Path,
    *,
    cli: str | None = None,
    model: str | None = None,
    scope: list[str] | None = None,
    depth: str | None = None,
    focus: str = "",
) -> dict | None:
    running = active_audit_info(roadmap_path)
    if running:
        return running
    cfg = load_config(roadmap_path)
    acfg = effective_audit_config(cfg)
    chosen_cli = (cli or acfg["cli"] or "").strip().lower()
    if not chosen_cli or chosen_cli == "none":
        return None
    chosen_model = _sanitize_model_id(model if model is not None else acfg["model"])
    chosen_scope = scope if scope else acfg["scope"]
    chosen_depth = depth if depth in ("quick", "deep") else acfg["depth"]

    rdir = runs_dir_for(roadmap_path)
    rdir.mkdir(parents=True, exist_ok=True)
    log_path = audit_log_path_for(roadmap_path)
    _ensure_safe_target(log_path, rdir)
    with open(log_path, "wb") as lf:
        lf.write(f"=== Starting Standalone Audit ({chosen_cli} · {chosen_depth} · {', '.join(chosen_scope)}) ===\n".encode("utf-8"))

    cmd = [
        sys.executable,
        "-B",
        str(Path(__file__).resolve()),
        "_run-audit",
        str(roadmap_path.resolve()),
        "--cli", chosen_cli,
        "--depth", chosen_depth,
        "--scope", ",".join(chosen_scope),
    ]
    if chosen_model:
        cmd.extend(["--model", chosen_model])
    if focus.strip():
        cmd.extend(["--focus", focus.strip()])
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
        "focus": focus.strip(),
        "started_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    ap = audit_active_path_for(roadmap_path)
    if not ap.exists():
        write_text_atomic(ap, json.dumps(info, indent=2) + "\n", allowed_root=rdir)
    return info


def cancel_active_audit(roadmap_path: Path) -> tuple[bool, str]:
    act = active_audit_info(roadmap_path)
    if not act:
        return False, "No active audit is running."
    pid = int(act.get("pid", 0))
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
        else:
            os.killpg(os.getpgid(pid), signal.SIGTERM)
    except Exception:
        try:
            os.kill(pid, signal.SIGTERM)
        except Exception:
            pass
    ap = audit_active_path_for(roadmap_path)
    if ap.exists():
        try:
            ap.unlink()
        except OSError:
            pass
    lp = audit_log_path_for(roadmap_path)
    if lp.exists():
        try:
            with open(lp, "ab") as lf:
                lf.write(b"\n=== Audit cancelled by user ===\n")
        except OSError:
            pass
    return True, "Cancelled active audit run."


def auto_commit_and_push_roadmap(roadmap_path: Path, item_id: str) -> tuple[bool, str]:
    """Commit only ROADMAP.md (never unrelated dirty files) and push current branch to origin if configured."""
    resolved = roadmap_path.resolve()
    repo_root = resolved.parent
    if not is_git_repo(repo_root):
        return False, ""
    rel_rm = resolved.name
    committed = False
    subprocess.run(
        ["git", "-C", str(repo_root), "add", "--", rel_rm],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    has_staged = subprocess.run(
        ["git", "-C", str(repo_root), "diff", "--cached", "--quiet", "--", rel_rm],
        check=False,
    ).returncode != 0
    if has_staged:
        c_res = subprocess.run(
            ["git", "-C", str(repo_root), "commit", "-m", f"chore(roadmap): mark {item_id} done", "--", rel_rm],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=False,
        )
        if c_res.returncode != 0:
            err = (c_res.stderr or c_res.stdout or "git commit failed").strip()
            return False, f"Auto-commit failed: {err}"
        committed = True
    has_origin = subprocess.run(
        ["git", "-C", str(repo_root), "remote", "get-url", "origin"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    ).returncode == 0
    if not has_origin:
        return True, "Committed ROADMAP.md locally (no origin remote)" if committed else "No origin remote configured"
    try:
        p_res = subprocess.run(
            ["git", "-C", str(repo_root), "push", "origin", "HEAD"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=30,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return False, "Auto-push timed out after 30s"
    if p_res.returncode != 0:
        err = (p_res.stderr or p_res.stdout or "git push failed").strip()
        return False, f"Auto-push failed: {err}"
    return True, "Committed ROADMAP.md and pushed to origin" if committed else "Pushed to origin"


def finish_active(
    roadmap_path: Path,
    summary: str | None,
    sha: str | None,
    done_details: list[str] | None = None,
    item_id: str | None = None,
) -> tuple[RoadmapItem | None, RoadmapItem | None]:
    with roadmap_lock(roadmap_path):
        items = parse_roadmap(roadmap_path)
        if item_id:
            target = item_id.strip().upper()
            active = next((i for i in items if i.id.upper() == target and i.status == "in_progress"), None)
            if active is None:
                active = next((i for i in items if i.id.upper() == target and i.status != "done"), None)
        else:
            active = next((i for i in items if i.status == "in_progress"), None)
        if not active:
            return None, None
        repo_root = roadmap_path.resolve().parent
        merged_ok, merge_err = merge_and_cleanup_worktree(repo_root, active.id)
        if not merged_ok:
            raise RuntimeError(merge_err)
        resolved_sha = sha or git_short_head(repo_root)
        set_item_status(roadmap_path, active.id, "done", resolved_sha, summary, done_details)
        cfg = load_config(roadmap_path)
        if cfg.get("auto_push"):
            push_ok, push_msg = auto_commit_and_push_roadmap(roadmap_path, active.id)
            if push_msg:
                try:
                    add_ticket_comment(
                        roadmap_path,
                        active.id,
                        push_msg if push_ok else f"Warning: {push_msg}",
                        author="System",
                        role="system",
                        kind="activity",
                    )
                except Exception:
                    pass
        per_ticket_ap = active_run_path_for(roadmap_path, active.id)
        if per_ticket_ap.exists():
            try:
                per_ticket_ap.unlink()
            except OSError:
                pass
        legacy_ap = runs_dir_for(roadmap_path) / "active.json"
        if legacy_ap.exists():
            try:
                ldata = json.loads(legacy_ap.read_text(encoding="utf-8", errors="replace"))
                if not ldata.get("id") or str(ldata.get("id")).upper() == active.id.upper():
                    legacy_ap.unlink()
            except OSError:
                pass
            except Exception:
                pass
    next_started = None
    if cfg.get("auto_start"):
        next_started, _ = ensure_auto_started(roadmap_path)
    return active, next_started


def _extract_completed_date(summary: str) -> str:
    m = re.search(r"(\d{4}-\d{2}-\d{2}(?:T\d{2}:\d{2}:\d{2}Z)?)", summary)
    return m.group(1) if m else ""


def _safe_json_for_html(obj: object) -> str:
    return (
        json.dumps(obj, ensure_ascii=True)
        .replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
    )


def build_board_state(
    items: list[RoadmapItem],
    project_name: str,
    roadmap_path: Path,
    api_token: str | None = None,
) -> tuple[list[dict], dict, str]:
    hist = load_history(roadmap_path)
    run_statuses = load_run_statuses(roadmap_path)
    enriched = []
    for it in items:
        epic_id, epic_label = _epic_slug_and_label(it.section)
        comp_sum, comp_bullets, overview_details = _extract_completed_block(it.details)
        blk_reason, blk_resolve, overview_details = _extract_blocked_block(overview_details)
        row = asdict(it)
        row["epic"] = epic_id
        row["epicLabel"] = epic_label
        row["details"] = overview_details
        row["story"] = _extract_story(overview_details)
        row["completed_summary"] = comp_sum
        row["completed_details"] = comp_bullets
        row["blocked_reason"] = blk_reason
        row["blocked_resolve"] = blk_resolve
        row["branch"] = worktree_branch_for(it.id)
        row["comment_count"] = sum(1 for c in load_ticket_comments(roadmap_path, it.id) if c.get("kind") == "comment")
        row["completed_sha"] = _extract_completed_sha(comp_sum)
        row["completed_at"] = hist.get(it.id.upper()) or _extract_completed_date(comp_sum)
        row["run_status"] = run_statuses.get(it.id.upper())
        enriched.append(row)

    cfg = load_config(roadmap_path)
    installed = detect_installed_clis()
    roles = effective_roles(cfg, installed)
    active_runs = active_runs_info(roadmap_path)
    run_info = active_runs[0] if active_runs else None
    srv_url = None
    sp = server_state_path(roadmap_path)
    if sp.exists() and not sp.is_symlink():
        try:
            sd = json.loads(sp.read_text(encoding="utf-8"))
            raw_port = sd.get("port")
            if isinstance(raw_port, int) and not isinstance(raw_port, bool) and 1 <= raw_port <= 65535:
                srv_url = f"http://127.0.0.1:{raw_port}/"
        except Exception:
            pass
    now_str = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    meta = {
        "project": project_name,
        "updated_at": now_str,
        "roadmap_path": str(roadmap_path.resolve()),
        "auto_start": bool(cfg.get("auto_start", False)),
        "worktrees": bool(cfg.get("worktrees", True)),
        "plan_approval": bool(cfg.get("plan_approval", False)),
        "mockup_first": bool(cfg.get("mockup_first", True)),
        "auto_push": bool(cfg.get("auto_push", False)),
        "max_parallel": clamp_max_parallel(cfg.get("max_parallel", 1)),
        "active_run": run_info,
        "active_runs": active_runs,
        "installed_clis": installed,
        "roles": roles,
        "models": effective_models(cfg),
        "audit": effective_audit_config(cfg, installed),
        "audit_running": bool(active_audit_info(roadmap_path)),
        "server_url": srv_url,
        "api_token": api_token,
        "dep_analysis": analyze_dependencies(items),
    }
    fp_payload = json.dumps(
        {
            "items": enriched,
            "auto_start": meta["auto_start"],
            "worktrees": meta["worktrees"],
            "plan_approval": meta["plan_approval"],
            "active_run": meta["active_run"],
            "roles": meta["roles"],
            "installed_clis": meta["installed_clis"],
        },
        sort_keys=True,
        ensure_ascii=True,
    )
    fingerprint = hashlib.sha256(fp_payload.encode("utf-8")).hexdigest()[:16]
    meta["fingerprint"] = fingerprint
    return enriched, meta, now_str


def render_board_html(
    items: list[RoadmapItem],
    project_name: str,
    roadmap_path: Path,
    api_token: str | None = None,
) -> str:
    enriched, meta, now_str = build_board_state(items, project_name, roadmap_path, api_token=api_token)
    items_json = _safe_json_for_html(enriched)
    meta_json = _safe_json_for_html(meta)

    tpl_path = Path(__file__).resolve().parent / "board_template.html"
    tpl = tpl_path.read_text(encoding="utf-8")
    replacements = {
        "__PROJECT_NAME__": html.escape(project_name),
        "__UPDATED_AT__": html.escape(now_str),
        "__ITEMS_JSON__": items_json,
        "__META_JSON__": meta_json,
    }
    return re.sub(
        r"__(?:PROJECT_NAME|UPDATED_AT|ITEMS_JSON|META_JSON)__",
        lambda m: replacements[m.group(0)],
        tpl,
    )


def ensure_roadmap_gitignored(repo_root: Path) -> None:
    """Shield target repositories from accidentally staging `.roadmap/` runtime artifacts."""
    rm_dir = repo_root / ".roadmap"
    try:
        rm_dir.mkdir(parents=True, exist_ok=True)
        gi = rm_dir / ".gitignore"
        if not gi.exists() and not gi.is_symlink():
            write_text_atomic(gi, "# Generated by roadmap.py — do not commit runtime state\n*\n", allowed_root=rm_dir)
        exclude = repo_root / ".git" / "info" / "exclude"
        if exclude.exists() and exclude.is_file() and not exclude.is_symlink():
            cur = exclude.read_text(encoding="utf-8", errors="replace")
            if ".roadmap/" not in cur.splitlines():
                sep = "" if (not cur or cur.endswith("\n")) else "\n"
                with open(exclude, "a", encoding="utf-8") as fh:
                    fh.write(f"{sep}.roadmap/\n")
    except OSError:
        pass


def write_board_atomic(board_path: Path, html_str: str) -> None:
    if board_path.parent.name == ".roadmap":
        ensure_roadmap_gitignored(board_path.parent.parent)
    write_text_atomic(board_path, html_str, allowed_root=board_path.parent)


def main() -> int:
    parser = argparse.ArgumentParser(description="ROADMAP.md terminal checklist & live static Kanban generator")
    sub = parser.add_subparsers(dest="cmd")

    p_status = sub.add_parser("status", help="Print dependency-sorted terminal checklist and regenerate Kanban HTML")
    p_status.add_argument("file", nargs="?", default="ROADMAP.md")

    p_board = sub.add_parser("board", help="Regenerate Kanban HTML (optionally open in browser)")
    p_board.add_argument("file", nargs="?", default="ROADMAP.md")
    p_board.add_argument("--open", action="store_true")

    p_set = sub.add_parser("set", help="Move an item to todo|in_progress|blocked|done and update board")
    p_set.add_argument("id")
    p_set.add_argument("status", choices=["todo", "in_progress", "blocked", "done"])
    p_set.add_argument("--sha", default=None)
    p_set.add_argument("--summary", default=None, help="Short summary of what was built and verified (saved under the ticket when done)")
    p_set.add_argument("--detail", action="append", default=[], help="Detailed bullet of what was built/verified (repeatable)")
    p_set.add_argument("--reason", default=None, help="Plain-English reason why the ticket is blocked (required when status is blocked)")
    p_set.add_argument("--resolve", default=None, help="What it will take to unblock/resolve the ticket (required when status is blocked)")
    p_set.add_argument("file", nargs="?", default="ROADMAP.md")

    p_next = sub.add_parser("next", help="Auto-promote the next ready unblocked ticket in dev order to in_progress")
    p_next.add_argument("file", nargs="?", default="ROADMAP.md")

    p_fin = sub.add_parser("finish", help="Mark current in_progress ticket done (auto-detecting HEAD SHA) and auto-start next if enabled")
    p_fin.add_argument("--id", dest="id", default=None, help="Explicit ticket ID to finish (recommended when running tickets in parallel)")
    p_fin.add_argument("--summary", required=True)
    p_fin.add_argument("--detail", action="append", default=[], help="Detailed bullet of what was built/verified (repeatable)")
    p_fin.add_argument("--sha", default=None)
    p_fin.add_argument("file", nargs="?", default="ROADMAP.md")

    p_auto = sub.add_parser("auto-start", help="Toggle auto-start mode (on|off)")
    p_auto.add_argument("state", choices=["on", "off"])
    p_auto.add_argument("file", nargs="?", default="ROADMAP.md")

    p_agents = sub.add_parser("agents", help="Show or configure Planner/Builder/Tester CLI roles and worktree isolation")
    p_agents.add_argument("--planner", default=None, help="CLI for Planner stage (claude|codex|agy|none)")
    p_agents.add_argument("--builder", default=None, help="CLI for Builder stage (claude|codex|agy)")
    p_agents.add_argument("--tester", default=None, help="CLI for Tester stage (claude|codex|agy|none)")
    p_agents.add_argument("--planner-model", dest="planner_model", default=None, help="Model ID for Planner stage (or 'default')")
    p_agents.add_argument("--builder-model", dest="builder_model", default=None, help="Model ID for Builder stage (or 'default')")
    p_agents.add_argument("--tester-model", dest="tester_model", default=None, help="Model ID for Tester stage (or 'default')")
    p_agents.add_argument("--worktrees", choices=["on", "off"], default=None, help="Isolate each ticket in its own git worktree (default: on)")
    p_agents.add_argument("--plan-approval", dest="plan_approval", choices=["on", "off"], default=None, help="Require human approval of the Planner output before Builder starts (default: off)")
    p_agents.add_argument("--mockup-first", dest="mockup_first", choices=["on", "off"], default=None, help="Pause [UI: HTML Mockup First] tickets for mockup approval before building production UI (default: on)")
    p_agents.add_argument("--auto-push", dest="auto_push", choices=["on", "off"], default=None, help="Auto-commit ROADMAP.md and push to origin after finishing a ticket (default: off)")
    p_agents.add_argument("--timeout", type=int, default=None, help="Per-stage timeout in seconds (0 disables, default: 1800)")
    p_agents.add_argument("--max-parallel", type=int, default=None, help="Max concurrent ticket worktree pipelines (default: 1)")
    p_agents.add_argument("file", nargs="?", default="ROADMAP.md")

    p_run = sub.add_parser("_run-ticket", help=argparse.SUPPRESS)
    p_run.add_argument("id")
    p_run.add_argument("file", nargs="?", default="ROADMAP.md")
    p_run.add_argument("--skip-planner", action="store_true", help=argparse.SUPPRESS)

    p_run_audit = sub.add_parser("_run-audit", help=argparse.SUPPRESS)
    p_run_audit.add_argument("file", nargs="?", default="ROADMAP.md")
    p_run_audit.add_argument("--cli", default=None)
    p_run_audit.add_argument("--model", default=None)
    p_run_audit.add_argument("--scope", default="bugs,refactor")
    p_run_audit.add_argument("--depth", default="quick")
    p_run_audit.add_argument("--focus", default="")

    p_serve = sub.add_parser("serve", help="Run lightweight local HTTP bridge so the UI Auto-Start toggle writes to disk")
    p_serve.add_argument("file", nargs="?", default="ROADMAP.md")
    p_serve.add_argument("--port", type=int, default=47950)
    p_serve.add_argument("--open", action="store_true")

    p_cancel = sub.add_parser("cancel", help="Terminate the currently running agent pipeline")
    p_cancel.add_argument("file", nargs="?", default="ROADMAP.md")
    p_cancel.add_argument("--id", default=None, help="Only cancel if this ticket ID is active")

    p_stop = sub.add_parser("stop-server", help="Stop the detached local board HTTP server")
    p_stop.add_argument("file", nargs="?", default="ROADMAP.md")

    p_prune = sub.add_parser("prune-worktrees", help="Remove orphaned/completed ticket git worktrees")
    p_prune.add_argument("file", nargs="?", default="ROADMAP.md")
    p_prune.add_argument("--force", action="store_true", help="Also remove dirty or in-progress worktrees")

    args = parser.parse_args()
    cmd = args.cmd or "status"
    roadmap_path = Path(getattr(args, "file", "ROADMAP.md"))
    if not roadmap_path.exists():
        print(f"ROADMAP.md not found at {roadmap_path.resolve()}", file=sys.stderr)
        return 1

    if cmd == "set":
        try:
            updated = set_item_status(
                roadmap_path,
                args.id,
                args.status,
                args.sha,
                getattr(args, "summary", None),
                getattr(args, "detail", []),
                blocked_reason=getattr(args, "reason", None),
                blocked_resolve=getattr(args, "resolve", None),
            )
        except RuntimeError as exc:
            print(f"Cannot update ticket: {exc}", file=sys.stderr)
            return 1
        if not updated:
            print(f"Item '{args.id}' not found in {roadmap_path}", file=sys.stderr)
            return 2
        if args.status == "done" and load_config(roadmap_path).get("auto_start"):
            start_next_ready(roadmap_path, spawn=True)
    elif cmd == "next":
        started, run_info = start_next_ready(roadmap_path, spawn=load_config(roadmap_path).get("auto_start", False))
        if not started:
            print("No ready unblocked tickets remaining.", file=sys.stderr)
        elif run_info:
            print(f"Spawned {run_info['agent']} (PID {run_info['pid']}) for {started.id}")
    elif cmd == "finish":
        try:
            done_item, nxt = finish_active(
                roadmap_path,
                args.summary,
                args.sha,
                getattr(args, "detail", []),
                item_id=getattr(args, "id", None),
            )
        except RuntimeError as exc:
            print(f"Cannot finish ticket: {exc}", file=sys.stderr)
            return 1
        if not done_item:
            print("No ticket is currently in_progress.", file=sys.stderr)
            return 2
        if nxt:
            print(f"Auto-started next ready ticket: {nxt.id} — {nxt.title}")
    elif cmd == "auto-start":
        enabled = args.state == "on"
        save_config(roadmap_path, {"auto_start": enabled})
        if enabled:
            started, run_info = ensure_auto_started(roadmap_path)
            if started and run_info:
                print(f"Auto-Start ON: spawned {run_info['stage']}:{run_info['agent']} (PID {run_info['pid']}) for {started.id}")
    elif cmd == "agents":
        installed = detect_installed_clis()
        cfg = load_config(roadmap_path)
        roles = effective_roles(cfg, installed)
        changed = False
        for role in ("planner", "builder", "tester"):
            val = getattr(args, role, None)
            if val is not None:
                v = val.strip().lower()
                allowed = allowed_clis_for_role(role, installed)
                if v not in allowed:
                    print(f"Invalid {role} CLI '{val}'. Available: {', '.join(sorted(allowed))}", file=sys.stderr)
                    return 2
                roles[role] = v
                changed = True
        if changed:
            save_config(roadmap_path, {"roles": roles})
        models_cfg = effective_models(cfg)
        models_changed = False
        for role in ("planner", "builder", "tester"):
            mval = getattr(args, f"{role}_model", None)
            if mval is not None:
                models_cfg[role] = _sanitize_model_id(mval)
                models_changed = True
        if models_changed:
            save_config(roadmap_path, {"models": models_cfg})
        if getattr(args, "worktrees", None) is not None:
            save_config(roadmap_path, {"worktrees": args.worktrees == "on"})
        if getattr(args, "plan_approval", None) is not None:
            save_config(roadmap_path, {"plan_approval": args.plan_approval == "on"})
        if getattr(args, "mockup_first", None) is not None:
            save_config(roadmap_path, {"mockup_first": args.mockup_first == "on"})
        if getattr(args, "auto_push", None) is not None:
            save_config(roadmap_path, {"auto_push": args.auto_push == "on"})
        if getattr(args, "timeout", None) is not None:
            save_config(roadmap_path, {"stage_timeout_sec": max(0, int(args.timeout))})
        if getattr(args, "max_parallel", None) is not None:
            save_config(roadmap_path, {"max_parallel": clamp_max_parallel(args.max_parallel)})
        saved_cfg = load_config(roadmap_path)
        wt_on = saved_cfg.get("worktrees", True)
        pa_on = saved_cfg.get("plan_approval", False)
        t_sec = int(saved_cfg.get("stage_timeout_sec", 1800) or 0)
        mp = clamp_max_parallel(saved_cfg.get("max_parallel", 1))
        print(f"Detected CLIs: {', '.join(installed) if installed else '(none)'}")
        print(f"Roles: planner={roles['planner']}  builder={roles['builder']}  tester={roles['tester']}  worktrees={'on' if wt_on else 'off'}  plan_approval={'on' if pa_on else 'off'}  timeout={t_sec}s  max_parallel={mp}")
    elif cmd == "_run-ticket":
        return run_ticket_pipeline(roadmap_path, args.id, skip_planner=bool(getattr(args, "skip_planner", False)))
    elif cmd == "_run-audit":
        sc = [s.strip().lower() for s in str(getattr(args, "scope", "bugs,refactor")).split(",") if s.strip()]
        return run_audit_task(
            roadmap_path,
            cli=getattr(args, "cli", None),
            model=getattr(args, "model", None),
            scope=sc,
            depth=getattr(args, "depth", "quick"),
            focus=getattr(args, "focus", ""),
        )
    elif cmd == "serve":
        return serve_board(roadmap_path, args.port, args.open)
    elif cmd == "cancel":
        ok, msg = cancel_active_run(roadmap_path, getattr(args, "id", None))
        print(msg, file=sys.stdout if ok else sys.stderr)
        return 0 if ok else 1
    elif cmd == "stop-server":
        ok, msg = stop_server(roadmap_path)
        print(msg, file=sys.stdout if ok else sys.stderr)
        return 0 if ok else 1
    elif cmd == "prune-worktrees":
        pruned = prune_orphan_worktrees(roadmap_path, force=getattr(args, "force", False))
        print(f"Pruned {len(pruned)} worktree(s): {', '.join(pruned)}" if pruned else "No orphan worktrees to prune.")
        return 0

    items = parse_roadmap(roadmap_path)
    repo_root = roadmap_path.resolve().parent
    board_path = repo_root / ".roadmap" / "board.html"
    write_board_atomic(board_path, render_board_html(items, repo_root.name, roadmap_path))
    board_url = ensure_server_running(roadmap_path)

    print(render_terminal(items, roadmap_path, board_url))

    if cmd == "board" and getattr(args, "open", False):
        open_uri(board_url, board_path if board_url.startswith("file://") else None)
    return 0


def open_uri(uri: str, local_path: Path | None = None) -> None:
    if sys.platform.startswith("win"):
        target = str(local_path.resolve()) if local_path is not None else uri
        os.startfile(target)  # type: ignore[attr-defined]
    elif sys.platform.startswith("linux") and shutil.which("setsid"):
        subprocess.run(
            ["setsid", "-f", "xdg-open", uri],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
    else:
        opener = "open" if sys.platform == "darwin" else "xdg-open"
        proc = subprocess.Popen(
            [opener, uri],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            **_detached_popen_kwargs(),
        )
        threading.Thread(target=proc.wait, daemon=True).start()


def serve_board(roadmap_path: Path, port: int, should_open: bool) -> int:
    repo_root = roadmap_path.resolve().parent
    board_path = repo_root / ".roadmap" / "board.html"
    session_token = secrets.token_urlsafe(32)
    allowed_origins = {f"http://127.0.0.1:{port}", f"http://localhost:{port}"}
    allowed_hosts = {f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}"}
    stop_event = threading.Event()
    restart_requested = threading.Event()

    last_written_fp: list[str | None] = [None]

    def regenerate(*, include_token: bool = False, force_write: bool = False) -> str:
        items = parse_roadmap(roadmap_path)
        enriched, meta, now_str = build_board_state(items, repo_root.name, roadmap_path, api_token=None)
        fp = meta.get("fingerprint")
        if force_write or fp != last_written_fp[0] or not board_path.exists():
            static_html = render_board_html(items, repo_root.name, roadmap_path, api_token=None)
            write_board_atomic(board_path, static_html)
            last_written_fp[0] = fp
            if not include_token:
                return static_html
        if include_token:
            return render_board_html(items, repo_root.name, roadmap_path, api_token=session_token)
        return board_path.read_text(encoding="utf-8")

    auto_start_lock = threading.Lock()

    def maybe_auto_start() -> None:
        if not auto_start_lock.acquire(blocking=False):
            return
        try:
            ensure_auto_started(roadmap_path)
        finally:
            auto_start_lock.release()

    maybe_auto_start()
    regenerate(force_write=True)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: object) -> None:
            return

        def _send_json(self, status: int, data: object) -> None:
            payload = json.dumps(data, ensure_ascii=True).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(payload)

        def _read_json_body(self, max_bytes: int = 4096, *, allow_empty: bool = False) -> tuple[dict | None, bool]:
            try:
                length = max(0, min(int(self.headers.get("Content-Length", "0")), max_bytes))
            except ValueError:
                length = 0
            raw = self.rfile.read(length)
            if not raw and allow_empty:
                return {}, True
            try:
                parsed = json.loads(raw)
                if not isinstance(parsed, dict):
                    return None, False
                return parsed, True
            except Exception:
                return None, False

        def _validate_host(self) -> bool:
            host = (self.headers.get("Host") or "").strip().lower()
            if host not in allowed_hosts:
                self._send_json(403, {"ok": False, "error": "Forbidden Host header"})
                return False
            return True

        def _validate_post_request(self) -> bool:
            ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
            if ctype != "application/json":
                self._send_json(415, {"ok": False, "code": "unsupported_media_type", "error": "Content-Type must be application/json"})
                return False
            origin = (self.headers.get("Origin") or "").strip()
            if origin and origin not in allowed_origins:
                self._send_json(403, {"ok": False, "code": "forbidden_origin", "error": f"Forbidden origin ({origin})"})
                return False
            sfs = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
            if sfs and sfs not in ("same-origin", "none"):
                self._send_json(403, {"ok": False, "code": "cross_site", "error": f"Forbidden cross-site request ({sfs})"})
                return False
            token = self.headers.get("X-Roadmap-Token") or ""
            if not token or not hmac.compare_digest(token, session_token):
                self._send_json(403, {"ok": False, "code": "invalid_token", "error": "Session token expired (server was already restarted) — reload the page (F5)."})
                return False
            return True

        def do_GET(self) -> None:
            if not self._validate_host():
                return
            path = self.path.split("?")[0]
            if path == "/health":
                self._send_json(200, {"ok": True, "roadmap": str(roadmap_path.resolve()), "pid": os.getpid()})
            elif path == "/api/state":
                maybe_auto_start()
                items = parse_roadmap(roadmap_path)
                enriched, meta, _ = build_board_state(items, repo_root.name, roadmap_path, api_token=None)
                meta.pop("api_token", None)
                self._send_json(200, {"items": enriched, "meta": meta, "fingerprint": meta.get("fingerprint")})
            elif path == "/api/models":
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                force = qs.get("refresh", ["0"])[0] in ("1", "true", "yes")
                self._send_json(200, discover_all_models(detect_installed_clis(), force_refresh=force))
            elif path == "/api/audit/latest":
                latest = parse_latest_audit(roadmap_path)
                latest["active"] = active_audit_info(roadmap_path)
                self._send_json(200, latest)
            elif path == "/api/audit/html":
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                download = qs.get("download", ["0"])[0] in ("1", "true", "yes")
                latest_md = latest_audit_md_path(roadmap_path)
                audits_dir = repo_root / "docs" / "audits"
                if latest_md:
                    hp = latest_md.with_suffix(".html")
                    if not hp.exists() and not hp.is_symlink() and _is_safe_contained_path(hp, audits_dir):
                        renderer = _audit_renderer_path()
                        if renderer.exists():
                            try:
                                subprocess.run(
                                    [sys.executable, str(renderer), str(latest_md)],
                                    cwd=str(repo_root),
                                    stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL,
                                    timeout=20,
                                    check=False,
                                )
                            except Exception:
                                pass
                    if hp.exists() and not hp.is_symlink() and _is_safe_contained_path(hp, audits_dir):
                        body = hp.read_bytes()
                        self.send_response(200)
                        self.send_header("Content-Type", "text/html; charset=utf-8")
                        self.send_header("Content-Length", str(len(body)))
                        if download:
                            safe_name = re.sub(r"[^A-Za-z0-9._-]+", "-", hp.name) or "audit-report.html"
                            self.send_header("Content-Disposition", f'attachment; filename="{safe_name}"')
                        self.send_header("X-Content-Type-Options", "nosniff")
                        self.send_header("Cache-Control", "no-store")
                        self.end_headers()
                        self.wfile.write(body)
                        return
                self.send_response(404)
                self.end_headers()
            elif path == "/api/audit/stream":
                rdir = runs_dir_for(roadmap_path)
                lp = audit_log_path_for(roadmap_path)
                if not _is_safe_contained_path(lp, rdir):
                    self.send_response(403)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                self.end_headers()
                self.close_connection = True

                def send_audit_sse(event: str, data: object) -> bool:
                    msg = f"event: {event}\ndata: {json.dumps(data, ensure_ascii=True)}\n\n".encode("utf-8")
                    try:
                        self.wfile.write(msg)
                        self.wfile.flush()
                        return True
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        return False

                offset = 0
                mid_file_seek = False
                if lp.exists():
                    size = lp.stat().st_size
                    if size > 65536:
                        offset = size - 65536
                        mid_file_seek = True
                last_key = None
                idle_ticks = 0
                while not stop_event.is_set():
                    act = active_audit_info(roadmap_path)
                    running_here = bool(act)
                    key = (running_here, act.get("pid") if act else None)
                    if key != last_key:
                        if not send_audit_sse("status", {"running": running_here, "active": act}):
                            break
                        last_key = key
                    if lp.exists():
                        size = lp.stat().st_size
                        if size < offset:
                            offset = 0
                            mid_file_seek = False
                        if size > offset:
                            with open(lp, "rb") as fh:
                                fh.seek(offset)
                                chunk = fh.read(size - offset)
                            if mid_file_seek and b"\n" in chunk:
                                chunk = chunk.split(b"\n", 1)[1]
                            mid_file_seek = False
                            offset = size
                            batch = chunk.decode("utf-8", errors="replace").splitlines()
                            if len(batch) > 600:
                                batch = [f"... ({len(batch) - 600} earlier lines omitted) ..."] + batch[-600:]
                            if batch:
                                if not send_audit_sse("batch", {"lines": batch}):
                                    return
                            idle_ticks = 0
                            continue
                    if not running_here and idle_ticks >= 4:
                        send_audit_sse("done", {"running": False})
                        break
                    idle_ticks += 1
                    time.sleep(0.25)
                return
            elif path.startswith("/api/ticket/") and path.endswith("/comments"):
                tid = Path(urllib.parse.unquote(path[len("/api/ticket/"):-len("/comments")].strip("/"))).name
                if not re.fullmatch(r"[A-Za-z0-9_-]+", tid):
                    self._send_json(400, {"ok": False, "error": "Invalid ticket ID"})
                    return
                self._send_json(200, {"ok": True, "id": tid, "comments": load_ticket_comments(roadmap_path, tid)})
            elif path.startswith("/api/ticket/") and path.endswith("/plan"):
                tid = Path(urllib.parse.unquote(path[len("/api/ticket/"):-len("/plan")].strip("/"))).name
                if not re.fullmatch(r"[A-Za-z0-9_-]+", tid):
                    self._send_json(400, {"ok": False, "error": "Invalid ticket ID"})
                    return
                pp = plan_path_for(roadmap_path, tid)
                txt = pp.read_text(encoding="utf-8", errors="replace")[:65536] if (_is_safe_contained_path(pp, pp.parent) and pp.exists()) else ""
                self._send_json(200, {"ok": True, "id": tid, "exists": bool(txt), "plan": txt})
            elif path.startswith("/api/ticket/") and path.endswith("/diff"):
                tid = Path(urllib.parse.unquote(path[len("/api/ticket/"):-len("/diff")].strip("/"))).name
                if not re.fullmatch(r"[A-Za-z0-9_-]+", tid):
                    self._send_json(400, {"ok": False, "error": "Invalid ticket ID"})
                    return
                diff_txt = ""
                source = "none"
                if is_git_repo(repo_root):
                    wt = worktree_path_for(repo_root, tid)
                    if wt.exists() and not wt.is_symlink():
                        source = f"worktree:{worktree_branch_for(tid)}"
                        st = subprocess.run(["git", "-C", str(wt), "diff", "--stat", "HEAD"], capture_output=True, text=True, check=False)
                        log_diff = subprocess.run(["git", "-C", str(repo_root), "diff", "--stat", f"HEAD...{worktree_branch_for(tid)}"], capture_output=True, text=True, check=False)
                        parts = [p.strip() for p in (log_diff.stdout, st.stdout) if p and p.strip()]
                        diff_txt = "\n\n".join(parts)[:32768]
                    else:
                        items = parse_roadmap(roadmap_path)
                        match = next((i for i in items if i.id.upper() == tid.upper()), None)
                        if match:
                            comp_sum, _, _ = _extract_completed_block(match.details)
                            sha = _extract_completed_sha(comp_sum)
                            if sha and re.fullmatch(r"[0-9a-fA-F]{6,40}", sha):
                                source = f"commit:{sha}"
                                sh = subprocess.run(["git", "-C", str(repo_root), "show", "--stat", "--oneline", sha], capture_output=True, text=True, check=False)
                                diff_txt = (sh.stdout or "").strip()[:32768]
                self._send_json(200, {"ok": True, "id": tid, "source": source, "diff": diff_txt})
            elif path.startswith("/api/mockup/"):
                rest = path.split("/api/mockup/", 1)[1].strip("/")
                parts = rest.split("/", 1)
                if len(parts) == 2:
                    item_seg = urllib.parse.unquote(parts[0])
                    file_seg = urllib.parse.unquote(parts[1])
                    mp = resolve_ticket_mockup(repo_root, item_seg, file_seg)
                    if mp:
                        body = mp.read_bytes()
                        self.send_response(200)
                        self.send_header("Content-Type", "text/html; charset=utf-8")
                        self.send_header(
                            "Content-Security-Policy",
                            "sandbox; default-src 'none'; style-src 'unsafe-inline'; img-src data:; font-src data:;",
                        )
                        self.send_header("X-Content-Type-Options", "nosniff")
                        self.send_header("Cache-Control", "no-store")
                        self.end_headers()
                        self.wfile.write(body)
                        return
                self.send_response(404)
                self.end_headers()
            elif path.startswith("/api/run-stream/"):
                tid = Path(urllib.parse.unquote(path.split("/api/run-stream/", 1)[1].strip())).name
                rdir = runs_dir_for(roadmap_path)
                lp = rdir / f"{tid}.log"
                if not _is_safe_contained_path(lp, rdir):
                    self.send_response(403)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                self.end_headers()
                self.close_connection = True

                def send_sse(event: str, data: object) -> bool:
                    msg = f"event: {event}\ndata: {json.dumps(data, ensure_ascii=True)}\n\n".encode("utf-8")
                    try:
                        self.wfile.write(msg)
                        self.wfile.flush()
                        return True
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        return False

                offset = 0
                mid_file_seek = False
                if lp.exists():
                    size = lp.stat().st_size
                    # Tail last 64KB on initial connect so huge logs open instantly
                    if size > 65536:
                        offset = size - 65536
                        mid_file_seek = True
                last_status_key = None
                idle_ticks = 0
                while not stop_event.is_set():
                    act = active_run_info(roadmap_path, item_id=tid)
                    running_here = bool(act and act.get("id", "").upper() == tid.upper())
                    status_key = (running_here, act.get("stage") if running_here else None, act.get("agent") if running_here else None, act.get("pid") if running_here else None)
                    if status_key != last_status_key:
                        if not send_sse("status", {
                            "running": running_here,
                            "active": act if running_here else None,
                            "mockups": find_ticket_mockups(repo_root, tid),
                        }):
                            break
                        last_status_key = status_key

                    if lp.exists():
                        size = lp.stat().st_size
                        if size < offset:
                            offset = 0
                            mid_file_seek = False
                        if size > offset:
                            with open(lp, "rb") as fh:
                                fh.seek(offset)
                                chunk = fh.read(size - offset)
                            if mid_file_seek and b"\n" in chunk:
                                chunk = chunk.split(b"\n", 1)[1]
                            mid_file_seek = False
                            offset = size
                            batch = chunk.decode("utf-8", errors="replace").splitlines()
                            if len(batch) > 600:
                                batch = [f"... ({len(batch) - 600} earlier lines omitted) ..."] + batch[-600:]
                            if batch:
                                if not send_sse("batch", {"lines": batch}):
                                    return
                            idle_ticks = 0
                            continue

                    if not running_here and idle_ticks >= 4:
                        send_sse("done", {"running": False})
                        break
                    idle_ticks += 1
                    if idle_ticks % 20 == 0:
                        if not send_sse("ping", {"t": int(time.time())}):
                            break
                    stop_event.wait(0.25)
            elif path in ("/", "/board.html"):
                body = regenerate(include_token=True).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_response(404)
                self.end_headers()

        def do_POST(self) -> None:
            if not self._validate_host():
                return
            if not self._validate_post_request():
                return
            path = self.path.split("?", 1)[0]
            if path == "/api/auto-start":
                payload, ok = self._read_json_body(4096)
                if not ok or payload is None or "enabled" not in payload:
                    self._send_json(400, {"ok": False, "error": "Invalid JSON body; expected {\"enabled\": bool}"})
                    return
                enabled = bool(payload["enabled"])
                save_config(roadmap_path, {"auto_start": enabled})
                started, run_info = ensure_auto_started(roadmap_path) if enabled else (None, None)
                regenerate()
                self._send_json(200, {
                    "auto_start": enabled,
                    "started": started.id if started else None,
                    "agent": run_info["agent"] if run_info else None,
                    "pid": run_info["pid"] if run_info else None,
                })
            elif path == "/api/agents":
                incoming, _ = self._read_json_body(4096, allow_empty=True)
                incoming = incoming or {}
                installed = detect_installed_clis()
                cfg = load_config(roadmap_path)
                roles = effective_roles(cfg, installed)
                for role in ("planner", "builder", "tester"):
                    val = str(incoming.get(role, "")).strip().lower()
                    if val in allowed_clis_for_role(role, installed):
                        roles[role] = val
                models_cfg = effective_models(cfg)
                if isinstance(incoming.get("models"), dict):
                    for role in ("planner", "builder", "tester"):
                        if role in incoming["models"]:
                            models_cfg[role] = _sanitize_model_id(incoming["models"].get(role, ""))
                updates: dict[str, object] = {"roles": roles, "models": models_cfg}
                if "worktrees" in incoming:
                    updates["worktrees"] = bool(incoming.get("worktrees"))
                if "plan_approval" in incoming:
                    updates["plan_approval"] = bool(incoming.get("plan_approval"))
                if "mockup_first" in incoming:
                    updates["mockup_first"] = bool(incoming.get("mockup_first"))
                if "auto_push" in incoming:
                    updates["auto_push"] = bool(incoming.get("auto_push"))
                if "max_parallel" in incoming:
                    updates["max_parallel"] = clamp_max_parallel(incoming.get("max_parallel"))
                if isinstance(incoming.get("audit"), dict):
                    ac = effective_audit_config(cfg, installed)
                    ain = incoming["audit"]
                    if "cli" in ain and str(ain["cli"]).strip().lower() in installed:
                        ac["cli"] = str(ain["cli"]).strip().lower()
                    if "model" in ain:
                        ac["model"] = _sanitize_model_id(ain["model"])
                    if isinstance(ain.get("scope"), list):
                        sc = [s for s in (str(x).strip().lower() for x in ain["scope"]) if s in ("bugs", "refactor", "features")]
                        if sc:
                            ac["scope"] = sc
                    if str(ain.get("depth", "")).strip().lower() in ("quick", "deep"):
                        ac["depth"] = str(ain["depth"]).strip().lower()
                    updates["audit"] = ac
                saved = save_config(roadmap_path, updates)
                if saved.get("auto_start", False):
                    ensure_auto_started(roadmap_path)
                regenerate()
                self._send_json(200, {
                    "roles": roles,
                    "models": effective_models(saved),
                    "audit": effective_audit_config(saved, installed),
                    "worktrees": bool(saved.get("worktrees", True)),
                    "max_parallel": clamp_max_parallel(saved.get("max_parallel", 1)),
                    "plan_approval": bool(saved.get("plan_approval", False)),
                    "mockup_first": bool(saved.get("mockup_first", True)),
                    "auto_push": bool(saved.get("auto_push", False)),
                    "installed_clis": installed,
                })
            elif path == "/api/audit/run":
                incoming, _ = self._read_json_body(4096, allow_empty=True)
                incoming = incoming or {}
                raw_scope = incoming.get("scope")
                scope = [s for s in (str(x).strip().lower() for x in raw_scope) if s in ("bugs", "refactor", "features")] if isinstance(raw_scope, list) else None
                run_info = spawn_audit_task(
                    roadmap_path,
                    cli=str(incoming.get("cli", "")).strip().lower() or None,
                    model=incoming.get("model"),
                    scope=scope,
                    depth=str(incoming.get("depth", "")).strip().lower() or None,
                    focus=str(incoming.get("focus", "")).strip(),
                )
                if not run_info:
                    self._send_json(400, {"ok": False, "error": "No supported coding CLI available for audit."})
                    return
                self._send_json(200, {"ok": True, "active": run_info})
            elif path == "/api/audit/cancel":
                ok, msg = cancel_active_audit(roadmap_path)
                self._send_json(200 if ok else 400, {"ok": ok, "message": msg})
            elif path == "/api/audit/import":
                incoming, ok = self._read_json_body(16384)
                if not ok or not incoming or not isinstance(incoming.get("nums"), list):
                    self._send_json(400, {"ok": False, "error": "Invalid nums list"})
                    return
                nums = [int(n) for n in incoming["nums"] if str(n).isdigit()]
                added = import_audit_findings_to_roadmap(roadmap_path, nums)
                if not added:
                    self._send_json(400, {"ok": False, "error": "No matching audit findings to import."})
                    return
                regenerate()
                self._send_json(200, {"ok": True, "added": added, "count": len(added)})
            elif path.startswith("/api/ticket/") and path.endswith("/comments"):
                tid = Path(urllib.parse.unquote(path[len("/api/ticket/"):-len("/comments")].strip("/"))).name
                if not re.fullmatch(r"[A-Za-z0-9_-]+", tid):
                    self._send_json(400, {"ok": False, "error": "Invalid ticket ID"})
                    return
                incoming, ok = self._read_json_body(16384)
                if not ok or not incoming:
                    self._send_json(400, {"ok": False, "error": "Invalid JSON body"})
                    return
                body_txt = str(incoming.get("body", "")).strip()
                author = str(incoming.get("author", "Owner")).strip() or "Owner"
                if not body_txt:
                    self._send_json(400, {"ok": False, "error": "Comment cannot be empty"})
                    return
                entry = add_ticket_comment(roadmap_path, tid, body_txt, author=author, role="owner", kind="comment")
                regenerate()
                self._send_json(200, {"ok": True, "id": tid, "comment": entry, "comments": load_ticket_comments(roadmap_path, tid)})
            elif path.startswith("/api/ticket/") and path.endswith("/resume"):
                tid = Path(urllib.parse.unquote(path[len("/api/ticket/"):-len("/resume")].strip("/"))).name
                incoming, _ = self._read_json_body(16384, allow_empty=True)
                incoming = incoming or {}
                action = "approve" if str(incoming.get("action", "")).lower() == "approve" else "feedback"
                msg = str(incoming.get("message", ""))
                run_info = resume_ticket(roadmap_path, tid, action, msg)
                regenerate()
                if not run_info:
                    self._send_json(400, {"ok": False, "error": "Could not resume ticket"})
                    return
                self._send_json(200, {
                    "ok": True,
                    "id": tid,
                    "stage": run_info.get("stage"),
                    "agent": run_info.get("agent"),
                })
            elif path.startswith("/api/ticket/") and path.endswith("/status"):
                tid = Path(urllib.parse.unquote(path[len("/api/ticket/"):-len("/status")].strip("/"))).name
                incoming, ok = self._read_json_body(2048)
                if not ok or not incoming:
                    self._send_json(400, {"ok": False, "error": "Invalid JSON body"})
                    return
                new_status = str(incoming.get("status", "")).strip().lower()
                if new_status not in ("todo", "in_progress", "blocked", "done"):
                    self._send_json(400, {"ok": False, "error": "Invalid status"})
                    return
                summary = str(incoming.get("summary", "")).strip() or None
                reason = str(incoming.get("reason", "")).strip() or None
                resolve = str(incoming.get("resolve", "")).strip() or None
                items_now = parse_roadmap(roadmap_path)
                match_it = next((i for i in items_now if i.id.lower() == tid.lower()), None)
                if not match_it:
                    self._send_json(404, {"ok": False, "error": f"Ticket '{tid}' not found"})
                    return
                merged_branch = ""
                resolved_sha = None
                with roadmap_lock(roadmap_path):
                    if new_status == "done":
                        branch_name = worktree_branch_for(match_it.id)
                        had_branch = is_git_repo(repo_root) and (
                            worktree_path_for(repo_root, match_it.id).exists()
                            or subprocess.run(
                                ["git", "-C", str(repo_root), "show-ref", "--verify", "--quiet", f"refs/heads/{branch_name}"],
                                check=False,
                            ).returncode == 0
                        )
                        if had_branch:
                            merged_ok, merge_err = merge_and_cleanup_worktree(repo_root, match_it.id)
                            if not merged_ok:
                                self._send_json(409, {"ok": False, "error": merge_err})
                                return
                            merged_branch = branch_name
                        resolved_sha = git_short_head(repo_root) if is_git_repo(repo_root) else None
                    try:
                        updated = set_item_status(
                            roadmap_path,
                            match_it.id,
                            new_status,
                            resolved_sha,
                            summary,
                            blocked_reason=reason,
                            blocked_resolve=resolve,
                        )
                    except RuntimeError as exc:
                        code = 400 if new_status == "blocked" else 409
                        self._send_json(code, {"ok": False, "error": str(exc)})
                        return
                if not updated:
                    self._send_json(404, {"ok": False, "error": f"Ticket '{tid}' not found"})
                    return
                try:
                    if new_status == "blocked":
                        act_msg = f"Moved to Blocked — Why: {reason} · To resolve: {resolve}"
                    elif new_status == "done" and merged_branch:
                        act_msg = f"Merged {merged_branch} and marked Done"
                    else:
                        act_msg = f"Moved status to {new_status.replace('_', ' ').title()}"
                    add_ticket_comment(roadmap_path, match_it.id, act_msg, author="System", role="system", kind="activity")
                except Exception:
                    pass
                push_msg = ""
                if new_status == "done" and load_config(roadmap_path).get("auto_push"):
                    push_ok, push_msg = auto_commit_and_push_roadmap(roadmap_path, match_it.id)
                    if push_msg:
                        try:
                            add_ticket_comment(
                                roadmap_path,
                                match_it.id,
                                push_msg if push_ok else f"Warning: {push_msg}",
                                author="System",
                                role="system",
                                kind="activity",
                            )
                        except Exception:
                            pass
                regenerate()
                self._send_json(200, {"ok": True, "id": match_it.id, "status": new_status, "merged_branch": merged_branch, "push_message": push_msg})
            elif path.startswith("/api/ticket/") and path.endswith("/start"):
                tid = Path(urllib.parse.unquote(path[len("/api/ticket/"):-len("/start")].strip("/"))).name
                incoming, _ = self._read_json_body(2048, allow_empty=True)
                incoming = incoming or {}
                items = parse_roadmap(roadmap_path)
                item = next((i for i in items if i.id.upper() == tid.upper()), None)
                if not item:
                    self._send_json(404, {"ok": False, "error": f"Ticket '{tid}' not found"})
                    return
                was_blocked = item.status == "blocked"
                skip_planner = was_blocked or bool(incoming.get("skip_planner", False))
                if item.status != "in_progress":
                    set_item_status(roadmap_path, item.id, "in_progress", None, None)
                if was_blocked:
                    try:
                        add_ticket_comment(
                            roadmap_path,
                            item.id,
                            "Resumed from Blocked → In Progress (skipping Planner)",
                            author="System",
                            role="system",
                            kind="activity",
                        )
                    except Exception:
                        pass
                run_info = spawn_agent_for_ticket(roadmap_path, item, append_log=was_blocked, skip_planner=skip_planner)
                regenerate()
                self._send_json(200, {
                    "ok": True,
                    "id": item.id,
                    "started": bool(run_info),
                    "stage": run_info.get("stage") if run_info else None,
                    "agent": run_info.get("agent") if run_info else None,
                    "skipped_planner": skip_planner,
                })
            elif path == "/api/cancel":
                incoming, _ = self._read_json_body(1024, allow_empty=True)
                tid = str((incoming or {}).get("id", "")).strip() or None
                ok, msg = cancel_active_run(roadmap_path, tid)
                regenerate()
                self._send_json(200 if ok else 400, {"ok": ok, "message": msg})
            elif path == "/api/shutdown":
                self._send_json(200, {"ok": True, "message": "Shutting down board server"})
                stop_event.set()
                threading.Thread(target=server.shutdown, daemon=True).start()
            elif path == "/api/restart":
                self._send_json(200, {"ok": True, "message": "Restarting board server", "port": port})
                restart_requested.set()
                stop_event.set()
                threading.Thread(target=server.shutdown, daemon=True).start()
            else:
                self.send_response(404)
                self.end_headers()

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.daemon_threads = True
    sp = server_state_path(roadmap_path)
    write_text_atomic(
        sp,
        json.dumps({"pid": os.getpid(), "port": port, "roadmap": str(roadmap_path.resolve())}) + "\n",
        allowed_root=sp.parent,
    )
    url = f"http://127.0.0.1:{port}/"
    print(f"Serving live Roadmap Kanban at {url} (Ctrl+C to stop)")
    if should_open:
        open_uri(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop_event.set()
        server.server_close()
        if sp.exists() and not sp.is_symlink():
            try:
                cur = json.loads(sp.read_text(encoding="utf-8"))
                if int(cur.get("pid", 0)) == os.getpid():
                    sp.unlink()
            except Exception:
                pass
        if restart_requested.is_set():
            cmd = [
                sys.executable,
                "-B",
                str(Path(__file__).resolve()),
                "serve",
                "--port",
                str(port),
                str(roadmap_path.resolve()),
            ]
            subprocess.Popen(
                cmd,
                cwd=str(repo_root),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                **_detached_popen_kwargs(),
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
