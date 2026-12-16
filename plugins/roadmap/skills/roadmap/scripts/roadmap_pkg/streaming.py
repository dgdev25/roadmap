"""Agent CLI stream-JSON parsing, usage extraction, active-child inspection, and log streaming (stdlib only)."""

from __future__ import annotations

import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
from pathlib import Path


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
        msg = ev.get("message")
        if not isinstance(msg, dict):
            return []
        content = msg.get("content")
        if not isinstance(content, list):
            return []
        for blk in content:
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
        msg = ev.get("message")
        if not isinstance(msg, dict):
            return []
        content = msg.get("content")
        if not isinstance(content, list):
            return []
        for blk in content:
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
        su = ev.get("step_update")
        if not isinstance(su, dict):
            return []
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
        res = ev.get("result")
        if not isinstance(res, dict):
            res = {}
        status = str(res.get("status", "DONE"))
        dur = res.get("duration_seconds")
        dur_s = f" ({dur:.1f}s)" if isinstance(dur, (int, float)) else ""
        prefix = "✓" if status.upper() == "SUCCESS" else "error:"
        out.append(f"{prefix} {cli_name} {status.lower()}{dur_s}")
        return out
    return []


def _format_duration_compact(secs: float) -> str:
    total = max(0, int(secs))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h}h{m:02d}m{s:02d}s"
    if m > 0:
        return f"{m}m{s:02d}s"
    return f"{s}s"


def _describe_active_child(root_pid: int) -> str:
    """Return a concise description of the busiest descendant process on POSIX, or fallback text."""
    if os.name != "posix" or root_pid <= 0:
        return "waiting on model response"
    try:
        res = subprocess.run(
            ["ps", "-eo", "pid=,ppid=,%cpu=,comm=,args="],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True, encoding="utf-8", errors="replace",
            timeout=2,
            check=False,
        )
        if res.returncode != 0 or not res.stdout:
            return "waiting on model response"
    except Exception:
        return "waiting on model response"

    children: dict[int, list[int]] = {}
    procs: dict[int, tuple[float, str, str]] = {}
    for ln in res.stdout.splitlines():
        parts = ln.strip().split(None, 4)
        if len(parts) < 4:
            continue
        try:
            pid = int(parts[0])
            ppid = int(parts[1])
            cpu = float(parts[2])
        except ValueError:
            continue
        comm = parts[3]
        args = parts[4] if len(parts) > 4 else comm
        children.setdefault(ppid, []).append(pid)
        procs[pid] = (cpu, comm, args)

    desc: list[int] = []
    stack = list(children.get(root_pid, ()))
    seen: set[int] = {root_pid}
    while stack:
        cur = stack.pop()
        if cur in seen:
            continue
        seen.add(cur)
        desc.append(cur)
        stack.extend(children.get(cur, ()))
    if not desc:
        return "waiting on model response"

    wrappers = {"sh", "bash", "zsh", "fish", "dash", "tee", "tail", "sleep"}
    best: tuple[int, float, str] | None = None
    for pid in desc:
        if pid not in procs:
            continue
        cpu, comm, args = procs[pid]
        base_comm = comm.rsplit("/", 1)[-1].lower()
        is_leaf = not children.get(pid)
        non_wrapper = 1 if base_comm not in wrappers else 0
        priority = (2 if non_wrapper else 0) + (1 if is_leaf else 0)
        cand = (priority, cpu, args)
        if best is None or cand[:2] > best[:2]:
            best = cand
    if not best:
        return "waiting on model response"
    _, cpu, args = best
    snippet = " ".join(args.split())
    if len(snippet) > 85:
        snippet = snippet[:82] + "..."
    cpu_note = f" (CPU {cpu:.0f}%)" if cpu >= 1.0 else ""
    return f"active child: {snippet}{cpu_note}"


_HEAVY_CMD_RE = re.compile(
    r"\b(?:vitest|playwright|pytest|unittest|npm\s+(?:test|run\s+(?:test|build|lint|typecheck))|"
    r"pnpm\s+(?:test|build)|yarn\s+(?:test|build)|tsc\b|next\s+build|cargo\s+(?:test|build)|"
    r"go\s+test|drizzle|alembic|prisma\s+migrate)\b",
    re.IGNORECASE,
)


def _extract_heavy_step_label(line: str) -> str | None:
    s = line.strip()
    if not _HEAVY_CMD_RE.search(s):
        return None
    if re.match(r"^(?:▸\s*(?:Bash|run_command|exec)\b|exec\b|/bin/(?:ba)?sh\s+-lc\b)", s, re.IGNORECASE):
        cleaned = re.sub(r"^(?:▸\s*(?:Bash|run_command|exec)|exec|/bin/(?:ba)?sh\s+-lc)\s*", "", s, flags=re.IGNORECASE).strip()
        return cleaned[:88] + ("..." if len(cleaned) > 88 else "")
    return None


