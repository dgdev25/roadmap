"""Live Kanban + SSE + /commits HTTP server and HTML board renderers (stdlib only)."""

from __future__ import annotations

import base64
import datetime
import hashlib
import hmac
import html
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import re
import secrets
import shutil
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
from dataclasses import asdict
from pathlib import Path

from . import ROADMAP_SCRIPT, SCRIPTS_DIR, resolve_override
from .audit import (
    _audit_renderer_path,
    active_audit_info,
    apply_ticket_enrichments,
    audit_log_path_for,
    cancel_active_audit,
    check_stale_tickets,
    check_stale_tickets_llm,
    delete_all_audit_reports,
    delete_audit_report,
    draft_ticket_enrichments,
    find_thin_tickets,
    get_audit_branch_status,
    import_audit_findings_to_roadmap,
    merge_and_push_audit_branch,
    parse_latest_audit,
    resequence_backlog_dependencies,
    resequence_backlog_llm,
    resolve_audit_md_path,
    run_audit_sequence,
    spawn_audit_task,
)
from .cli_models import (
    git_exe,
    _sanitize_model_id,
    allowed_clis_for_role,
    detect_installed_clis,
    discover_all_models,
    effective_audit_config,
    effective_models,
    effective_roles,
)
from .analytics import compute_analytics
from .commits import get_commit_diff, list_run_commits, summarize_run_commits
from .git_ops import (
    _is_safe_worktree_path,
    auto_commit_and_push_roadmap,
    ensure_roadmap_gitignored,
    git_short_head,
    is_git_repo,
    merge_and_cleanup_worktree,
    worktree_branch_for,
    worktree_path_for,
)
from .parser import (
    RoadmapItem,
    _epic_slug_and_label,
    _extract_blocked_block,
    _extract_completed_block,
    _extract_completed_sha,
    _extract_story,
    _extract_structured_sections,
    add_roadmap_ticket,
    update_roadmap_ticket,
    analyze_dependencies,
    parse_roadmap,
    set_item_status,
)
from .runner import (
    CHAIN_DELAY_SECONDS,
    _detached_popen_kwargs,
    active_run_info,
    active_runs_info,
    add_ticket_comment,
    cancel_active_run,
    cancel_pending_chain,
    check_due_pending_chain,
    ensure_auto_started,
    find_ticket_mockups,
    last_stopped_stage,
    list_worktrees_status,
    load_comment_counts,
    load_pending_chain,
    load_run_statuses,
    load_ticket_comments,
    plan_path_for,
    prune_orphan_worktrees,
    resolve_ticket_mockup,
    resume_ticket,
    server_state_path,
    spawn_agent_for_ticket,
    start_next_in_chain,
)
from .storage import (
    _is_safe_contained_path,
    clamp_max_parallel,
    load_config,
    load_history,
    roadmap_lock,
    runs_dir_for,
    save_config,
    write_text_atomic,
)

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


# --- Content-Security-Policy -------------------------------------------------
# Each served page (board, /commits, /analytics) has exactly one inline <style> and one inline
# <script>; they get a fresh per-response nonce, so no other script can run. The templates set
# many style="..." attributes, several from innerHTML with computed values (bar widths, colours),
# so style-src-attr must stay 'unsafe-inline'; attributes cannot run script. fetch() and
# EventSource only go to the same origin (connect-src 'self').
_CSP_COMMON = "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
# Fallback for any text/html response that does not set its own policy (e.g. send_error pages).
_CSP_FALLBACK_HTML = f"default-src 'none'; {_CSP_COMMON}"
_INLINE_BLOCK_RE = re.compile(r"<(script|style)>(.*?)</\1>", re.S | re.I)


def _new_csp_nonce() -> str:
    return secrets.token_urlsafe(18)


def _page_csp(nonce: str) -> str:
    n = f"'nonce-{nonce}'"
    return (
        f"default-src 'none'; script-src {n}; style-src {n}; style-src-elem {n}; "
        f"style-src-attr 'unsafe-inline'; connect-src 'self'; {_CSP_COMMON}"
    )


def _with_csp_nonce(html_str: str, nonce: str) -> str:
    """Add nonce="..." to the page's bare <script> and <style> opening tags."""
    return re.sub(r"<(script|style)>", lambda m: f'<{m.group(1)} nonce="{nonce}">', html_str)


def _hashed_inline_csp(html_str: str) -> str:
    """Policy for a static HTML file: allow exactly its own inline <script>/<style> blocks by hash."""
    hashes: dict[str, list[str]] = {"script": [], "style": []}
    # Browsers turn CRLF into LF before hashing, and Python writes CRLF files on Windows.
    html_str = html_str.replace("\r\n", "\n").replace("\r", "\n")
    for m in _INLINE_BLOCK_RE.finditer(html_str):
        digest = base64.b64encode(hashlib.sha256(m.group(2).encode("utf-8")).digest()).decode("ascii")
        hashes[m.group(1).lower()].append(f"'sha256-{digest}'")
    script_src = " ".join(hashes["script"]) or "'none'"
    style_src = " ".join(hashes["style"]) or "'none'"
    return (
        f"sandbox allow-scripts; default-src 'none'; script-src {script_src}; style-src {style_src}; style-src-elem {style_src}; "
        f"style-src-attr 'unsafe-inline'; {_CSP_COMMON}"
    )


_BOARD_CACHE_LOCK = threading.Lock()
_CLI_CACHE: dict[str, tuple[float, list[str]]] = {}
_COMMIT_SUMMARY_CACHE: dict[str, tuple[float, tuple, dict]] = {}


def _cached_installed_clis() -> list[str]:
    path_env = os.environ.get("PATH", "")
    now = time.monotonic()
    with _BOARD_CACHE_LOCK:
        hit = _CLI_CACHE.get(path_env)
        if hit and (now - hit[0]) < 10.0:
            return list(hit[1])
    found = detect_installed_clis()
    with _BOARD_CACHE_LOCK:
        _CLI_CACHE.clear()
        _CLI_CACHE[path_env] = (now, list(found))
    return found


def _git_state_sig(repo_root: Path) -> tuple[int, int]:
    head_ns = 0
    refs_ns = 0
    try:
        head_p = repo_root / ".git" / "HEAD"
        if head_p.exists():
            head_ns = head_p.stat().st_mtime_ns
        refs_p = repo_root / ".git" / "refs" / "heads"
        if refs_p.exists():
            refs_ns = refs_p.stat().st_mtime_ns
    except OSError:
        pass
    return (head_ns, refs_ns)


