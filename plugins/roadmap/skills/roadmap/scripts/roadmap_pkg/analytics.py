"""Zero-dependency live analytics computed from ROADMAP.md, history.json, runs/, and git log."""

from __future__ import annotations

import datetime
import re
import subprocess
from pathlib import Path

from .cli_models import git_exe

from .git_ops import is_git_repo
from .parser import _epic_slug_and_label
from .storage import load_history, runs_dir_for

BUG_RE = re.compile(r"\bbug(s|fix)?\b", re.IGNORECASE)
FEAT_RE = re.compile(r"\bfeature(s)?\b", re.IGNORECASE)
SEC_RE = re.compile(r"\bsecurity\b", re.IGNORECASE)
SEV_RE = re.compile(r"\b(P0|P1|P2|P3)\b", re.IGNORECASE)
DATE_RE = re.compile(r"(\d{4}-\d{2}-\d{2})")


def _classify_category(tags: list[str]) -> str:
    joined = " ".join(tags or [])
    if BUG_RE.search(joined):
        return "bug"
    if SEC_RE.search(joined):
        return "sec"
    if FEAT_RE.search(joined):
        return "feat"
    return "ops"


def _extract_severity(tags: list[str]) -> str:
    m = SEV_RE.search(" ".join(tags or []))
    return m.group(1).upper() if m else ""


def _parse_item_done_date(item, hist: dict[str, str]) -> datetime.date | None:
    raw = hist.get(item.id.upper(), "")
    if not raw:
        for ln in (getattr(item, "details", []) or []):
            m = DATE_RE.search(ln)
            if m:
                raw = m.group(1)
                break
    if not raw:
        m = DATE_RE.search(getattr(item, "title", "") or "")
        if m:
            raw = m.group(1)
    if not raw:
        return None
    m = DATE_RE.search(raw)
    if not m:
        return None
    try:
        return datetime.date.fromisoformat(m.group(1))
    except ValueError:
        return None


def _compute_hotspots(repo_root: Path, days: int | None) -> list[dict]:
    """Inspect recent git log --numstat for most frequently churned files."""
    if not any((p / ".git").exists() for p in (repo_root, *repo_root.parents)):
        return []
    if not is_git_repo(repo_root):
        return []
    cmd = [git_exe(), "-C", str(repo_root), "log", "-n", "60", "--format=__COMMIT__", "--numstat"]
    if days is not None:
        cmd.insert(4, f"--since={days} days ago")
    try:
        res = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True, encoding="utf-8", errors="replace",
            timeout=8,
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError):
        return []
    if res.returncode != 0:
        return []
    stats: dict[str, dict] = {}
    seen_in_commit: set[str] = set()
    for ln in (res.stdout or "").splitlines():
        if ln.strip() == "__COMMIT__":
            seen_in_commit = set()
            continue
        parts = ln.split("\t")
        if len(parts) < 3:
            continue
        a_raw, d_raw, path = parts[0].strip(), parts[1].strip(), parts[2].strip()
        if not path or path == "ROADMAP.md" or path.startswith(".roadmap/"):
            continue
        rec = stats.setdefault(path, {"file": path, "touches": 0, "add": 0, "del": 0})
        if path not in seen_in_commit:
            rec["touches"] += 1
            seen_in_commit.add(path)
        if a_raw.isdigit():
            rec["add"] += int(a_raw)
        if d_raw.isdigit():
            rec["del"] += int(d_raw)
    ranked = sorted(stats.values(), key=lambda r: (-r["touches"], -(r["add"] + r["del"]), r["file"]))[:6]
    for r in ranked:
        if r["touches"] >= 5:
            r["warn"] = "High conflict risk"
        elif r["touches"] >= 3:
            r["warn"] = "Active hotspot"
        else:
            r["warn"] = ""
    return ranked


def _fmt_duration(sec: float | None) -> str:
    if sec is None or sec < 0:
        return "—"
    s = int(round(sec))
    if s < 60:
        return f"{s}s"
    if s < 3600:
        m, rem = divmod(s, 60)
        return f"{m}m {rem}s" if rem else f"{m}m"
    h, rem = divmod(s, 3600)
    m = rem // 60
    return f"{h}h {m}m" if m else f"{h}h"