def _extract_stream_usage(raw_line: str) -> dict | None:
    """Extract optional token usage and cost_usd from claude/agy result or codex turn.completed JSON events."""
    stripped = raw_line.strip()
    if not stripped.startswith("{"):
        return None
    try:
        ev = json.loads(stripped)
    except Exception:
        return None
    if not isinstance(ev, dict):
        return None
    etype = ev.get("type")
    if etype not in ("result", "turn.completed") and ev.get("event") != "result":
        return None
    out: dict[str, object] = {}
    usage = ev.get("usage")
    if isinstance(usage, dict):
        for k in ("input_tokens", "output_tokens", "cache_read_input_tokens"):
            if isinstance(usage.get(k), (int, float)):
                out[k] = int(usage[k])
        if "cache_read_input_tokens" not in out and isinstance(usage.get("cached_input_tokens"), (int, float)):
            out["cache_read_input_tokens"] = int(usage["cached_input_tokens"])
    cost = ev.get("total_cost_usd") if "total_cost_usd" in ev else ev.get("cost_usd")
    if isinstance(cost, (int, float)):
        out["cost_usd"] = round(max(0.0, float(cost)), 6)
    return out or None


def _stream_process_output(
    proc: subprocess.Popen,
    cli_name: str,
    lf,
    *,
    stage_label: str,
    stage_timeout: int = 0,
    heartbeat_sec: float = 30.0,
    captured_lines: list[str] | None = None,
    max_captured_lines: int = 40,
    usage_out: dict | None = None,
) -> int:
    """Stream agent stdout with heartbeats, heavy-step milestones, and timeout warnings."""
    assert proc.stdout is not None
    q: queue.Queue[str | None] = queue.Queue()

    def _reader() -> None:
        try:
            with proc.stdout:
                for raw_line in proc.stdout:
                    q.put(raw_line.decode("utf-8", errors="replace"))
        finally:
            q.put(None)

    rt = threading.Thread(target=_reader, daemon=True)
    rt.start()

    def _emit(line_txt: str, *, record_tail: bool = True) -> None:
        if record_tail and captured_lines is not None:
            captured_lines.append(line_txt)
            if max_captured_lines > 0 and len(captured_lines) > max_captured_lines:
                del captured_lines[:-max_captured_lines]
        lf.write((line_txt + "\n").encode("utf-8"))
        lf.flush()

    start_mono = time.monotonic()
    last_output_mono = start_mono
    last_heartbeat_mono = start_mono
    warned_80 = False
    warned_95 = False
    active_step: tuple[str, float] | None = None
    delta_buf: list[str] = []
    eof = False

    poll_t = min(1.0, max(0.05, (heartbeat_sec / 2.0) if heartbeat_sec > 0 else 1.0))
    if stage_timeout > 0:
        poll_t = min(poll_t, max(0.05, stage_timeout * 0.1))

    while not eof:
        try:
            item_q = q.get(timeout=poll_t)
        except queue.Empty:
            now = time.monotonic()
            elapsed = now - start_mono
            if stage_timeout > 0:
                if not warned_80 and elapsed >= stage_timeout * 0.80:
                    warned_80 = True
                    _emit(
                        f"⚠️ Stage timeout warning: 80% elapsed ({_format_duration_compact(elapsed)} / {_format_duration_compact(stage_timeout)})",
                        record_tail=False,
                    )
                if not warned_95 and elapsed >= stage_timeout * 0.95:
                    warned_95 = True
                    _emit(
                        f"⚠️ Final timeout warning: 95% elapsed ({_format_duration_compact(elapsed)} / {_format_duration_compact(stage_timeout)}) — stage will stop soon",
                        record_tail=False,
                    )
            if heartbeat_sec > 0 and (now - last_output_mono) >= heartbeat_sec and (now - last_heartbeat_mono) >= heartbeat_sec:
                last_heartbeat_mono = now
                child_desc = _describe_active_child(proc.pid)
                _emit(
                    f"⏳ Still working ({stage_label} · {_format_duration_compact(elapsed)}) — {child_desc}",
                    record_tail=False,
                )
            continue

        if item_q is None:
            eof = True
            break
        if usage_out is not None:
            u = _extract_stream_usage(item_q)
            if u:
                usage_out.update(u)

        now = time.monotonic()
        last_output_mono = now
        last_heartbeat_mono = now
        try:
            formatted_lines = _format_stream_line(cli_name, item_q, delta_buf)
        except Exception:
            formatted_lines = [item_q.rstrip("\r\n")]
        for formatted in formatted_lines:
            _emit(formatted, record_tail=True)
            step_lbl = _extract_heavy_step_label(formatted)
            if step_lbl:
                if active_step is not None and (now - active_step[1]) >= 5.0:
                    _emit(
                        f"⏱ Step finished in {_format_duration_compact(now - active_step[1])} — {active_step[0]}",
                        record_tail=False,
                    )
                active_step = (step_lbl, now)
                _emit(f"⏳ Running step: {step_lbl}", record_tail=False)
            elif active_step is not None and re.match(r"^(?:succeeded in|failed|✓|▸\s)", formatted.strip()):
                if (now - active_step[1]) >= 5.0 or formatted.strip().startswith("succeeded in"):
                    _emit(
                        f"⏱ Step finished in {_format_duration_compact(now - active_step[1])} — {active_step[0]}",
                        record_tail=False,
                    )
                active_step = None

    if delta_buf:
        rem = "".join(delta_buf).strip()
        if rem:
            _emit(rem, record_tail=True)
    if active_step is not None and (time.monotonic() - active_step[1]) >= 5.0:
        _emit(
            f"⏱ Step finished in {_format_duration_compact(time.monotonic() - active_step[1])} — {active_step[0]}",
            record_tail=False,
        )
    rt.join(timeout=2.0)
    return proc.wait()


