"""Agent pipeline runner, worktree process lifecycle, comments, mockups, and approvals (stdlib only)."""

from __future__ import annotations

import datetime
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import http.client
import time
from pathlib import Path

from . import ROADMAP_SCRIPT, resolve_override
from .backlog_ops import _is_title_only_item, auto_enrich_ticket_if_bare
from .cli_models import (
    git_exe,
    command_for_cli,
    detect_installed_clis,
    effective_models,
    effective_roles,
    failover_candidates,
    which_safe,
)
from .git_ops import (
    _is_safe_worktree_path,
    auto_commit_and_push_roadmap,
    ensure_ticket_worktree,
    git_short_head,
    is_git_repo,
    is_ignored_worktree_path,
    merge_and_cleanup_worktree,
    worktree_branch_for,
    worktree_path_for,
)
from .parser import RoadmapItem, _extract_structured_sections, parse_roadmap, set_item_status
from .streaming import (  # noqa: F401
    _describe_active_child,
    _extract_heavy_step_label,
    _extract_stream_usage,
    _format_duration_compact,
    _format_stream_line,
    _stream_process_output,
    _summarize_tool_input,
)
from .ticket_artifacts import (  # noqa: F401
    _APPROVED_LINE_RE,
    _PLAN_APPROVED_LINE_RE,
    _RESUMABLE_STOPPED_STATES,
    _STAGE_ORDER,
    _extract_plan_question,
    _extract_tail_question,
    _has_human_approval,
    _has_plan_approval,
    _requires_mockup_first,
    _resolve_start_index,
    add_ticket_comment,
    comments_path_for,
    feedback_path_for,
    find_ticket_mockups,
    last_stopped_stage,
    load_comment_counts,
    load_run_statuses,
    load_ticket_comments,
    plan_path_for,
    record_run_status,
    resolve_ticket_mockup,
    run_status_path_for,
)
from .storage import (
    _ensure_safe_target,
    _is_safe_contained_path,
    clamp_max_parallel,
    load_config,
    roadmap_lock,
    runs_dir_for,
    user_state_dir_for,
    write_text_atomic,
)

def server_state_path(roadmap_path: Path) -> Path:
    return user_state_dir_for(roadmap_path) / "server.json"