def _compute_cycle_time(run_statuses: dict[str, dict], hist: dict[str, str]) -> dict:
    """Compute median and p90 ticket cycle times (seconds) from status timestamps."""
    samples: list[float] = []
    for tid, info in (run_statuses or {}).items():
        if not isinstance(info, dict):
            continue
        ct = info.get("cycle_time_sec")
        if isinstance(ct, (int, float)) and ct >= 0:
            samples.append(float(ct))
            continue
        started_s = str(info.get("started_at") or "").strip()
        done_s = str(info.get("completed_at") or hist.get(tid) or "").strip()
        if started_s and done_s:
            try:
                st_dt = datetime.datetime.fromisoformat(started_s.replace("Z", "+00:00"))
                dn_dt = datetime.datetime.fromisoformat(done_s.replace("Z", "+00:00"))
                diff = (dn_dt - st_dt).total_seconds()
                if diff >= 0:
                    samples.append(diff)
            except Exception:
                pass
    if not samples:
        return {"samples": 0, "median_sec": None, "p90_sec": None, "median_label": "—", "p90_label": "—"}
    samples.sort()
    n = len(samples)
    mid = n // 2
    median = samples[mid] if n % 2 == 1 else (samples[mid - 1] + samples[mid]) / 2.0
    p90_idx = min(n - 1, int((n - 1) * 0.9 + 0.5))
    p90 = samples[p90_idx]
    return {
        "samples": n,
        "median_sec": round(median, 1),
        "p90_sec": round(p90, 1),
        "median_label": _fmt_duration(median),
        "p90_label": _fmt_duration(p90),
    }


def _compute_agent_stats(roadmap_path: Path, run_statuses: dict[str, dict], roles: dict[str, str]) -> list[dict]:
    """Summarize per-stage counts, pass rates, avg durations, and approval pauses from .roadmap/runs/*-status.json."""
    stages_order = ["planner", "builder", "tester", "auditor"]
    buckets: dict[str, dict] = {
        s: {"stage": s.capitalize(), "cli": roles.get(s, "auto"), "runs": 0, "passed": 0, "pauses": 0, "failed": 0, "durs": [], "cost_usd": 0.0, "tokens": 0}
        for s in stages_order
    }
    for _tid, info in (run_statuses or {}).items():
        if not isinstance(info, dict):
            continue
        raw_st = str(info.get("stage", "") or "").strip().lower()
        st = raw_st if raw_st in buckets else "builder"
        state = str(info.get("state", "")).lower()

        sdurs = info.get("stage_durations")
        susage = info.get("stage_usage")
        executed: set[str] = set()
        if isinstance(sdurs, dict):
            for sname, sec in sdurs.items():
                sk = str(sname).strip().lower()
                if sk in buckets and isinstance(sec, (int, float)) and sec >= 0:
                    buckets[sk]["durs"].append(float(sec))
                    executed.add(sk)
        if isinstance(susage, dict):
            for sname, u in susage.items():
                sk = str(sname).strip().lower()
                if sk in buckets and isinstance(u, dict):
                    if isinstance(u.get("cost_usd"), (int, float)):
                        buckets[sk]["cost_usd"] += max(0.0, float(u["cost_usd"]))
                    buckets[sk]["tokens"] += int(u.get("input_tokens") or 0) + int(u.get("output_tokens") or 0)
                    executed.add(sk)

        if state in ("failed", "awaiting_approval"):
            for prev_s in executed:
                if prev_s != st:
                    buckets[prev_s]["runs"] += 1
                    buckets[prev_s]["passed"] += 1
            b = buckets[st]
            b["runs"] += 1
            if state == "awaiting_approval":
                b["pauses"] += 1
                b["passed"] += 1
            else:
                b["failed"] += 1
        elif executed:
            for done_s in executed:
                buckets[done_s]["runs"] += 1
                buckets[done_s]["passed"] += 1
        else:
            b = buckets[st]
            b["runs"] += 1
            b["passed"] += 1
    # Count audit runs from docs/audits/audit-*.md when present, else AUDIT.log fallback
    repo_root = roadmap_path.resolve().parent
    audits_dir = repo_root / "docs" / "audits"
    audit_count = 0
    if audits_dir.is_dir() and not audits_dir.is_symlink():
        try:
            if audits_dir.resolve().is_relative_to(repo_root):
                audit_count = sum(1 for p in audits_dir.glob("audit-*.md") if p.is_file() and not p.is_symlink())
        except OSError:
            audit_count = 0
    if audit_count > 0 and buckets["auditor"]["runs"] == 0:
        buckets["auditor"]["runs"] = audit_count
        buckets["auditor"]["passed"] = audit_count
    else:
        audit_log = runs_dir_for(roadmap_path) / "AUDIT.log"
        if audit_log.exists() and buckets["auditor"]["runs"] == 0:
            buckets["auditor"]["runs"] = 1
            buckets["auditor"]["passed"] = 1

    out: list[dict] = []
    for s in stages_order:
        b = buckets[s]
        pass_pct = round((b["passed"] / b["runs"]) * 100) if b["runs"] else 100
        avg_sec = round(sum(b["durs"]) / len(b["durs"]), 1) if b["durs"] else None
        out.append({
            "stage": b["stage"],
            "cli": b["cli"],
            "runs": b["runs"],
            "pass_rate": pass_pct,
            "pauses": b["pauses"],
            "failed": b["failed"],
            "avg_sec": avg_sec,
            "avg_label": _fmt_duration(avg_sec),
            "cost_usd": round(b["cost_usd"], 4),
            "tokens": int(b["tokens"]),
        })
    return out