def _cached_commit_summary(repo_root: Path, items: list[RoadmapItem]) -> dict:
    key = str(repo_root)
    sig = (_git_state_sig(repo_root), tuple((it.id, it.status) for it in items))
    now = time.monotonic()
    with _BOARD_CACHE_LOCK:
        hit = _COMMIT_SUMMARY_CACHE.get(key)
        if hit and hit[1] == sig and (now - hit[0]) < 5.0:
            return hit[2]
    summary = summarize_run_commits(repo_root, items)
    with _BOARD_CACHE_LOCK:
        _COMMIT_SUMMARY_CACHE[key] = (now, sig, summary)
    return summary


def build_board_state(
    items: list[RoadmapItem],
    project_name: str,
    roadmap_path: Path,
    api_token: str | None = None,
    startup_stale: dict | None = None,
) -> tuple[list[dict], dict, str]:
    hist = load_history(roadmap_path)
    run_statuses = load_run_statuses(roadmap_path)
    comment_counts = load_comment_counts(roadmap_path)
    enriched = []
    for it in items:
        epic_id, epic_label = _epic_slug_and_label(it.section)
        comp_sum, comp_bullets, overview_details = _extract_completed_block(it.details)
        blk_reason, blk_resolve, overview_details = _extract_blocked_block(overview_details)
        row = asdict(it)
        row["epic"] = epic_id
        row["epicLabel"] = epic_label
        row["details"] = overview_details
        structured = _extract_structured_sections(it.title, overview_details)
        row["display_title"] = structured["display_title"]
        row["story"] = structured["story"] if structured["is_user_story"] else _extract_story(overview_details)
        row["is_user_story"] = structured["is_user_story"]
        row["technical_context"] = structured["technical_context"]
        row["repro"] = structured["repro"]
        row["files"] = structured["files"]
        row["verify"] = structured["verify"]
        row["guardrails"] = structured["guardrails"]
        row["criteria"] = structured["criteria"]
        miss_fields = []
        if it.status not in ("done", "archived"):
            if not structured["is_user_story"]:
                miss_fields.append("Story")
            if not structured["technical_context"]:
                miss_fields.append("Technical Context")
            if not structured["files"]:
                miss_fields.append("Files")
            if not structured["verify"]:
                miss_fields.append("Verify")
        row["missing_fields"] = miss_fields
        row["needs_enrichment"] = bool(it.status not in ("done", "archived") and ("Story" in miss_fields or len(miss_fields) >= 2))
        row["completed_summary"] = comp_sum
        row["completed_details"] = comp_bullets
        row["blocked_reason"] = blk_reason
        row["blocked_resolve"] = blk_resolve
        row["branch"] = worktree_branch_for(it.id)
        row["comment_count"] = comment_counts.get(it.id.upper(), 0)
        row["completed_sha"] = _extract_completed_sha(comp_sum)
        row["completed_at"] = hist.get(it.id.upper()) or _extract_completed_date(comp_sum)
        row["run_status"] = run_statuses.get(it.id.upper())
        enriched.append(row)

    cfg = load_config(roadmap_path)
    installed = _cached_installed_clis()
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
        "auto_start_chain": bool(cfg.get("auto_start_chain", False)),
        "pending_chain": load_pending_chain(roadmap_path),
        "worktrees": bool(cfg.get("worktrees", True)),
        "plan_approval": bool(cfg.get("plan_approval", False)),
        "mockup_first": bool(cfg.get("mockup_first", True)),
        "auto_push": bool(cfg.get("auto_push", False)),
        "auto_failover": bool(cfg.get("auto_failover", False)),
        "check_stale_on_startup": bool(cfg.get("check_stale_on_startup", False)),
        "startup_stale": startup_stale,
        "max_parallel": clamp_max_parallel(cfg.get("max_parallel", 1)),
        "stage_timeout_sec": max(0, int(cfg.get("stage_timeout_sec", 1800) or 0)),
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
        "commit_summary": _cached_commit_summary(roadmap_path.resolve().parent, items),
    }
    fp_payload = json.dumps(
        {
            "items": enriched,
            "auto_start": meta["auto_start"],
            "auto_start_chain": meta["auto_start_chain"],
            "pending_chain": meta["pending_chain"],
            "worktrees": meta["worktrees"],
            "plan_approval": meta["plan_approval"],
            "auto_failover": meta["auto_failover"],
            "check_stale_on_startup": meta["check_stale_on_startup"],
            "startup_stale_count": int((startup_stale or {}).get("stale_count", 0)),
            "startup_stale_checked_at": (startup_stale or {}).get("checked_at"),
            "active_run": meta["active_run"],
            "active_runs": meta["active_runs"],
            "audit_running": meta["audit_running"],
            "mockup_first": meta["mockup_first"],
            "auto_push": meta["auto_push"],
            "max_parallel": meta["max_parallel"],
            "stage_timeout_sec": meta["stage_timeout_sec"],
            "models": meta["models"],
            "audit": meta["audit"],
            "roles": meta["roles"],
            "installed_clis": meta["installed_clis"],
            "commit_summary": meta["commit_summary"],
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
    startup_stale: dict | None = None,
    *,
    precomputed_state: tuple[list[dict], dict, str] | None = None,
) -> str:
    if precomputed_state is not None:
        enriched, base_meta, now_str = precomputed_state
        meta = dict(base_meta)
        meta["api_token"] = api_token
    else:
        enriched, meta, now_str = build_board_state(
            items,
            project_name,
            roadmap_path,
            api_token=api_token,
            startup_stale=startup_stale,
        )
    items_json = _safe_json_for_html(enriched)
    meta_json = _safe_json_for_html(meta)

    tpl_path = SCRIPTS_DIR / "board_template.html"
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


def render_commits_html(project_name: str, api_token: str | None = None) -> str:
    tpl_path = SCRIPTS_DIR / "commits_template.html"
    tpl = tpl_path.read_text(encoding="utf-8")
    meta_json = _safe_json_for_html({"project_name": project_name, "api_token": api_token})
    replacements = {
        "__PROJECT_NAME__": html.escape(project_name),
        "__META_JSON__": meta_json,
    }
    return re.sub(
        r"__(?:PROJECT_NAME|META_JSON)__",
        lambda m: replacements[m.group(0)],
        tpl,
    )


def render_analytics_html(project_name: str, api_token: str | None = None) -> str:
    tpl_path = SCRIPTS_DIR / "analytics_template.html"
    tpl = tpl_path.read_text(encoding="utf-8")
    meta_json = _safe_json_for_html({"project_name": project_name, "api_token": api_token})
    replacements = {
        "__PROJECT_NAME__": html.escape(project_name),
        "__META_JSON__": meta_json,
    }
    return re.sub(
        r"__(?:PROJECT_NAME|META_JSON)__",
        lambda m: replacements[m.group(0)],
        tpl,
    )


def render_audit_page_html(project_name: str, api_token: str | None = None) -> str:
    tpl_path = SCRIPTS_DIR / "audit_template.html"
    tpl = tpl_path.read_text(encoding="utf-8")
    meta_json = _safe_json_for_html({"project_name": project_name, "api_token": api_token})
    replacements = {
        "__PROJECT_NAME__": html.escape(project_name),
        "__META_JSON__": meta_json,
    }
    return re.sub(
        r"__(?:PROJECT_NAME|META_JSON)__",
        lambda m: replacements[m.group(0)],
        tpl,
    )


def write_board_atomic(board_path: Path, html_str: str) -> None:
    if board_path.parent.name == ".roadmap":
        ensure_roadmap_gitignored(board_path.parent.parent)
    write_text_atomic(board_path, html_str, allowed_root=board_path.parent)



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


# Request bodies larger than this are not drained after the response (the API never needs them).
_MAX_DRAIN_BYTES = 1024 * 1024


def drain_unread_body(rfile, content_length: str | None, consumed: int, connection=None) -> int:
    """Read the part of a request body the handler did not consume; return how many bytes were read.

    Closing a socket with unread received data makes the OS send a TCP RST, and macOS then discards
    the response the client has not read yet (e.g. /api/restart, /api/shutdown, and every
    early-rejected POST). Drain up to _MAX_DRAIN_BYTES; beyond that, just close.
    """
    try:
        length = int(content_length or 0)
    except ValueError:
        return 0
    remaining = min(length, _MAX_DRAIN_BYTES) - consumed
    drained = 0
    if remaining <= 0:
        return 0
    try:
        if connection is not None:
            connection.settimeout(2.0)
        while remaining > 0:
            chunk = rfile.read(min(remaining, 65536))
            if not chunk:
                break
            remaining -= len(chunk)
            drained += len(chunk)
    except OSError:
        pass
    return drained


class _BoardHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer without the reverse-DNS lookup in server_bind.

    HTTPServer.server_bind calls socket.getfqdn(host), which can block for many seconds on macOS
    (mDNS lookups) while the socket is bound but not yet serving. The name is never used here.
    """

    def server_bind(self) -> None:
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = str(host)
        self.server_port = port


def _merge_ticket_worktree_if_present(repo_root: Path, item_id: str) -> tuple[bool, str, str]:
    """Merge and clean up a ticket's worktree branch if it exists. Returns (ok, merged_branch, error)."""
    branch_name = worktree_branch_for(item_id)
    had_branch = is_git_repo(repo_root) and (
        worktree_path_for(repo_root, item_id).exists()
        or subprocess.run(
            [git_exe(), "-C", str(repo_root), "show-ref", "--verify", "--quiet", f"refs/heads/{branch_name}"],
            check=False,
        ).returncode == 0
    )
    if not had_branch:
        return True, "", ""
    merged_ok, merge_err = merge_and_cleanup_worktree(repo_root, item_id, auto_commit=True)
    if not merged_ok:
        return False, "", merge_err
    return True, branch_name, ""


def serve_board(roadmap_path: Path, port: int, should_open: bool) -> int:
    if roadmap_path.is_symlink():
        print(f"Refusing to serve symlinked ROADMAP.md: {roadmap_path}", file=sys.stderr)
        return 1
    repo_root = roadmap_path.resolve().parent
    board_path = repo_root / ".roadmap" / "board.html"
    session_token = secrets.token_urlsafe(32)
    allowed_origins = {f"http://127.0.0.1:{port}", f"http://localhost:{port}"}
    allowed_hosts = {f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}"}
    stop_event = threading.Event()
    restart_requested = threading.Event()

    last_written_fp: list[str | None] = [None]
    last_state_ref: list[tuple[list[dict], dict] | None] = [None]
    startup_stale_ref: list[dict | None] = [None]
    audit_html_cache: dict[str, tuple[tuple[int, int], bytes, str]] = {}
    audit_html_lock = threading.Lock()
    if load_config(roadmap_path).get("check_stale_on_startup", False):
        try:
            startup_stale_ref[0] = check_stale_tickets(roadmap_path)
        except Exception:
            startup_stale_ref[0] = None

    def regenerate(*, include_token: bool = False, force_write: bool = False) -> str:
        items = parse_roadmap(roadmap_path)
        enriched, meta, now_str = build_board_state(
            items,
            repo_root.name,
            roadmap_path,
            api_token=None,
            startup_stale=startup_stale_ref[0],
        )
        fp = meta.get("fingerprint")
        last_state_ref[0] = (enriched, meta)
        state = (enriched, meta, now_str)
        if force_write or fp != last_written_fp[0] or not board_path.exists():
            static_html = render_board_html(
                items,
                repo_root.name,
                roadmap_path,
                api_token=None,
                startup_stale=startup_stale_ref[0],
                precomputed_state=state,
            )
            write_board_atomic(board_path, static_html)
            last_written_fp[0] = fp
            if not include_token:
                return static_html
        if include_token:
            return render_board_html(
                items,
                repo_root.name,
                roadmap_path,
                api_token=session_token,
                startup_stale=startup_stale_ref[0],
                precomputed_state=state,
            )
        return board_path.read_text(encoding="utf-8")

    auto_start_lock = threading.Lock()

    def maybe_auto_start() -> None:
        if not auto_start_lock.acquire(blocking=False):
            return
        try:
            try:
                ensure_auto_started(roadmap_path)
            except Exception as exc:
                sys.stderr.write(f"[roadmap] auto-start error: {exc}\n")
            try:
                started_chain, _ = check_due_pending_chain(roadmap_path)
                if started_chain:
                    regenerate()
            except Exception as exc:
                sys.stderr.write(f"[roadmap] auto-chain error: {exc}\n")
        finally:
            auto_start_lock.release()

    def _chain_watchdog() -> None:
        while not stop_event.wait(1.0):
            try:
                if load_pending_chain(roadmap_path):
                    maybe_auto_start()
            except Exception:
                pass

    threading.Thread(target=_chain_watchdog, daemon=True).start()

    maybe_auto_start()
    regenerate(force_write=True)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: object) -> None:
            return

        # Track the headers of the current response so end_headers() can guarantee that every
        # text/html response carries a Content-Security-Policy (including send_error pages).
        def send_response(self, code: int, message: str | None = None) -> None:
            self._resp_ctype = ""
            self._resp_has_csp = False
            super().send_response(code, message)

        def send_header(self, keyword: str, value: str) -> None:
            k = keyword.lower()
            if k == "content-type":
                self._resp_ctype = value.strip().lower()
            elif k == "content-security-policy":
                self._resp_has_csp = True
            super().send_header(keyword, value)

        def end_headers(self) -> None:
            if getattr(self, "_resp_ctype", "").startswith("text/html") and not getattr(self, "_resp_has_csp", False):
                super().send_header("Content-Security-Policy", _CSP_FALLBACK_HTML)
            super().end_headers()

        def _send_page(self, html_str: str) -> None:
            nonce = _new_csp_nonce()
            body = _with_csp_nonce(html_str, nonce).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Security-Policy", _page_csp(nonce))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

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
            self._body_consumed = getattr(self, "_body_consumed", 0) + len(raw)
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

        def _stream_sse_log(self, lp: Path, status_fn) -> None:
            if not _is_safe_contained_path(lp, repo_root):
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
                if size > 65536:
                    offset = size - 65536
                    mid_file_seek = True
            last_status_key = None
            idle_ticks = 0
            while not stop_event.is_set():
                running_here, status_key, status_payload = status_fn(lp)
                if status_key != last_status_key:
                    if not send_sse("status", status_payload):
                        break
                    last_status_key = status_key
                if lp.exists():
                    size = lp.stat().st_size
                    if size < offset:
                        offset = 0
                        mid_file_seek = False
                    if size > offset:
                        skipped_bytes = 0
                        max_chunk = 262144
                        if size - offset > max_chunk:
                            skipped_bytes = (size - offset) - max_chunk
                            offset = size - max_chunk
                            mid_file_seek = True
                        with open(lp, "rb") as fh:
                            fh.seek(offset)
                            chunk = fh.read(size - offset)
                        if mid_file_seek and b"\n" in chunk:
                            chunk = chunk.split(b"\n", 1)[1]
                        mid_file_seek = False
                        offset = size
                        batch = chunk.decode("utf-8", errors="replace").splitlines()
                        if skipped_bytes > 0:
                            batch.insert(0, f"... ({skipped_bytes // 1024} KiB of earlier log burst omitted) ...")
                        if len(batch) > 600:
                            batch = [f"... ({len(batch) - 600} earlier lines omitted) ..."] + batch[-600:]
                        if batch:
                            if not send_sse("batch", {"lines": batch, "last_activity_at": int(lp.stat().st_mtime)}):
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

        def do_GET(self) -> None:
            if not self._validate_host():
                return
            path = self.path.split("?")[0]
            if path.startswith("/api/"):
                sfs = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
                if sfs and sfs not in ("same-origin", "none"):
                    self._send_json(403, {"ok": False, "code": "cross_site", "error": f"Forbidden cross-site API request ({sfs})"})
                    return
            if path == "/health":
                self._send_json(200, {"ok": True, "roadmap": str(roadmap_path.resolve()), "pid": os.getpid()})
            elif path == "/api/state":
                maybe_auto_start()
                items = parse_roadmap(roadmap_path)
                enriched, meta, _ = build_board_state(
                    items,
                    repo_root.name,
                    roadmap_path,
                    api_token=None,
                    startup_stale=startup_stale_ref[0],
                )
                meta.pop("api_token", None)
                self._send_json(200, {"items": enriched, "meta": meta, "fingerprint": meta.get("fingerprint")})
            elif path == "/api/worktrees":
                self._send_json(200, {"ok": True, "worktrees": list_worktrees_status(roadmap_path)})
            elif path == "/api/models":
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                force = qs.get("refresh", ["0"])[0] in ("1", "true", "yes")
                self._send_json(200, discover_all_models(detect_installed_clis(), force_refresh=force))
            elif path == "/api/audit/latest":
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                rel_file = (qs.get("file") or [""])[0].strip() or None
                latest = parse_latest_audit(roadmap_path, rel_file=rel_file)
                latest["active"] = active_audit_info(roadmap_path)
                latest["audit_branch"] = get_audit_branch_status(roadmap_path)
                self._send_json(200, latest)
            elif path == "/api/audit/html":
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                download = qs.get("download", ["0"])[0] in ("1", "true", "yes")
                rel_file = (qs.get("file") or [""])[0].strip() or None
                latest_md = resolve_audit_md_path(roadmap_path, rel_file)
                if latest_md:
                    hp = latest_md.with_suffix(".html")
                    body: bytes | None = None
                    csp_hdr: str | None = None
                    renderer = _audit_renderer_path()
                    if renderer.exists() and _is_safe_contained_path(latest_md, repo_root):
                        cache_key = str(latest_md.resolve())
                        try:
                            st = latest_md.stat()
                            sig = (st.st_mtime_ns, st.st_size)
                        except OSError:
                            sig = None
                        if sig is not None:
                            with audit_html_lock:
                                cached = audit_html_cache.get(cache_key)
                                if cached and cached[0] == sig:
                                    body, csp_hdr = cached[1], cached[2]
                        if body is None:
                            try:
                                with tempfile.TemporaryDirectory(prefix="roadmap-audit-html-") as td:
                                    out_html = Path(td).resolve() / (re.sub(r"[^A-Za-z0-9._-]+", "-", hp.name) or "audit-report.html")
                                    res = subprocess.run(
                                        [sys.executable, str(renderer), str(latest_md), "--out", str(out_html)],
                                        cwd=str(repo_root),
                                        stdout=subprocess.DEVNULL,
                                        stderr=subprocess.DEVNULL,
                                        timeout=20,
                                        check=False,
                                    )
                                    if res.returncode == 0 and out_html.exists() and not out_html.is_symlink():
                                        body = out_html.read_bytes()
                                        csp_hdr = _hashed_inline_csp(body.decode("utf-8", "replace"))
                                        if sig is not None:
                                            with audit_html_lock:
                                                audit_html_cache[cache_key] = (sig, body, csp_hdr)
                            except Exception:
                                body = None
                    if body is not None:
                        self.send_response(200)
                        self.send_header("Content-Type", "text/html; charset=utf-8")
                        self.send_header("Content-Length", str(len(body)))
                        self.send_header("Content-Security-Policy", csp_hdr or _hashed_inline_csp(body.decode("utf-8", "replace")))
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
                def _audit_status(lp: Path) -> tuple[bool, object, dict]:
                    act = active_audit_info(roadmap_path)
                    running_here = bool(act)
                    return (
                        running_here,
                        (running_here, act.get("pid") if act else None),
                        {
                            "running": running_here,
                            "active": act,
                            "last_activity_at": int(lp.stat().st_mtime) if lp.exists() else None,
                        },
                    )
                self._stream_sse_log(audit_log_path_for(roadmap_path), _audit_status)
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
                    if wt.exists() and _is_safe_worktree_path(repo_root, wt):
                        source = f"worktree:{worktree_branch_for(tid)}"
                        st = subprocess.run([git_exe(), "-C", str(wt), "diff", "--stat", "HEAD"], capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)
                        log_diff = subprocess.run([git_exe(), "-C", str(repo_root), "diff", "--stat", f"HEAD...{worktree_branch_for(tid)}"], capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)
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
                                sh = subprocess.run([git_exe(), "-C", str(repo_root), "show", "--stat", "--oneline", sha], capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)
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
                def _run_status(lp: Path) -> tuple[bool, object, dict]:
                    act = active_run_info(roadmap_path, item_id=tid)
                    running_here = bool(act and act.get("id", "").upper() == tid.upper())
                    return (
                        running_here,
                        (running_here, act.get("stage") if running_here else None, act.get("agent") if running_here else None, act.get("pid") if running_here else None),
                        {
                            "running": running_here,
                            "active": act if running_here else None,
                            "mockups": find_ticket_mockups(repo_root, tid),
                            "last_activity_at": int(lp.stat().st_mtime) if lp.exists() else None,
                        },
                    )
                self._stream_sse_log(rdir / f"{tid}.log", _run_status)
            elif path in ("/", "/board.html"):
                self._send_page(regenerate(include_token=True))
            elif path in ("/commits", "/commits.html"):
                self._send_page(render_commits_html(repo_root.name, api_token=session_token))
            elif path in ("/analytics", "/analytics.html"):
                self._send_page(render_analytics_html(repo_root.name, api_token=session_token))
            elif path in ("/audit", "/audit.html"):
                self._send_page(render_audit_page_html(repo_root.name, api_token=session_token))
            elif path == "/api/analytics":
                qs = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
                rng = (qs.get("range") or ["14d"])[0].strip() or "14d"
                items = parse_roadmap(roadmap_path)
                cfg = load_config(roadmap_path)
                installed = detect_installed_clis()
                roles = effective_roles(cfg, installed)
                roles["auditor"] = effective_audit_config(cfg, installed).get("cli", "none")
                payload = compute_analytics(
                    roadmap_path,
                    items,
                    load_run_statuses(roadmap_path),
                    roles,
                    range_key=rng,
                )
                self._send_json(200, payload)
            elif path == "/api/commits":
                qs = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
                tid_q = (qs.get("ticket") or [""])[0].strip() or None
                items = parse_roadmap(roadmap_path)
                payload = list_run_commits(
                    roadmap_path,
                    items,
                    active_runs_info(roadmap_path),
                    _extract_completed_sha,
                    ticket_id=tid_q,
                )
                self._send_json(200, payload)
            elif path == "/api/commits/diff":
                qs = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
                sha_q = (qs.get("sha") or [""])[0].strip()
                file_q = (qs.get("file") or [""])[0].strip() or None
                res = get_commit_diff(repo_root, sha_q, file_q)
                self._send_json(200 if res.get("ok") else 400, res)
            else:
                self.send_response(404)
                self.end_headers()

        def do_POST(self) -> None:
            self._body_consumed = 0
            try:
                self._do_post()
            finally:
                self._drain_request_body()

        def _drain_request_body(self) -> None:
            drain_unread_body(self.rfile, self.headers.get("Content-Length"),
                              getattr(self, "_body_consumed", 0), self.connection)

        def _do_post(self) -> None:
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
            elif path == "/api/commits/merge":
                payload, ok = self._read_json_body(4096)
                tid = str((payload or {}).get("id", "")).strip()
                req_branch = str((payload or {}).get("branch", "")).strip()
                mark_done = bool((payload or {}).get("mark_done", False))
                done_summary = str((payload or {}).get("summary", "")).strip() or "Merged worktree branch from /commits."
                if not ok or not tid or not re.match(r"^[A-Za-z0-9._-]+$", tid):
                    self._send_json(400, {"ok": False, "error": "Invalid ticket ID"})
                    return
                marked_done = False
                if req_branch.startswith("audit/run-") or tid.upper().startswith("AUDIT-RUN-"):
                    audit_branch = req_branch if req_branch.startswith("audit/run-") else ("audit/run-" + tid[len("AUDIT-RUN-"):].lower())
                    res = merge_and_push_audit_branch(roadmap_path, branch=audit_branch, push=False)
                    if not res.get("ok"):
                        self._send_json(409, {"ok": False, "error": res.get("error", "Audit branch merge failed")})
                        return
                else:
                    with roadmap_lock(roadmap_path):
                        merged_ok, merge_err = merge_and_cleanup_worktree(repo_root, tid)
                        if not merged_ok:
                            self._send_json(409, {"ok": False, "error": merge_err})
                            return
                        if mark_done:
                            try:
                                marked_done = bool(set_item_status(roadmap_path, tid, "done", git_short_head(repo_root), done_summary))
                            except RuntimeError as exc:
                                self._send_json(409, {"ok": False, "error": str(exc)})
                                return
                regenerate()
                self._send_json(200, {"ok": True, "id": tid, "head": git_short_head(repo_root), "marked_done": marked_done})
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
                if "auto_failover" in incoming:
                    updates["auto_failover"] = bool(incoming.get("auto_failover"))
                if "check_stale_on_startup" in incoming:
                    updates["check_stale_on_startup"] = bool(incoming.get("check_stale_on_startup"))
                if "auto_start_chain" in incoming:
                    updates["auto_start_chain"] = bool(incoming.get("auto_start_chain"))
                    if not updates["auto_start_chain"]:
                        cancel_pending_chain(roadmap_path)
                if "max_parallel" in incoming:
                    updates["max_parallel"] = clamp_max_parallel(incoming.get("max_parallel"))
                if "stage_timeout_sec" in incoming:
                    try:
                        t_val = int(incoming.get("stage_timeout_sec"))
                    except (TypeError, ValueError):
                        t_val = 1800
                    updates["stage_timeout_sec"] = max(0, min(86400, t_val))
                if "max_cost_usd" in incoming:
                    try:
                        updates["max_cost_usd"] = round(max(0.0, float(incoming.get("max_cost_usd"))), 4)
                    except (TypeError, ValueError):
                        pass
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
                    if str(ain.get("depth", "")).strip().lower() in ("quick", "standard", "deep"):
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
                    "stage_timeout_sec": max(0, int(saved.get("stage_timeout_sec", 1800) or 0)),
                    "plan_approval": bool(saved.get("plan_approval", False)),
                    "mockup_first": bool(saved.get("mockup_first", True)),
                    "auto_push": bool(saved.get("auto_push", False)),
                    "auto_failover": bool(saved.get("auto_failover", False)),
                    "check_stale_on_startup": bool(saved.get("check_stale_on_startup", False)),
                    "auto_start_chain": bool(saved.get("auto_start_chain", False)),
                    "installed_clis": installed,
                })
            elif path == "/api/tickets/add":
                incoming, ok = self._read_json_body(16384)
                if not ok or incoming is None:
                    self._send_json(400, {"ok": False, "error": "Invalid JSON body"})
                    return
                raw_files = incoming.get("files")
                res = add_roadmap_ticket(
                    roadmap_path,
                    str(incoming.get("title") or ""),
                    epic=str(incoming.get("epic") or "").strip() or None,
                    depends=incoming.get("depends") if isinstance(incoming.get("depends"), list) else ([str(incoming.get("depends"))] if incoming.get("depends") else []),
                    tags=incoming.get("tags") if isinstance(incoming.get("tags"), list) else ([str(incoming.get("tags"))] if incoming.get("tags") else []),
                    parked=bool(incoming.get("parked", False)),
                    notes=str(incoming.get("notes") or "").strip() or None,
                    story=str(incoming.get("story") or "").strip() or None,
                    technical_context=str(incoming.get("technical_context") or "").strip() or None,
                    files=[str(x) for x in raw_files] if isinstance(raw_files, list) else None,
                    verify=str(incoming.get("verify") or "").strip() or None,
                    guardrails=str(incoming.get("guardrails") or "").strip() or None,
                )
                if not res.get("ok"):
                    self._send_json(400, res)
                    return
                regenerate()
                if last_state_ref[0] is not None:
                    enriched, meta = last_state_ref[0]
                    meta = {k: v for k, v in meta.items() if k != "api_token"}
                else:
                    items = parse_roadmap(roadmap_path)
                    enriched, meta, _ = build_board_state(
                        items,
                        repo_root.name,
                        roadmap_path,
                        api_token=None,
                        startup_stale=startup_stale_ref[0],
                    )
                    meta.pop("api_token", None)
                self._send_json(200, {**res, "state": {"items": enriched, "meta": meta, "fingerprint": meta.get("fingerprint")}})
            elif path == "/api/worktrees/prune":
                incoming, _ = self._read_json_body(2048, allow_empty=True)
                force = bool((incoming or {}).get("force", False))
                removed = prune_orphan_worktrees(roadmap_path, force=force)
                regenerate()
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "removed": removed,
                        "count": len(removed),
                        "worktrees": list_worktrees_status(roadmap_path),
                    },
                )
            elif path == "/api/resequence":
                incoming, _ = self._read_json_body(4096, allow_empty=True)
                incoming = incoming or {}
                mode = str(incoming.get("mode", "deterministic")).strip().lower()
                res = (
                    resequence_backlog_llm(roadmap_path)
                    if mode == "llm"
                    else resequence_backlog_dependencies(roadmap_path)
                )
                regenerate()
                self._send_json(200 if res.get("ok") else 400, res)
            elif path == "/api/check-stale":
                incoming, _ = self._read_json_body(4096, allow_empty=True)
                incoming = incoming or {}
                mode = str(incoming.get("mode", "deterministic")).strip().lower()
                res = (
                    check_stale_tickets_llm(roadmap_path)
                    if mode == "llm"
                    else check_stale_tickets(roadmap_path)
                )
                startup_stale_ref[0] = res
                self._send_json(200 if res.get("ok") else 400, res)
            elif path == "/api/check-stale/apply":
                incoming, ok = self._read_json_body(32768)
                if not ok or not isinstance(incoming, dict) or not isinstance(incoming.get("tickets"), list):
                    self._send_json(400, {"ok": False, "error": "Invalid JSON body; expected {\"tickets\": [...]}"})
                    return
                action = str(incoming.get("action", "done")).strip().lower()
                if action not in ("done", "archive"):
                    action = "done"
                marked: list[str] = []
                errors: list[dict] = []
                with roadmap_lock(roadmap_path):
                    items_now = parse_roadmap(roadmap_path)
                    by_id = {i.id.upper(): i for i in items_now}
                    for raw_t in incoming["tickets"]:
                        if isinstance(raw_t, str):
                            tid = raw_t.strip()
                            sha = None
                            summary = "Marked done via stale check."
                        elif isinstance(raw_t, dict):
                            tid = str(raw_t.get("id", "")).strip()
                            sha_raw = str(raw_t.get("sha") or "").strip()
                            sha = sha_raw if re.fullmatch(r"[0-9a-fA-F]{6,40}", sha_raw) else None
                            summary = str(raw_t.get("summary") or "").strip() or "Marked done via stale check."
                        else:
                            continue
                        if not tid:
                            continue
                        match_it = by_id.get(tid.upper())
                        if not match_it:
                            errors.append({"id": tid, "error": f"Ticket '{tid}' not found"})
                            continue
                        if action == "archive":
                            if match_it.status == "archived":
                                continue
                            try:
                                updated = set_item_status(roadmap_path, match_it.id, "archived", None)
                            except RuntimeError as exc:
                                errors.append({"id": match_it.id, "error": str(exc)})
                                continue
                            if updated:
                                marked.append(match_it.id)
                            continue
                        if match_it.status == "done":
                            continue
                        merged_ok, _mb, merge_err = _merge_ticket_worktree_if_present(repo_root, match_it.id)
                        if not merged_ok:
                            errors.append({"id": match_it.id, "error": merge_err})
                            continue
                        resolved_sha = sha or (git_short_head(repo_root) if is_git_repo(repo_root) else None)
                        try:
                            updated = set_item_status(
                                roadmap_path,
                                match_it.id,
                                "done",
                                resolved_sha,
                                summary,
                            )
                        except RuntimeError as exc:
                            errors.append({"id": match_it.id, "error": str(exc)})
                            continue
                        if updated:
                            marked.append(match_it.id)
                if marked and startup_stale_ref[0] and isinstance(startup_stale_ref[0].get("stale"), list):
                    done_set = {m.upper() for m in marked}
                    rem = [s for s in startup_stale_ref[0]["stale"] if str(s.get("id", "")).upper() not in done_set]
                    startup_stale_ref[0] = dict(startup_stale_ref[0], stale=rem, stale_count=len(rem))
                if marked:
                    regenerate()
                self._send_json(200, {"ok": True, "marked": marked, "count": len(marked), "errors": errors})
            elif path == "/api/enrich/scan":
                self._read_json_body(2048, allow_empty=True)
                self._send_json(200, find_thin_tickets(roadmap_path))
            elif path == "/api/enrich/draft":
                incoming, ok = self._read_json_body(16384, allow_empty=True)
                incoming = incoming or {}
                raw_ids = incoming.get("ids")
                ids = [str(x).strip() for x in raw_ids if str(x).strip()] if isinstance(raw_ids, list) else None
                res = draft_ticket_enrichments(roadmap_path, ids)
                self._send_json(200 if res.get("ok") else 400, res)
            elif path == "/api/enrich/apply":
                incoming, ok = self._read_json_body(131072)
                if not ok or not isinstance(incoming, dict) or not isinstance(incoming.get("drafts"), list):
                    self._send_json(400, {"ok": False, "error": "Invalid JSON body; expected {\"drafts\": [...]}"})
                    return
                res = apply_ticket_enrichments(roadmap_path, incoming["drafts"])
                if res.get("applied"):
                    regenerate()
                self._send_json(200 if res.get("ok") else 400, res)
            elif path == "/api/chain/cancel":
                self._read_json_body(1024, allow_empty=True)
                cancelled = cancel_pending_chain(roadmap_path)
                regenerate()
                self._send_json(200, {"ok": True, "cancelled": cancelled})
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
                    mode=str(incoming.get("mode", "readonly")).strip().lower() or "readonly",
                    max_passes=incoming.get("max_passes"),
                    auto_merge_push=bool(incoming.get("auto_merge_push", False)),
                    auto_import=bool(incoming.get("auto_import", False)),
                    auto_sequence=bool(incoming.get("auto_sequence", False)),
                )
                if not run_info:
                    self._send_json(400, {"ok": False, "error": "No supported coding CLI available for audit."})
                    return
                self._send_json(200, {"ok": True, "active": run_info})
            elif path == "/api/audit/merge-push":
                if active_audit_info(roadmap_path):
                    self._send_json(409, {"ok": False, "error": "Cannot merge while an audit run is active."})
                    return
                incoming, _ = self._read_json_body(2048, allow_empty=True)
                incoming = incoming or {}
                res = merge_and_push_audit_branch(
                    roadmap_path,
                    branch=str(incoming.get("branch", "")).strip() or None,
                    push=bool(incoming.get("push", True)),
                )
                latest = parse_latest_audit(roadmap_path)
                latest["active"] = active_audit_info(roadmap_path)
                latest["audit_branch"] = get_audit_branch_status(roadmap_path)
                res["latest"] = latest
                self._send_json(200 if res.get("ok") else 400, res)
            elif path == "/api/audit/cancel":
                ok, msg = cancel_active_audit(roadmap_path)
                self._send_json(200 if ok else 400, {"ok": ok, "message": msg})
            elif path == "/api/audit/delete":
                incoming, ok = self._read_json_body(4096)
                if not ok or not isinstance(incoming, dict):
                    self._send_json(400, {"ok": False, "error": "Invalid JSON body"})
                    return
                if incoming.get("all"):
                    del_ok, msg, deleted = delete_all_audit_reports(roadmap_path)
                else:
                    rel_file = str(incoming.get("file", "")).strip()
                    del_ok, msg, deleted = delete_audit_report(roadmap_path, rel_file)
                latest = parse_latest_audit(roadmap_path)
                latest["active"] = active_audit_info(roadmap_path)
                latest["audit_branch"] = get_audit_branch_status(roadmap_path)
                self._send_json(
                    200 if del_ok else 400,
                    {"ok": del_ok, "message": msg, "error": "" if del_ok else msg, "deleted": deleted, "count": len(deleted), "latest": latest},
                )
            elif path == "/api/audit/import":
                incoming, ok = self._read_json_body(16384)
                if not ok or not incoming or not isinstance(incoming.get("nums"), list):
                    self._send_json(400, {"ok": False, "error": "Invalid nums list"})
                    return
                nums = [int(n) for n in incoming["nums"] if str(n).isdigit()]
                rel_file = str(incoming.get("file", "")).strip() or None
                added = import_audit_findings_to_roadmap(roadmap_path, nums, rel_file=rel_file)
                if not added:
                    self._send_json(400, {"ok": False, "error": "No matching audit findings to import."})
                    return
                regenerate()
                self._send_json(200, {"ok": True, "added": added, "count": len(added)})
            elif path == "/api/audit/run-sequence":
                incoming, _ = self._read_json_body(16384, allow_empty=True)
                incoming = incoming or {}
                raw_nums = incoming.get("nums")
                nums = [int(n) for n in raw_nums if str(n).isdigit()] if isinstance(raw_nums, list) and raw_nums else None
                rel_file = str(incoming.get("file", "")).strip() or None
                res = run_audit_sequence(roadmap_path, rel_file=rel_file, nums=nums)
                if not res.get("ok"):
                    self._send_json(400, res)
                    return
                regenerate()
                self._send_json(200, res)
            elif path.startswith("/api/ticket/") and path.endswith("/edit"):
                tid = urllib.parse.unquote(path[len("/api/ticket/") : -len("/edit")]).strip()
                if not tid or not re.fullmatch(r"[A-Za-z0-9._-]+", tid):
                    self._send_json(400, {"ok": False, "error": "Invalid ticket ID"})
                    return
                incoming, ok = self._read_json_body(16384)
                if not ok or incoming is None:
                    self._send_json(400, {"ok": False, "error": "Invalid JSON body"})
                    return
                raw_tags = incoming.get("tags")
                raw_deps = incoming.get("depends")
                raw_files = incoming.get("files")
                res = update_roadmap_ticket(
                    roadmap_path,
                    tid,
                    title=incoming.get("title") if "title" in incoming else None,
                    tags=raw_tags if isinstance(raw_tags, list) else None,
                    depends=raw_deps if isinstance(raw_deps, list) else None,
                    story=str(incoming.get("story")) if "story" in incoming and incoming.get("story") is not None else None,
                    technical_context=str(incoming.get("technical_context")) if "technical_context" in incoming and incoming.get("technical_context") is not None else None,
                    files=[str(x) for x in raw_files] if isinstance(raw_files, list) else None,
                    verify=str(incoming.get("verify")) if "verify" in incoming and incoming.get("verify") is not None else None,
                    guardrails=str(incoming.get("guardrails")) if "guardrails" in incoming and incoming.get("guardrails") is not None else None,
                )
                if not res.get("ok"):
                    self._send_json(400, res)
                    return
                regenerate()
                self._send_json(200, res)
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
                if new_status not in ("todo", "in_progress", "blocked", "parked", "done", "archived"):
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
                        merged_ok, merged_branch, merge_err = _merge_ticket_worktree_if_present(repo_root, match_it.id)
                        if not merged_ok:
                            self._send_json(409, {"ok": False, "error": merge_err})
                            return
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
                if new_status == "done":
                    cfg_done = load_config(roadmap_path)
                    if cfg_done.get("auto_push"):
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
                    if cfg_done.get("auto_start_chain") and not cfg_done.get("auto_start"):
                        start_next_in_chain(roadmap_path, match_it.id, delay_seconds=CHAIN_DELAY_SECONDS)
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
                cancel_pending_chain(roadmap_path)
                if item.waiting_on:
                    by_id = {i.id.upper(): i for i in items}
                    cur = item
                    seen: set[str] = {cur.id.upper()}
                    while cur.waiting_on:
                        nxt_id = cur.waiting_on[0].upper()
                        if nxt_id in seen or nxt_id not in by_id:
                            break
                        seen.add(nxt_id)
                        cur = by_id[nxt_id]
                    first_prereq = cur.id if cur.id.upper() != item.id.upper() else item.waiting_on[0]
                    self._send_json(
                        409,
                        {
                            "ok": False,
                            "error": f"Cannot start {item.id} out of order: waiting on {', '.join(item.waiting_on)}. Complete {first_prereq} first.",
                            "waiting_on": list(item.waiting_on),
                            "next_prerequisite": first_prereq,
                        },
                    )
                    return
                was_blocked = item.status == "blocked"
                fresh = bool(incoming.get("fresh", False))
                req_stage = str(incoming.get("start_stage", "")).strip().lower()
                if req_stage not in ("planner", "builder", "tester"):
                    req_stage = ""
                start_stage: str | None = req_stage or None
                if not fresh and not start_stage and item.status in ("in_progress", "blocked"):
                    start_stage = last_stopped_stage(roadmap_path, item.id)
                prev_status = item.status
                skip_planner = (not fresh and was_blocked and not start_stage) or bool(incoming.get("skip_planner", False))
                if prev_status != "in_progress":
                    with roadmap_lock(roadmap_path):
                        set_item_status(roadmap_path, item.id, "in_progress", None, None)
                if was_blocked:
                    try:
                        blk_reason, blk_resolve, _ = _extract_blocked_block(item.details)
                        blk_reason = blk_reason or item.blocked_reason
                        blk_resolve = blk_resolve or item.blocked_resolve
                        blk_parts = []
                        if blk_reason:
                            blk_parts.append(f"Why: {blk_reason}")
                        if blk_resolve:
                            blk_parts.append(f"To resolve: {blk_resolve}")
                        if blk_parts:
                            add_ticket_comment(
                                roadmap_path,
                                item.id,
                                "Previous blocker to resolve — " + " | ".join(blk_parts),
                                author="System",
                                role="system",
                                kind="comment",
                            )
                        resume_note = (
                            f"Resumed from Blocked → In Progress (resuming from {start_stage.title()})"
                            if start_stage
                            else "Resumed from Blocked → In Progress (skipping Planner)"
                        )
                        add_ticket_comment(
                            roadmap_path,
                            item.id,
                            resume_note,
                            author="System",
                            role="system",
                            kind="activity",
                        )
                    except Exception:
                        pass
                elif start_stage:
                    try:
                        add_ticket_comment(
                            roadmap_path,
                            item.id,
                            f"Resuming from {start_stage.title()} (last stopped stage)",
                            author="System",
                            role="system",
                            kind="activity",
                        )
                    except Exception:
                        pass
                _spawn_fn = resolve_override("spawn_agent_for_ticket", spawn_agent_for_ticket)
                if start_stage:
                    run_info = _spawn_fn(
                        roadmap_path,
                        item,
                        append_log=True,
                        skip_planner=skip_planner,
                        start_stage=start_stage,
                    )
                else:
                    run_info = _spawn_fn(
                        roadmap_path,
                        item,
                        append_log=was_blocked,
                        skip_planner=skip_planner,
                    )
                if not run_info and prev_status != "in_progress":
                    with roadmap_lock(roadmap_path):
                        set_item_status(roadmap_path, item.id, prev_status, None, None)
                regenerate()
                self._send_json(200, {
                    "ok": True,
                    "id": item.id,
                    "started": bool(run_info),
                    "stage": run_info.get("stage") if run_info else None,
                    "agent": run_info.get("agent") if run_info else None,
                    "skipped_planner": skip_planner,
                    "resumed_from": start_stage,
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

    server = _BoardHTTPServer(("127.0.0.1", port), Handler)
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
                str(ROADMAP_SCRIPT),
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