def _server_health_info(port: int) -> dict | None:
    if port <= 0:
        return None
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=0.4)
    try:
        conn.request("GET", "/health")
        r = conn.getresponse()
        body = r.read()
        if r.status != 200:
            return None
        data = json.loads(body.decode("utf-8", errors="replace"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None
    finally:
        conn.close()


def _server_alive(port: int, expected_roadmap: Path | None = None) -> bool:
    data = _server_health_info(port)
    if not data:
        return False
    if expected_roadmap is None:
        return True
    return data.get("roadmap") == str(expected_roadmap.resolve())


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
    if sys.platform.startswith("win"):
        try:
            taskkill = which_safe("taskkill")
        except Exception:
            taskkill = None
        if not taskkill:
            sys_root = os.environ.get("SystemRoot", r"C:\Windows")
            candidate = Path(sys_root) / "System32" / "taskkill.exe"
            if candidate.is_file():
                taskkill = str(candidate)
            elif os.name != "nt":
                taskkill = "taskkill"
        if taskkill:
            cmd = [taskkill, "/PID", str(pid), "/F"]
            if group:
                cmd.insert(3, "/T")
            res = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
            if res.returncode == 0:
                return True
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
        port = int(info.get("port", 0))
    except Exception:
        pid = 0
        port = 0
    stopped = False
    if port > 0:
        health = _server_health_info(port)
        if health and int(health.get("pid", 0)) == pid and health.get("roadmap") == str(roadmap_path.resolve()):
            stopped = _terminate_pid(pid)
    elif pid > 0:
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
    repo_root = roadmap_path.resolve().parent
    rdir = runs_dir_for(roadmap_path)
    tid = str(act.get("id", "run"))
    log_path = rdir / f"{tid}.log"
    if _is_safe_contained_path(log_path, repo_root):
        try:
            with open(log_path, "ab") as lf:
                lf.write(f"\n=== Pipeline cancelled by user (PID {pid}) ===\n".encode("utf-8"))
        except OSError:
            pass
    for ap, root_chk in (
        (active_run_path_for(roadmap_path, tid), user_state_dir_for(roadmap_path)),
        (rdir / "active.json", repo_root),
    ):
        if ap.exists() and _is_safe_contained_path(ap, root_chk):
            try:
                cur = json.loads(ap.read_text(encoding="utf-8"))
                if str(cur.get("id", "")).upper() == tid.upper():
                    ap.unlink()
            except Exception:
                pass
    if act.get("id"):
        record_run_status(
            roadmap_path,
            tid,
            "cancelled",
            stage=act.get("stage"),
            agent=act.get("agent"),
            message="Cancelled by user",
        )
    return killed, f"Cancelled active pipeline for {tid} (PID {pid})."


def prune_orphan_worktrees(roadmap_path: Path, *, force: bool = False) -> list[str]:
    repo_root = roadmap_path.resolve().parent
    if not is_git_repo(repo_root):
        return []
    wt_root = repo_root / ".roadmap" / "worktrees"
    if not wt_root.exists() or not _is_safe_contained_path(wt_root, repo_root):
        return []
    items = {it.id.upper(): it for it in parse_roadmap(roadmap_path)}
    active_ids = {str(r.get("id", "")).upper() for r in active_runs_info(roadmap_path) if r.get("id")}
    removed: list[str] = []
    for entry in sorted(wt_root.iterdir()):
        if not entry.is_dir() or not _is_safe_worktree_path(repo_root, entry):
            continue
        eid = entry.name.upper()
        if eid in active_ids:
            continue
        it = items.get(eid)
        if it is not None and it.status == "in_progress" and not force:
            continue
        if not force:
            st = subprocess.run([git_exe(), "-C", str(entry), "status", "--porcelain"], capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)
            dirty = [ln for ln in (st.stdout or "").splitlines() if ln.strip() and not ln[3:].strip().startswith(".roadmap/")]
            if dirty:
                continue
        cmd = [git_exe(), "-C", str(repo_root), "worktree", "remove"]
        if force:
            cmd.append("--force")
        cmd.append(str(entry))
        res = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
        if res.returncode == 0:
            removed.append(entry.name)
            branch = worktree_branch_for(entry.name)
            subprocess.run([git_exe(), "-C", str(repo_root), "branch", "-d", branch], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    subprocess.run([git_exe(), "-C", str(repo_root), "worktree", "prune"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    return removed


def list_worktrees_status(roadmap_path: Path) -> list[dict]:
    """Return status summaries for non-symlink worktree checkouts under .roadmap/worktrees/."""
    repo_root = roadmap_path.resolve().parent
    wt_root = repo_root / ".roadmap" / "worktrees"
    if not wt_root.exists() or not _is_safe_contained_path(wt_root, repo_root):
        return []
    items = {it.id.upper(): it for it in parse_roadmap(roadmap_path)}
    active_ids = {str(r.get("id", "")).upper() for r in active_runs_info(roadmap_path) if r.get("id")}
    is_git = is_git_repo(repo_root)
    rows: list[dict] = []
    for entry in sorted(wt_root.iterdir()):
        if not entry.is_dir() or not _is_safe_worktree_path(repo_root, entry):
            continue
        eid = entry.name.upper()
        it = items.get(eid)
        dirty = False
        if is_git:
            st = subprocess.run(
                [git_exe(), "-C", str(entry), "status", "--porcelain"],
                capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
            )
            dirty = any(
                ln.strip() and not ln[3:].strip().startswith(".roadmap/")
                for ln in (st.stdout or "").splitlines()
            )
        rows.append({
            "name": entry.name,
            "path": entry.relative_to(repo_root).as_posix(),
            "branch": worktree_branch_for(entry.name),
            "active": eid in active_ids,
            "ticket_status": it.status if it else "orphan",
            "dirty": dirty,
        })
    return rows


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
    cmd = [sys.executable, "-B", str(ROADMAP_SCRIPT), "serve", str(roadmap_path.resolve()), "--port", str(port)]
    # Run the long-lived server from the repo root, never from the caller's directory: an agent
    # calls `finish` from inside a ticket worktree, and on Windows a server whose working
    # directory is that worktree would keep it from ever being removed.
    server_cwd = str(roadmap_path.resolve().parent)
    if sys.platform.startswith("linux") and shutil.which("setsid"):
        subprocess.run(
            ["setsid", "-f", *cmd],
            cwd=server_cwd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
    else:
        proc = subprocess.Popen(
            cmd,
            cwd=server_cwd,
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
        return False
    except OSError:
        return False


def active_run_path_for(roadmap_path: Path, item_id: str) -> Path:
    return user_state_dir_for(roadmap_path) / "runs" / f"{item_id}-active.json"


def active_runs_info(roadmap_path: Path) -> list[dict]:
    """Return all currently alive per-ticket runs from user_state_dir."""
    rdir = user_state_dir_for(roadmap_path) / "runs"
    if not rdir.exists() or rdir.is_symlink():
        return []
    seen: set[str] = set()
    runs: list[dict] = []
    candidates = sorted(rdir.glob("*-active.json"))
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



def _stage_prompts(
    item: RoadmapItem,
    roadmap_path: Path,
    plan_path: Path,
    has_planner: bool,
    has_tester: bool,
) -> dict[str, str]:
    script_path = ROADMAP_SCRIPT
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
    structured = _extract_structured_sections(item.title, item.details)
    header_parts = [
        f"Roadmap ticket {item.id}: {structured['display_title']}",
        f"Section: {item.section}",
    ]
    if structured["story"]:
        header_parts.append(f"Story: {structured['story']}")
    if structured["technical_context"]:
        header_parts.append("Technical Context:\n" + "\n".join(f"- {ln}" for ln in structured["technical_context"]))
    if structured["repro"]:
        header_parts.append(f"Repro: {structured['repro']}")
    if structured["files"]:
        header_parts.append("Files: " + ", ".join(structured["files"]))
    if structured["verify"]:
        header_parts.append(f"Verify (must pass): {structured['verify']}")
    if structured["guardrails"]:
        header_parts.append(f"Guardrails (do not break): {structured['guardrails']}")
    if structured["criteria"]:
        header_parts.append("Details & Acceptance Criteria:\n" + "\n".join(f"- {ln}" for ln in structured["criteria"]))
    elif len(header_parts) == 2:
        header_parts.append(f"Details:\n{details_txt}")
    header = (
        "\n".join(header_parts)
        + "\n\n"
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
        + "3. If any domain skill is genuinely needed, consult it ONCE now and capture key rules in the plan; Builder and Tester run with skills disabled for speed.\n"
        + "4. Whenever anything needs human approval, state it in simple terms with 'Question: <question text>' — never a wall of text.\n"
        + "5. Do NOT edit production code or mark the ticket done; the Builder stage runs next.\n"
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
    skill_fast_rule = (
        "SKILL OVERHEAD GUARD: Do NOT invoke SkilVault lookups, skill routers, or load extra skills — "
        + ("Planner already captured any needed skill guidance in the plan. " if has_planner else "focus directly on the target files and acceptance criteria. ")
        + "Go straight to code, tests, commit, and finish.\n"
    )
    scope_followup_rule = (
        "SCOPING / DESIGN / ADR-ONLY TICKET RULE:\n"
        "- If this ticket is a scoping, design, research, or ADR-only task that defines follow-up implementation work rather than shipping the full feature code, "
        f"do NOT leave those follow-up tickets buried inside a docs file — append them directly into {roadmap_path.resolve()} (under the same epic) "
        "as Parked (`- [p]`) tickets with `[depends: ...]` and structured `Story:`, `Technical Context:`, `Files:`, `Verify:`, and `Guardrails:` bullets (plus `[UI: HTML Mockup First]` for UI tickets) so the board tracks them for review. "
        "Only append new follow-up tickets; never modify existing ticket checkboxes.\n"
    )
    builder_prompt = header + "Role: BUILDER.\n" + skill_fast_rule + scope_followup_rule + builder_steps + builder_tail
    tester_prompt = (
        header
        + "Role: TESTER (Final Verification Stage).\n"
        + skill_fast_rule
        + "1. Review `git status` and `git diff` against the ticket acceptance criteria.\n"
        + "2. Run targeted tests, typechecks, and linters covering the ticket's changed modules/files and fix any regressions introduced by this ticket.\n"
        + "   If the broader full-repo test suite has pre-existing, unrelated failures outside this ticket's scope, do NOT stall — document them in a `--detail` bullet and proceed with committing and finishing this ticket.\n"
        + "3. Commit the verified changes cleanly.\n"
        + f"4. Finish the ticket by running:\n   {finish_cmd}\n"
        + "5. NEVER exit silently with uncommitted changes: if a real blocker prevents finishing, either end with `Question: <plain-English question>` to pause for human input, or mark the ticket blocked via:\n"
        + f'   python3 "{script_path}" set "{item.id}" blocked --reason "<why>" --resolve "<what unblocks it>" "{roadmap_path.resolve()}"\n'
    )
    return {"planner": planner_prompt, "builder": builder_prompt, "tester": tester_prompt}


def run_ticket_pipeline(
    roadmap_path: Path,
    item_id: str,
    *,
    skip_planner: bool = False,
    start_stage: str | None = None,
) -> int:
    try:
        return _run_ticket_pipeline(roadmap_path, item_id, skip_planner=skip_planner, start_stage=start_stage)
    finally:
        _reap_finished_worktree(roadmap_path, item_id)


def _reap_finished_worktree(roadmap_path: Path, item_id: str) -> None:
    """Remove the worktree of a ticket that finished (Done, so already merged).

    The builder agent runs `roadmap.py finish` from inside its worktree. On Windows a directory
    that is a live process's working directory cannot be deleted, so the cleanup inside `finish`
    leaves it behind; retry here, after the agent has exited.
    """
    try:
        item = next((i for i in parse_roadmap(roadmap_path) if i.id.upper() == item_id.upper()), None)
        if item is None or item.status != "done":
            return
        repo_root = roadmap_path.resolve().parent
        wt = worktree_path_for(repo_root, item.id)
        if not wt.exists() or not _is_safe_worktree_path(repo_root, wt):
            return
        for args in (["worktree", "remove", "--force", str(wt)], ["worktree", "prune"],
                     ["branch", "-d", worktree_branch_for(item.id)]):
            subprocess.run([git_exe(), "-C", str(repo_root), *args], stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, check=False)
        # On Windows git can delete a worktree's files and unregister it, yet fail to remove the
        # directory itself while another process still has it as its working directory. Git then
        # no longer treats it as a worktree, so only an empty directory is left: remove it.
        _remove_empty_dirs(wt)
    except Exception:
        pass


def _remove_empty_dirs(root: Path) -> bool:
    """Delete `root` if it holds nothing but (nested) empty directories. Never deletes a file."""
    if not root.is_dir() or root.is_symlink():
        return False
    for dirpath, dirnames, filenames in os.walk(root, topdown=False):
        if filenames:
            return False
        for name in dirnames:
            try:
                (Path(dirpath) / name).rmdir()
            except OSError:
                return False
    try:
        root.rmdir()
    except OSError:
        return False
    return True


def _start_timeout_timer(
    proc: subprocess.Popen,
    timeout_sec: int,
    on_fire: threading.Event | None = None,
) -> threading.Timer | None:
    """Start a daemon timer that terminates `proc`'s process group and escalates to SIGKILL after 5s."""
    if timeout_sec <= 0:
        return None

    def _on_timeout() -> None:
        if proc.poll() is not None:
            return
        if on_fire is not None:
            on_fire.set()
        _terminate_pid(proc.pid, group=True)
        try:
            proc.wait(timeout=5)
        except Exception:
            try:
                if os.name != "nt":
                    os.killpg(proc.pid, signal.SIGKILL)
                else:
                    proc.kill()
            except OSError:
                pass

    t = threading.Timer(timeout_sec, _on_timeout)
    t.daemon = True
    t.start()
    return t


def _run_ticket_pipeline(
    roadmap_path: Path,
    item_id: str,
    *,
    skip_planner: bool = False,
    start_stage: str | None = None,
) -> int:
    items = parse_roadmap(roadmap_path)
    item = next((i for i in items if i.id.upper() == item_id.upper()), None)
    if not item:
        return 2
    if item.waiting_on:
        return 1
    cfg = load_config(roadmap_path)
    _detect_fn = resolve_override("detect_installed_clis", detect_installed_clis)
    roles = effective_roles(cfg, _detect_fn())
    stage_models = effective_models(cfg)
    auto_failover = bool(cfg.get("auto_failover", False))
    stages: list[tuple[str, str]] = []
    if roles["planner"] != "none" and not (skip_planner and (roles["builder"] != "none" or roles["tester"] != "none")):
        stages.append(("planner", roles["planner"]))
    if roles["builder"] != "none":
        stages.append(("builder", roles["builder"]))
    if roles["tester"] != "none":
        stages.append(("tester", roles["tester"]))
    if not stages:
        return 1
    start_idx = _resolve_start_index(stages, start_stage)

    repo_root = roadmap_path.resolve().parent
    work_cwd = repo_root
    wt_branch: str | None = None
    if cfg.get("worktrees", True):
        wt_info = ensure_ticket_worktree(repo_root, item.id)
        if wt_info:
            work_cwd, wt_branch = wt_info

    rdir = runs_dir_for(roadmap_path)
    log_path = rdir / f"{item.id}.log"
    _ensure_safe_target(log_path, repo_root)
    rdir.mkdir(parents=True, exist_ok=True)
    plan_path = plan_path_for(roadmap_path, item.id)
    plan_path.parent.mkdir(parents=True, exist_ok=True)
    has_planner = roles["planner"] != "none"
    prompts = _stage_prompts(
        item,
        roadmap_path,
        plan_path,
        has_planner=has_planner,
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
        write_text_atomic(ap, json.dumps(info, indent=2) + "\n", allowed_root=ap.parent)

    _ensure_safe_target(log_path, repo_root)
    try:
        with open(log_path, "ab") as lf:
            if wt_branch:
                lf.write(f"=== Worktree: {work_cwd} (branch {wt_branch}) ===\n".encode("utf-8"))
                lf.flush()
            last_stage_lines: list[str] = []
            max_cost_usd = float(cfg.get("max_cost_usd", 0.0) or 0.0)
            cumulative_cost_usd = 0.0
            last_stage_name = stages[-1][0]
            last_actual_cli = stages[-1][1]
            for idx, (stage_name, cli_name) in enumerate(stages):
                if idx < start_idx:
                    lf.write(
                        f"\n=== Stage {idx + 1}/{len(stages)}: {stage_name.title()} ({cli_name}) skipped (resuming from {stages[start_idx][0].title()}) ===\n".encode("utf-8")
                    )
                    lf.flush()
                    continue
                if max_cost_usd > 0 and cumulative_cost_usd >= max_cost_usd:
                    budget_msg = f"Ticket cost guardrail reached (${cumulative_cost_usd:.4f} >= ${max_cost_usd:.4f}) before {stage_name}."
                    lf.write(f"\n=== {budget_msg} ===\n".encode("utf-8"))
                    lf.flush()
                    record_run_status(
                        roadmap_path,
                        item.id,
                        "failed",
                        stage=stage_name,
                        exit_code=1,
                        message=budget_msg,
                        agent=cli_name,
                    )
                    return 1
                if stage_name in ("builder", "tester") and cfg.get("plan_approval", False) and roles["planner"] != "none" and not _has_plan_approval(roadmap_path, item.id):
                    plan_q = _extract_plan_question(plan_path) or f"Approve this plan for {item.id} so {stage_name.title()} can proceed?"
                    lf.write(f"\n=== Paused before {stage_name.title()}: awaiting human plan approval for {item.id} ===\nQuestion: {plan_q}\n".encode("utf-8"))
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
                disable_stage_skills = (stage_name == "tester") or (stage_name == "builder" and has_planner)
                attempted_clis: list[str] = []
                current_cli = cli_name
                current_model = stage_models.get(stage_name, "")
                failover_from: str | None = None
                while True:
                    attempted_clis.append(current_cli)
                    _cmd_fn = resolve_override("command_for_cli", command_for_cli)
                    if _cmd_fn is command_for_cli:
                        resolved = (
                            _cmd_fn(current_cli, prompts[stage_name], model=current_model, disable_skills=disable_stage_skills, extra_dirs=[plan_path.parent])
                            if current_model
                            else _cmd_fn(current_cli, prompts[stage_name], disable_skills=disable_stage_skills, extra_dirs=[plan_path.parent])
                        )
                    else:
                        resolved = (
                            _cmd_fn(current_cli, prompts[stage_name], model=current_model)
                            if current_model
                            else _cmd_fn(current_cli, prompts[stage_name])
                        )
                    stage_failed = False
                    fail_rc = 1
                    fail_reason = ""
                    if not resolved:
                        lf.write(f"\n=== Stage {idx + 1}/{len(stages)}: {stage_name.title()} ({current_cli}) unavailable ===\n".encode("utf-8"))
                        lf.flush()
                        stage_failed = True
                        fail_rc = 1
                        fail_reason = f"CLI {current_cli} unavailable"
                    else:
                        actual_cli, cmd = resolved
                        last_actual_cli = actual_cli
                        write_active(stage_name, actual_cli, idx)
                        record_run_status(
                            roadmap_path,
                            item.id,
                            "running",
                            stage=stage_name,
                            agent=actual_cli,
                            failover_from=failover_from,
                        )
                        model_tag = f" · {current_model}" if current_model else ""
                        fo_tag = f" [failover from {failover_from}]" if failover_from else ""
                        lf.write(f"\n=== Stage {idx + 1}/{len(stages)}: {stage_name.title()} ({actual_cli}{model_tag}){fo_tag} ===\n".encode("utf-8"))
                        lf.flush()
                        env = os.environ.copy()
                        env["PYTHONUNBUFFERED"] = "1"
                        env["NO_COLOR"] = "1"
                        if wt_branch and (repo_root / "Cargo.toml").exists() and "CARGO_TARGET_DIR" not in env:
                            env["CARGO_TARGET_DIR"] = str(repo_root / "target")
                        stage_t0 = time.monotonic()
                        proc = subprocess.Popen(
                            cmd,
                            cwd=str(work_cwd),
                            stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT,
                            env=env,
                            start_new_session=(os.name != "nt"),
                        )
                        assert proc.stdout is not None
                        timed_out = threading.Event()
                        stage_timeout = int(cfg.get("stage_timeout_sec", 1800) or 0)
                        timer = _start_timeout_timer(proc, stage_timeout, on_fire=timed_out)
                        last_stage_lines = []
                        last_stage_name = stage_name
                        hb_sec = float(cfg.get("heartbeat_sec", 30.0) or 30.0)
                        stage_usage_captured: dict = {}
                        try:
                            rc = _stream_process_output(
                                proc,
                                actual_cli,
                                lf,
                                stage_label=f"{stage_name.title()}: {actual_cli}",
                                stage_timeout=stage_timeout,
                                heartbeat_sec=hb_sec,
                                captured_lines=last_stage_lines,
                                usage_out=stage_usage_captured,
                            )
                        finally:
                            if timer is not None:
                                timer.cancel()
                        stage_elapsed = time.monotonic() - stage_t0
                        if timed_out.is_set():
                            stage_failed = True
                            fail_rc = 124
                            fail_reason = f"{stage_name.title()} timed out after {stage_timeout}s"
                        elif rc != 0:
                            stage_failed = True
                            fail_rc = rc
                            fail_reason = f"{stage_name.title()} exited with code {rc}"
                        else:
                            if isinstance(stage_usage_captured.get("cost_usd"), (int, float)):
                                cumulative_cost_usd += float(stage_usage_captured["cost_usd"])
                            record_run_status(
                                roadmap_path,
                                item.id,
                                "running",
                                stage=stage_name,
                                agent=actual_cli,
                                failover_from=failover_from,
                                duration_sec=stage_elapsed,
                                usage=stage_usage_captured or None,
                            )

                    if not stage_failed:
                        break

                    if auto_failover:
                        _detect_fn = resolve_override("detect_installed_clis", detect_installed_clis)
                        cands = failover_candidates(
                            current_cli,
                            roles,
                            _detect_fn(),
                            tried=set(attempted_clis),
                        )
                        if cands:
                            next_cli = cands[0]
                            lf.write(
                                f"\n=== Stage {stage_name.title()} failed with {current_cli} ({fail_reason}) — Auto-Failover switching to {next_cli} ===\n".encode("utf-8")
                            )
                            lf.flush()
                            try:
                                add_ticket_comment(
                                    roadmap_path,
                                    item.id,
                                    f"Auto-failover: {stage_name.title()} switched from {current_cli} to {next_cli} ({fail_reason})",
                                    author="System",
                                    role="system",
                                    kind="activity",
                                )
                            except Exception:
                                pass
                            failover_from = current_cli
                            current_cli = next_cli
                            current_model = ""
                            continue

                    fail_msg = (
                        f"{stage_name.title()} failed on all agents ({', '.join(attempted_clis)}): {fail_reason}"
                        if len(attempted_clis) > 1
                        else fail_reason
                    )
                    lf.write(f"\n=== Stage {stage_name.title()} failed ({fail_reason}) — stopping pipeline ===\n".encode("utf-8"))
                    lf.flush()
                    record_run_status(
                        roadmap_path,
                        item.id,
                        "failed",
                        stage=stage_name,
                        exit_code=fail_rc,
                        message=fail_msg,
                        agent=current_cli,
                        failover_from=failover_from,
                        duration_sec=locals().get("stage_elapsed"),
                        usage=locals().get("stage_usage_captured") or None,
                    )
                    return fail_rc
            refreshed_items = parse_roadmap(roadmap_path)
            refreshed_it = next((i for i in refreshed_items if i.id.upper() == item.id.upper()), None)
            is_now_done = bool(refreshed_it and refreshed_it.status == "done")
            tail_q = "" if is_now_done else _extract_tail_question(last_stage_lines if stages else [])
            if cfg.get("plan_approval", False) and roles["planner"] != "none" and not _has_plan_approval(roadmap_path, item.id):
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
            elif refreshed_it and refreshed_it.status == "blocked":
                lf.write(f"\n=== Pipeline stopped — {item.id} marked Blocked ===\n".encode("utf-8"))
                lf.flush()
                record_run_status(roadmap_path, item.id, "completed", exit_code=0)
            else:
                def _dirty_file_count() -> int:
                    wt_dir = worktree_path_for(repo_root, item.id)
                    check_dir = wt_dir if (wt_dir.exists() and (wt_dir / ".git").exists()) else repo_root
                    if not is_git_repo(check_dir):
                        return 0
                    st_res = subprocess.run(
                        [git_exe(), "-C", str(check_dir), "status", "--porcelain"],
                        stdout=subprocess.PIPE,
                        stderr=subprocess.DEVNULL,
                        text=True, encoding="utf-8", errors="replace",
                        check=False,
                    )
                    return sum(
                        1 for ln in (st_res.stdout or "").splitlines()
                        if ln.strip() and not is_ignored_worktree_path(ln[3:])
                    )

                dirty_count = _dirty_file_count()
                # One-shot completion guard: if final stage left uncommitted changes without calling finish/blocked/Question,
                # nudge the final-stage CLI once so it either commits & finishes or explicitly marks the ticket blocked.
                if dirty_count > 0 and stages and last_stage_name in ("builder", "tester"):
                    guard_stage, default_guard_cli = stages[-1]
                    guard_cli = last_actual_cli or default_guard_cli
                    guard_model = stage_models.get(guard_stage, "") if guard_cli == default_guard_cli else ""
                    guard_prompt = (
                        f"COMPLETION GUARD for {item.id}: {item.title}\n"
                        f"You exited without calling `roadmap.py finish`, marking `{item.id}` blocked, or asking a `Question:` line.\n"
                        f"There are currently {dirty_count} uncommitted file(s) in the worktree.\n"
                        f"1. If {item.id}'s own tests/lints pass and any other repo test failures are pre-existing and unrelated, commit {item.id}'s changes cleanly now and run:\n"
                        f'   python3 "{ROADMAP_SCRIPT}" finish --id "{item.id}" --summary "<concise summary>" --detail "<deliverable>" --detail "<verification>" "{roadmap_path.resolve()}"\n'
                        f"2. If a real blocker prevents finishing, either mark the ticket blocked:\n"
                        f'   python3 "{ROADMAP_SCRIPT}" set "{item.id}" blocked --reason "<why>" --resolve "<what unblocks it>" "{roadmap_path.resolve()}"\n'
                        f"   OR end your reply with a single plain-English line: Question: <question for the human>\n"
                        "Do NOT exit silently leaving uncommitted files behind.\n"
                    )
                    _cmd_fn = resolve_override("command_for_cli", command_for_cli)
                    if _cmd_fn is command_for_cli:
                        guard_resolved = (
                            _cmd_fn(guard_cli, guard_prompt, model=guard_model, disable_skills=True)
                            if guard_model
                            else _cmd_fn(guard_cli, guard_prompt, disable_skills=True)
                        )
                    else:
                        guard_resolved = (
                            _cmd_fn(guard_cli, guard_prompt, model=guard_model)
                            if guard_model
                            else _cmd_fn(guard_cli, guard_prompt)
                        )
                    if guard_resolved:
                        _, guard_cmd = guard_resolved
                        lf.write(f"\n=== Completion Guard ({guard_stage.title()}: {guard_cli}) — {dirty_count} uncommitted file(s), nudging to finish or block ===\n".encode("utf-8"))
                        lf.flush()
                        g_env = os.environ.copy()
                        g_env["PYTHONUNBUFFERED"] = "1"
                        g_env["NO_COLOR"] = "1"
                        if wt_branch and (repo_root / "Cargo.toml").exists() and "CARGO_TARGET_DIR" not in g_env:
                            g_env["CARGO_TARGET_DIR"] = str(repo_root / "target")
                        g_proc = subprocess.Popen(
                            guard_cmd,
                            cwd=str(work_cwd),
                            env=g_env,
                            stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT,
                            start_new_session=(os.name != "nt"),
                        )
                        g_timeout = int(cfg.get("stage_timeout_sec", 1800) or 0)
                        g_timer = _start_timeout_timer(g_proc, g_timeout)
                        g_lines: list[str] = []
                        try:
                            _stream_process_output(
                                g_proc,
                                guard_cli,
                                lf,
                                stage_label=f"Completion Guard ({guard_stage.title()}: {guard_cli})",
                                stage_timeout=g_timeout,
                                heartbeat_sec=float(cfg.get("heartbeat_sec", 30.0) or 30.0),
                                captured_lines=g_lines,
                            )
                        finally:
                            if g_timer is not None:
                                g_timer.cancel()
                        refreshed_items = parse_roadmap(roadmap_path)
                        refreshed_it = next((i for i in refreshed_items if i.id.upper() == item.id.upper()), None)
                        if refreshed_it and refreshed_it.status == "done":
                            lf.write(f"\n=== Pipeline finished — {item.id} is Done ===\n".encode("utf-8"))
                            lf.flush()
                            record_run_status(roadmap_path, item.id, "completed", exit_code=0)
                            return 0
                        if refreshed_it and refreshed_it.status == "blocked":
                            lf.write(f"\n=== Pipeline stopped — {item.id} marked Blocked ===\n".encode("utf-8"))
                            lf.flush()
                            record_run_status(roadmap_path, item.id, "completed", exit_code=0)
                            return 0
                        guard_q = _extract_tail_question(g_lines)
                        if guard_q:
                            lf.write(f"\n=== Paused: {item.id} needs human approval ===\nQuestion: {guard_q}\n".encode("utf-8"))
                            lf.flush()
                            record_run_status(roadmap_path, item.id, "awaiting_approval", stage=guard_stage, exit_code=0, message="Awaiting human approval", question=guard_q)
                            return 0
                        dirty_count = _dirty_file_count()

                review_msg = (
                    f"Agent stopped without finishing ({dirty_count} uncommitted file{'s' if dirty_count != 1 else ''} in worktree) — check Live Console, commit/resume, or mark Blocked."
                    if dirty_count > 0
                    else "Agent stopped without calling finish — check Live Console, click Run Ticket to resume, or mark Done/Blocked."
                )
                lf.write(f"\n=== Pipeline stopped — {item.id} needs review: {review_msg} ===\n".encode("utf-8"))
                lf.flush()
                record_run_status(
                    roadmap_path,
                    item.id,
                    "needs_review",
                    stage=last_stage_name,
                    exit_code=1 if dirty_count > 0 else 0,
                    message=review_msg,
                    agent=last_actual_cli,
                )
                if dirty_count > 0:
                    return 1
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
    start_stage: str | None = None,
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
        start_idx = _resolve_start_index(stages, start_stage)
        first_stage, first_cli = stages[start_idx]

        repo_root = roadmap_path.resolve().parent
        rdir = runs_dir_for(roadmap_path)
        log_path = rdir / f"{item.id}.log"
        _ensure_safe_target(log_path, repo_root)
        rdir.mkdir(parents=True, exist_ok=True)
        chain_str = " -> ".join(f"{r}:{c}" for r, c in stages)
        log_mode = "ab" if append_log else "wb"
        with open(log_path, log_mode) as lf:
            prefix = "\n" if append_log else ""
            if start_stage and start_idx > 0:
                lf.write(f"{prefix}=== Resuming pipeline from {first_stage.title()} ({chain_str}) for {item.id}: {item.title} ===\n".encode("utf-8"))
            else:
                lf.write(f"{prefix}=== Starting pipeline ({chain_str}) for {item.id}: {item.title} ===\n".encode("utf-8"))

        cmd = [
            sys.executable,
            "-B",
            str(ROADMAP_SCRIPT),
            "_run-ticket",
            item.id,
            str(roadmap_path.resolve()),
        ]
        if skip_planner:
            cmd.append("--skip-planner")
        if start_stage:
            cmd.extend(["--start-stage", first_stage])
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
            "stage_index": start_idx + 1,
            "stage_total": len(stages),
            "agent": first_cli,
            "pid": proc.pid,
            "started_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "log": str(log_path),
            "roles": roles,
        }
        ap = active_run_path_for(roadmap_path, item.id)
        _ensure_safe_target(ap, ap.parent)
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
            write_text_atomic(ap, json.dumps(info, indent=2) + "\n", allowed_root=ap.parent)
        threading.Thread(target=proc.wait, daemon=True).start()
        return info


def resume_ticket(roadmap_path: Path, item_id: str, action: str, message: str) -> dict | None:
    items = parse_roadmap(roadmap_path)
    item = next((i for i in items if i.id.upper() == item_id.upper()), None)
    if not item or item.waiting_on:
        return None
    if item.status != "in_progress":
        with roadmap_lock(roadmap_path):
            set_item_status(roadmap_path, item.id, "in_progress", None, None)
    repo_root = roadmap_path.resolve().parent
    rdir = runs_dir_for(roadmap_path)
    _ensure_safe_target(rdir, repo_root)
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
    safe_note = re.sub(r"[\r\n]+", " ", note).strip()
    fb_path = feedback_path_for(roadmap_path, item.id)
    fb_path.parent.mkdir(parents=True, exist_ok=True)
    _ensure_safe_target(fb_path, fb_path.parent)
    with open(fb_path, "a", encoding="utf-8") as fh:
        fh.write(f"- [{ts}] [{tag}] {safe_note}\n")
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
    _ensure_safe_target(log_path, repo_root)
    with open(log_path, "ab") as lf:
        lf.write(f"\n=== Human {tag}: {note} ===\n".encode("utf-8"))
    # Clear stale active.json if previous process exited
    if active_run_info(roadmap_path) is None:
        ap = rdir / "active.json"
        if ap.exists() and _is_safe_contained_path(ap, repo_root):
            try:
                ap.unlink()
            except OSError:
                pass
    resume_stage = (
        "tester"
        if cur_rs.get("state") == "awaiting_approval" and cur_rs.get("stage") == "tester"
        else None
    )
    _spawn_fn = resolve_override("spawn_agent_for_ticket", spawn_agent_for_ticket)
    if resume_stage:
        return _spawn_fn(roadmap_path, item, append_log=True, start_stage=resume_stage)
    return _spawn_fn(roadmap_path, item, append_log=True)


def _is_owner_gated(item: RoadmapItem) -> bool:
    return any(t.strip().lower() in ("owner-gated", "owner", "manual") for t in (item.tags or []))


def _ticket_declared_files(item: RoadmapItem) -> set[str]:
    """Return normalized file paths declared on a ticket (for parallel conflict avoidance)."""
    sec = _extract_structured_sections(item.title, item.details)
    paths: set[str] = set()
    for raw in sec.get("files") or []:
        p = str(raw).strip().strip("`").split(":")[0].replace("\\", "/").lstrip("./").lower()
        if p:
            paths.add(p)
    return paths


def start_next_ready(
    roadmap_path: Path,
    spawn: bool = False,
    *,
    skip_owner_gated: bool | None = None,
) -> tuple[RoadmapItem | None, dict | None]:
    should_skip_owner = bool(spawn) if skip_owner_gated is None else bool(skip_owner_gated)
    with roadmap_lock(roadmap_path):
        items = parse_roadmap(roadmap_path)
        active_ids = {r.get("id", "").upper() for r in active_runs_info(roadmap_path)}
        statuses = load_run_statuses(roadmap_path)
        paused_states = {"awaiting_approval", "needs_review", "failed", "cancelled"}
        active = next(
            (
                i
                for i in items
                if i.status == "in_progress"
                and not i.waiting_on
                and not (should_skip_owner and _is_owner_gated(i))
                and i.id.upper() not in active_ids
                and (statuses.get(i.id) or {}).get("state") not in paused_states
            ),
            None,
        )
        if active is None:
            # Don't start another ticket if an existing in_progress ticket is running or paused and we're at capacity
            cfg = load_config(roadmap_path)
            max_parallel = clamp_max_parallel(cfg.get("max_parallel", 1)) if cfg.get("worktrees", True) else 1
            in_prog_items = [i for i in items if i.status == "in_progress"]
            if len(in_prog_items) >= max_parallel:
                return None, None
            ready_candidates = [
                i
                for i in items
                if i.status == "todo"
                and not i.waiting_on
                and not (should_skip_owner and _is_owner_gated(i))
            ]
            if not ready_candidates:
                return None, None
            active = ready_candidates[0]
            if max_parallel > 1 and in_prog_items:
                in_prog_files: set[str] = set()
                for ip in in_prog_items:
                    in_prog_files.update(_ticket_declared_files(ip))
                if in_prog_files:
                    disjoint = next(
                        (cand for cand in ready_candidates if not (_ticket_declared_files(cand) & in_prog_files)),
                        None,
                    )
                    if disjoint is not None:
                        active = disjoint
            set_item_status(roadmap_path, active.id, "in_progress", None, None)
    run_info = resolve_override("spawn_agent_for_ticket", spawn_agent_for_ticket)(roadmap_path, active) if spawn else None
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



CHAIN_DELAY_SECONDS = 10


def pending_chain_path_for(roadmap_path: Path) -> Path:
    return user_state_dir_for(roadmap_path) / "runs" / "chain_pending.json"


def load_pending_chain(roadmap_path: Path) -> dict | None:
    state_root = user_state_dir_for(roadmap_path)
    p = pending_chain_path_for(roadmap_path)
    if not p.exists() or not _is_safe_contained_path(p, state_root):
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8", errors="replace"))
        if not isinstance(data, dict) or not data.get("next_id"):
            return None
        start_at = float(data.get("start_at", 0))
        now = time.time()
        # Expire abandoned pending entries more than 120s past their scheduled start
        if start_at > 0 and now > start_at + 120.0:
            try:
                p.unlink()
            except OSError:
                pass
            return None
        rem = max(0, int(round(start_at - now)))
        return {
            "from_id": str(data.get("from_id", "")),
            "next_id": str(data.get("next_id", "")),
            "start_at": start_at,
            "delay_seconds": int(data.get("delay_seconds", CHAIN_DELAY_SECONDS)),
            "remaining_seconds": rem,
        }
    except Exception:
        return None


def check_due_pending_chain(roadmap_path: Path) -> tuple[RoadmapItem | None, dict | None]:
    """If a scheduled Auto-Chain countdown has reached start_at, fire it safely under roadmap_lock."""
    state_root = user_state_dir_for(roadmap_path)
    p = pending_chain_path_for(roadmap_path)
    if not p.exists() or not _is_safe_contained_path(p, state_root):
        return None, None
    try:
        data = json.loads(p.read_text(encoding="utf-8", errors="replace"))
    except Exception:
        return None, None
    if not isinstance(data, dict) or not data.get("next_id"):
        return None, None
    start_at = float(data.get("start_at", 0))
    now = time.time()
    if start_at > 0 and now > start_at + 120.0:
        cancel_pending_chain(roadmap_path)
        return None, None
    if now < start_at:
        return None, None
    from_id = str(data.get("from_id", "")).strip()
    if not load_config(roadmap_path).get("auto_start_chain", False):
        cancel_pending_chain(roadmap_path)
        return None, None
    if not from_id:
        cancel_pending_chain(roadmap_path)
        return None, None
    return start_next_in_chain(roadmap_path, from_id, delay_seconds=0)


def cancel_pending_chain(roadmap_path: Path) -> bool:
    state_root = user_state_dir_for(roadmap_path)
    p = pending_chain_path_for(roadmap_path)
    if p.exists() and _is_safe_contained_path(p, state_root):
        try:
            p.unlink()
            return True
        except OSError:
            return False
    return False


def _spawn_chain_delay_worker(roadmap_path: Path, finished_id: str, next_id: str, delay_seconds: int) -> None:
    cmd = [
        sys.executable,
        "-B",
        str(ROADMAP_SCRIPT),
        "_chain-delay",
        str(roadmap_path.resolve()),
        "--from", finished_id,
        "--next", next_id,
        "--delay", str(delay_seconds),
    ]
    proc = subprocess.Popen(
        cmd,
        cwd=str(roadmap_path.resolve().parent),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        **_detached_popen_kwargs(),
    )
    threading.Thread(target=proc.wait, daemon=True).start()


def run_chain_delay_worker(roadmap_path: Path, finished_id: str, next_id: str, delay_seconds: int = CHAIN_DELAY_SECONDS) -> int:
    deadline = time.time() + max(0, int(delay_seconds))
    while time.time() < deadline:
        cur = load_pending_chain(roadmap_path)
        if not cur or cur.get("next_id", "").upper() != next_id.upper():
            return 0
        if not load_config(roadmap_path).get("auto_start_chain", False):
            cancel_pending_chain(roadmap_path)
            return 0
        time.sleep(min(0.5, max(0.05, deadline - time.time())))
    cur = load_pending_chain(roadmap_path)
    if not cur or cur.get("next_id", "").upper() != next_id.upper():
        return 0
    if not load_config(roadmap_path).get("auto_start_chain", False):
        cancel_pending_chain(roadmap_path)
        return 0
    cancel_pending_chain(roadmap_path)
    start_next_in_chain(roadmap_path, finished_id, delay_seconds=0)
    return 0


def start_next_in_chain(
    roadmap_path: Path,
    finished_id: str,
    *,
    delay_seconds: int = 0,
) -> tuple[RoadmapItem | None, dict | None]:
    """Promote, auto-enrich if bare, and spawn the next ready direct dependent in the same chain."""
    cfg = load_config(roadmap_path)
    max_p = clamp_max_parallel(cfg.get("max_parallel", 1)) if cfg.get("worktrees", True) else 1
    with roadmap_lock(roadmap_path):
        running = active_runs_info(roadmap_path)
        if len(running) >= max_p:
            return None, None
        running_ids = {str(r.get("id", "")).upper() for r in running}
        items = parse_roadmap(roadmap_path)
        fin_u = finished_id.strip().upper()
        nxt = next(
            (
                it for it in items
                if it.status == "todo"
                and not it.waiting_on
                and not _is_owner_gated(it)
                and it.id.upper() not in running_ids
                and any(d.upper() == fin_u for d in it.depends_on)
            ),
            None,
        )
        if not nxt:
            return None, None
        if delay_seconds > 0:
            state_root = user_state_dir_for(roadmap_path)
            cp = pending_chain_path_for(roadmap_path)
            _ensure_safe_target(cp, state_root)
            cp.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "from_id": finished_id,
                "next_id": nxt.id,
                "delay_seconds": int(delay_seconds),
                "start_at": time.time() + int(delay_seconds),
            }
            write_text_atomic(cp, json.dumps(payload, indent=2) + "\n", allowed_root=state_root)
            _spawn_chain_delay_worker(roadmap_path, finished_id, nxt.id, int(delay_seconds))
            return nxt, {"scheduled": True, "delay_seconds": int(delay_seconds), "next_id": nxt.id}
        cancel_pending_chain(roadmap_path)

    # Auto-enrich bare title-only chained tickets before starting (never pauses the chain)
    enrich_note = ""
    try:
        if _is_title_only_item(nxt):
            nxt, enrich_state = auto_enrich_ticket_if_bare(roadmap_path, nxt)
            if enrich_state == "enriched":
                enrich_note = "Auto-enriched bare ticket before starting chain step."
    except Exception:
        pass

    with roadmap_lock(roadmap_path):
        running_now = active_runs_info(roadmap_path)
        if len(running_now) >= max_p:
            return None, None
        cur_items = parse_roadmap(roadmap_path)
        cur_nxt = next((i for i in cur_items if i.id.upper() == nxt.id.upper()), None)
        if not cur_nxt or cur_nxt.status != "todo" or cur_nxt.waiting_on:
            return None, None
        nxt = cur_nxt
        set_item_status(roadmap_path, nxt.id, "in_progress", None)

    if enrich_note:
        try:
            add_ticket_comment(roadmap_path, nxt.id, enrich_note, author="System", role="system", kind="activity")
        except Exception:
            pass

    try:
        run_info = resolve_override("spawn_agent_for_ticket", spawn_agent_for_ticket)(roadmap_path, nxt)
    except Exception as exc:
        run_info = None
        try:
            add_ticket_comment(roadmap_path, nxt.id, f"Auto-Chain spawn failed: {exc}", author="System", role="system", kind="activity")
        except Exception:
            pass
    if not run_info:
        with roadmap_lock(roadmap_path):
            cur_items = parse_roadmap(roadmap_path)
            cur_nxt = next((i for i in cur_items if i.id.upper() == nxt.id.upper()), None)
            if cur_nxt and cur_nxt.status == "in_progress":
                set_item_status(roadmap_path, nxt.id, "todo", None)
        return None, None
    return nxt, run_info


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
                active = next((i for i in items if i.id.upper() == target and i.status not in ("done", "archived")), None)
        else:
            active = next((i for i in items if i.status == "in_progress"), None)
        if not active:
            return None, None
        cfg = load_config(roadmap_path)
        roles = effective_roles(cfg)
        if cfg.get("plan_approval", False) and roles.get("planner", "none") != "none" and not _has_plan_approval(roadmap_path, active.id):
            raise RuntimeError(f"Cannot finish {active.id}: awaiting human plan approval before merge.")
        if _requires_mockup_first(active, cfg) and not _has_human_approval(roadmap_path, active.id):
            raise RuntimeError(f"Cannot finish {active.id}: awaiting human mockup approval before merge.")
        repo_root = roadmap_path.resolve().parent
        merged_ok, merge_err = merge_and_cleanup_worktree(repo_root, active.id)
        if not merged_ok:
            raise RuntimeError(merge_err)
        resolved_sha = sha or git_short_head(repo_root)
        set_item_status(roadmap_path, active.id, "done", resolved_sha, summary, done_details)
        per_ticket_ap = active_run_path_for(roadmap_path, active.id)
        if per_ticket_ap.exists():
            try:
                per_ticket_ap.unlink()
            except OSError:
                pass
        legacy_ap = runs_dir_for(roadmap_path) / "active.json"
        if legacy_ap.exists() and _is_safe_contained_path(legacy_ap, roadmap_path.resolve().parent):
            try:
                ldata = json.loads(legacy_ap.read_text(encoding="utf-8", errors="replace"))
                if not ldata.get("id") or str(ldata.get("id")).upper() == active.id.upper():
                    legacy_ap.unlink()
            except OSError:
                pass
            except Exception:
                pass
        should_push = bool(cfg.get("auto_push"))
    if should_push:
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
    next_started = None
    if cfg.get("auto_start"):
        next_started, _ = ensure_auto_started(roadmap_path)
    elif cfg.get("auto_start_chain"):
        next_started, _ = start_next_in_chain(roadmap_path, active.id, delay_seconds=CHAIN_DELAY_SECONDS)
    return active, next_started