def compute_analytics(
    roadmap_path: Path,
    items: list,
    run_statuses: dict[str, dict],
    roles: dict[str, str],
    *,
    range_key: str = "14d",
) -> dict:
    """Compute full live analytics payload for /api/analytics."""
    rk = (range_key or "14d").strip().lower()
    days_map = {"7d": 7, "14d": 14, "30d": 30, "all": None}
    if rk not in days_map:
        rk = "14d"
    window_days = days_map[rk]
    today = datetime.date.today()
    hist = load_history(roadmap_path)

    active_items = [i for i in items if i.status not in ("archived", "parked")]
    parked_count = sum(1 for i in items if i.status == "parked")
    total = len(active_items)
    done_items = [i for i in active_items if i.status == "done"]
    open_items = [i for i in active_items if i.status != "done"]
    in_prog_items = [i for i in active_items if i.status == "in_progress"]
    blocked_items = [i for i in active_items if i.status == "blocked"]

    # Map completion dates
    done_dates: list[tuple[datetime.date, str]] = []
    for it in done_items:
        dt = _parse_item_done_date(it, hist) or today
        done_dates.append((dt, _classify_category(getattr(it, "tags", []) or [])))

    # Determine date series buckets
    if window_days is None:
        earliest = min((d for d, _ in done_dates), default=today - datetime.timedelta(days=13))
        span = max(6, min(60, (today - earliest).days))
        num_pts = min(10, span + 1)
    else:
        span = window_days - 1
        num_pts = min(window_days, 10)

    start_date = today - datetime.timedelta(days=span)
    step = max(1, span // max(1, num_pts - 1))
    axis_dates: list[datetime.date] = []
    cur = start_date
    while cur < today:
        axis_dates.append(cur)
        cur += datetime.timedelta(days=step)
    if not axis_dates or axis_dates[-1] != today:
        axis_dates.append(today)

    # Burndown & cumulative shipped
    burndown_days: list[str] = []
    burndown_open: list[int] = []
    burndown_shipped: list[int] = []
    for d in axis_dates:
        shipped_by_d = sum(1 for dt, _ in done_dates if dt <= d)
        burndown_days.append(f"{d:%b} {d.day}" if hasattr(d, "strftime") else d.isoformat())
        burndown_shipped.append(shipped_by_d)
        burndown_open.append(max(0, total - shipped_by_d))

    # Daily throughput bars (last up to 7 buckets in range)
    daily_bars: list[dict] = []
    for idx, d in enumerate(axis_dates[-7:]):
        prev_d = axis_dates[-7:][idx - 1] if idx > 0 else (d - datetime.timedelta(days=step))
        b_bug = b_feat = b_sec = b_ops = 0
        for dt, cat in done_dates:
            if prev_d < dt <= d or (idx == 0 and dt == d):
                if cat == "bug":
                    b_bug += 1
                elif cat == "feat":
                    b_feat += 1
                elif cat == "sec":
                    b_sec += 1
                else:
                    b_ops += 1
        daily_bars.append({"d": f"{d:%b} {d.day}", "bug": b_bug, "feat": b_feat, "sec": b_sec, "ops": b_ops})

    # Shipped in window + velocity + ETA
    shipped_in_window = sum(1 for dt, _ in done_dates if dt >= start_date)
    effective_days = max(1, (today - start_date).days + 1)
    vel_per_day = round(shipped_in_window / effective_days, 1)
    eta_days = round(len(open_items) / vel_per_day) if vel_per_day > 0 and open_items else 0

    # Category work mix
    mix_counts = {
        "bug":  {"key": "bug",  "name": "Bugs",     "done": 0, "open": 0, "color": "#FCA5A5", "cls": "b-red"},
        "feat": {"key": "feat", "name": "Features", "done": 0, "open": 0, "color": "#FB923C", "cls": "b-orange"},
        "sec":  {"key": "sec",  "name": "Security", "done": 0, "open": 0, "color": "#4C9AFF", "cls": "b-brand"},
        "ops":  {"key": "ops",  "name": "Ops/Misc", "done": 0, "open": 0, "color": "#94A3B8", "cls": "b-gray"},
    }
    p0_p1_open = 0
    p2_open = 0
    for it in active_items:
        tags = getattr(it, "tags", []) or []
        cat = _classify_category(tags)
        if it.status == "done":
            mix_counts[cat]["done"] += 1
        else:
            mix_counts[cat]["open"] += 1
            sev = _extract_severity(tags)
            if sev in ("P0", "P1"):
                p0_p1_open += 1
            elif sev == "P2":
                p2_open += 1

    # Epic breakdown
    epic_map: dict[str, dict] = {}
    for it in active_items:
        _slug, label = _epic_slug_and_label(it.section)
        rec = epic_map.setdefault(label, {"name": label, "done": 0, "prog": 0, "blk": 0, "todo": 0})
        if it.status == "done":
            rec["done"] += 1
        elif it.status == "in_progress":
            rec["prog"] += 1
        elif it.status == "blocked":
            rec["blk"] += 1
        else:
            rec["todo"] += 1

    epics = sorted(epic_map.values(), key=lambda e: (e["done"] == (e["done"] + e["prog"] + e["blk"] + e["todo"]), -(e["prog"] + e["blk"] + e["todo"]), e["name"]))

    # Run reliability & cycle time
    total_runs = len(run_statuses or {})
    failed_runs = sum(1 for v in (run_statuses or {}).values() if isinstance(v, dict) and v.get("state") == "failed")
    pass_rate = round(((total_runs - failed_runs) / total_runs) * 100) if total_runs else 100
    cycle_time = _compute_cycle_time(run_statuses, hist)

    pct_complete = round((len(done_items) / total) * 100) if total else 0
    kpis = [
        {
            "lbl": "Shipped Velocity",
            "val": str(shipped_in_window),
            "unit": f"in {rk.upper()}" if window_days else "total",
            "badge": f"{vel_per_day}/day",
            "bCls": "b-green" if vel_per_day > 0 else "b-gray",
            "sub": f"ETA: ~{eta_days}d remaining" if eta_days > 0 else ("All tickets shipped" if not open_items else f"{len(open_items)} open tickets"),
        },
        {
            "lbl": "Roadmap Progress",
            "val": f"{pct_complete}%",
            "unit": f"{len(done_items)} / {total}",
            "badge": f"{len(in_prog_items)} active",
            "bCls": "b-brand",
            "sub": (
                f"{len(blocked_items)} blocked · {len(open_items) - len(in_prog_items) - len(blocked_items)} queued"
                + (f" · {parked_count} parked" if parked_count else "")
            ),
        },
        {
            "lbl": "Median Cycle Time",
            "val": cycle_time["median_label"],
            "unit": f"p90 {cycle_time['p90_label']}" if cycle_time["samples"] else "no runs yet",
            "badge": f"{cycle_time['samples']} run{'s' if cycle_time['samples'] != 1 else ''}",
            "bCls": "b-brand" if cycle_time["samples"] else "b-gray",
            "sub": "Start to completion across tracked runs",
        },
        {
            "lbl": "Pipeline Pass Rate",
            "val": f"{pass_rate}%",
            "unit": f"{total_runs - failed_runs}/{total_runs}" if total_runs else "clean",
            "badge": f"{failed_runs} failed" if failed_runs else "0 failures",
            "bCls": "b-green" if failed_runs == 0 else "b-amber",
            "sub": "Across tracked ticket runs",
        },
        {
            "lbl": "Open Risk Debt",
            "val": str(p0_p1_open + p2_open),
            "unit": "P0–P2",
            "badge": f"{p0_p1_open} P0/P1 · {p2_open} P2",
            "bCls": "b-red" if p0_p1_open > 0 else ("b-amber" if p2_open > 0 else "b-green"),
            "sub": f"{mix_counts['bug']['open']} Bugs · {mix_counts['sec']['open']} Security open",
        },
    ]

    return {
        "range": rk,
        "total": total,
        "done": len(done_items),
        "open": len(open_items),
        "kpis": kpis,
        "cycle_time": cycle_time,
        "burndown": {
            "days": burndown_days,
            "open": burndown_open,
            "shipped": burndown_shipped,
        },
        "mix": [m for m in mix_counts.values() if (m["done"] + m["open"]) > 0] or list(mix_counts.values()),
        "epics": epics,
        "agents": _compute_agent_stats(roadmap_path, run_statuses, roles),
        "daily": daily_bars,
        "hotspots": _compute_hotspots(roadmap_path.resolve().parent, window_days),
    }
