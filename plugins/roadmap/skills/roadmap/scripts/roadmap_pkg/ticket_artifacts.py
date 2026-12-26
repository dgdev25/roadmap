"""Per-ticket run statuses, comments, mockups, and human approval artifact persistence (stdlib only)."""

from __future__ import annotations

import datetime
import json
import re
import time
from pathlib import Path

from .git_ops import worktree_path_for
from .parser import RoadmapItem
from .storage import _is_safe_contained_path, user_state_dir_for, write_text_atomic


def run_status_path_for(roadmap_path: Path, item_id: str) -> Path:
    return user_state_dir_for(roadmap_path) / "runs" / f"{item_id}-status.json"


def record_run_status(
    roadmap_path: Path,
    item_id: str,
    state: str,
    *,
    stage: str | None = None,
    exit_code: int | None = None,
    message: str = "",
    question: str = "",
    agent: str | None = None,
    failover_from: str | None = None,
    duration_sec: float | None = None,
    usage: dict | None = None,
) -> None:
    state_root = user_state_dir_for(roadmap_path)
    sp = run_status_path_for(roadmap_path, item_id)
    now_dt = datetime.datetime.now(datetime.timezone.utc)
    now_iso = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")

    existing: dict = {}
    if sp.exists() and _is_safe_contained_path(sp, state_root):
        try:
            loaded = json.loads(sp.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                existing = loaded
        except Exception:
            existing = {}

    started_at = str(existing.get("started_at") or "").strip() or now_iso
    stage_durations = existing.get("stage_durations")
    if not isinstance(stage_durations, dict):
        stage_durations = {}
    else:
        stage_durations = {str(k): v for k, v in stage_durations.items() if isinstance(v, (int, float))}
    if stage and duration_sec is not None:
        stage_durations[str(stage).strip().lower()] = round(max(0.0, float(duration_sec)), 1)
    stage_usage = existing.get("stage_usage")
    if not isinstance(stage_usage, dict):
        stage_usage = {}
    else:
        stage_usage = {str(k): v for k, v in stage_usage.items() if isinstance(v, dict)}
    if stage and isinstance(usage, dict) and usage:
        sk = str(stage).strip().lower()
        clean_u: dict[str, object] = {}
        for k in ("input_tokens", "output_tokens", "cache_read_input_tokens"):
            if isinstance(usage.get(k), (int, float)):
                clean_u[k] = int(usage[k])
        if isinstance(usage.get("cost_usd"), (int, float)):
            clean_u["cost_usd"] = round(max(0.0, float(usage["cost_usd"])), 6)
        if clean_u:
            stage_usage[sk] = clean_u
    total_cost_usd = round(
        sum(float(v.get("cost_usd", 0.0)) for v in stage_usage.values() if isinstance(v.get("cost_usd"), (int, float))),
        6,
    )

    payload: dict[str, object] = {
        "id": item_id,
        "state": state,
        "stage": stage,
        "exit_code": exit_code,
        "message": message,
        "question": question.strip(),
        "started_at": started_at,
        "updated_at": now_iso,
        "stage_durations": stage_durations,
        "stage_usage": stage_usage,
        "total_cost_usd": total_cost_usd,
    }
    if state in ("completed", "done"):
        payload["completed_at"] = now_iso
        try:
            st_dt = datetime.datetime.strptime(started_at, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc)
            payload["cycle_time_sec"] = round(max(0.0, (now_dt - st_dt).total_seconds()), 1)
        except Exception:
            pass
    if agent:
        payload["agent"] = agent
    if failover_from:
        payload["failover_from"] = failover_from
    try:
        write_text_atomic(sp, json.dumps(payload, indent=2) + "\n", allowed_root=state_root)
    except Exception:
        pass


_STAGE_ORDER = ("planner", "builder", "tester")
_RESUMABLE_STOPPED_STATES = frozenset({"failed", "cancelled", "needs_review"})


def last_stopped_stage(roadmap_path: Path, item_id: str) -> str | None:
    """Return the stage where `item_id` last stopped (failed/cancelled/needs_review), or None."""
    rs = load_run_statuses(roadmap_path).get(item_id.upper())
    if not isinstance(rs, dict):
        return None
    if rs.get("state") not in _RESUMABLE_STOPPED_STATES:
        return None
    stage = str(rs.get("stage") or "").strip().lower()
    return stage if stage in _STAGE_ORDER else None


def _resolve_start_index(stages: list[tuple[str, str]], start_stage: str | None) -> int:
    """Resolve `start_stage` to an index in `stages`, falling back to the nearest earlier enabled stage."""
    if not start_stage or not stages:
        return 0
    norm = start_stage.strip().lower()
    names = [s[0] for s in stages]
    if norm in names:
        return names.index(norm)
    if norm not in _STAGE_ORDER:
        return 0
    target_rank = _STAGE_ORDER.index(norm)
    best = 0
    for i, name in enumerate(names):
        if name in _STAGE_ORDER and _STAGE_ORDER.index(name) <= target_rank:
            best = i
    return best


def load_run_statuses(roadmap_path: Path) -> dict[str, dict]:
    state_root = user_state_dir_for(roadmap_path)
    rdir = state_root / "runs"
    out: dict[str, dict] = {}
    if not rdir.exists() or not _is_safe_contained_path(rdir, state_root):
        return out
    for p in rdir.glob("*-status.json"):
        if not _is_safe_contained_path(p, state_root):
            continue
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(d, dict) and d.get("id"):
                out[str(d["id"]).upper()] = d
        except Exception:
            continue
    return out



def feedback_path_for(roadmap_path: Path, item_id: str) -> Path:
    return user_state_dir_for(roadmap_path) / "approvals" / f"{item_id}-feedback.md"


def plan_path_for(roadmap_path: Path, item_id: str) -> Path:
    return user_state_dir_for(roadmap_path) / "plans" / f"{item_id}-plan.md"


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


def load_comment_counts(roadmap_path: Path) -> dict[str, int]:
    """Bulk-scan existing *-comments.json files once per board state build instead of O(N) per-ticket stat/reads."""
    rdir = user_state_dir_for(roadmap_path) / "runs"
    if not rdir.exists() or rdir.is_symlink():
        return {}
    counts: dict[str, int] = {}
    for cp in rdir.glob("*-comments.json"):
        if cp.is_symlink() or not _is_safe_contained_path(cp, rdir):
            continue
        stem = cp.name[:-len("-comments.json")].upper()
        if not stem:
            continue
        try:
            data = json.loads(cp.read_text(encoding="utf-8", errors="replace"))
            if isinstance(data, list):
                counts[stem] = sum(1 for c in data if isinstance(c, dict) and c.get("body") and c.get("kind") == "comment")
        except Exception:
            continue
    return counts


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
        if _is_safe_contained_path(cand, repo_root) and _is_safe_contained_path(cand, d) and cand.exists() and cand.is_file():
            return cand
    return None


def _requires_mockup_first(item: RoadmapItem, cfg: dict | None = None) -> bool:
    if cfg is not None and not cfg.get("mockup_first", True):
        return False
    return any("mockup" in t.lower() for t in (item.tags or []))


_APPROVED_LINE_RE = re.compile(r"^- \[\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z\] \[APPROVED\](?:\s|$)", re.MULTILINE)
_PLAN_DECISION_LINE_RE = re.compile(r"^- \[\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z\] \[PLAN (APPROVED|FEEDBACK)\](?:\s|$)", re.MULTILINE)


def _has_human_approval(roadmap_path: Path, item_id: str) -> bool:
    fb_path = feedback_path_for(roadmap_path, item_id)
    if not fb_path.exists() or fb_path.is_symlink():
        return False
    try:
        return bool(_APPROVED_LINE_RE.search(fb_path.read_text(encoding="utf-8", errors="replace")))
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
    """Whether the latest decision on the plan is an approval: feedback after one means a new plan."""
    fb_path = feedback_path_for(roadmap_path, item_id)
    if not fb_path.exists() or fb_path.is_symlink():
        return False
    try:
        decisions = _PLAN_DECISION_LINE_RE.findall(fb_path.read_text(encoding="utf-8", errors="replace"))
        return bool(decisions) and decisions[-1] == "APPROVED"
    except OSError:
        return False


