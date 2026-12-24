#!/usr/bin/env python3
"""Deterministic ROADMAP.md parser, dependency-sorted terminal checklist, and F1 Williams live Kanban.

Zero external dependencies (Python stdlib only); delegates core logic to `scripts/roadmap_pkg/`.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil  # noqa: F401
import subprocess  # noqa: F401
import sys
from pathlib import Path

MIN_PYTHON = (3, 13)


def _enforce_min_python(argv: list[str], version: tuple[int, ...] = tuple(sys.version_info[:3])) -> str | None:
    """Return an error message when this interpreter is below MIN_PYTHON.

    `doctor` is exempt so a user on an old interpreter can still learn how to upgrade.
    """
    if tuple(version[:2]) >= MIN_PYTHON or "doctor" in argv[:1]:
        return None
    found = ".".join(str(part) for part in version[:3])
    need = ".".join(str(part) for part in MIN_PYTHON)
    return (
        f"roadmap.py requires Python {need}+ (found {found}).\n"
        f"Run `python3 {Path(__file__).name} doctor` to see how to install a supported Python."
    )


_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

if __name__ == "__main__" and os.environ.get("ROADMAP_SKIP_PYTHON_CHECK") != "1":
    _msg = _enforce_min_python(sys.argv[1:])
    if _msg:
        print(_msg, file=sys.stderr)
        raise SystemExit(1)

from roadmap_pkg.storage import (  # noqa: E402,F401
    _FILE_LOCK,
    MAX_PARALLEL_LIMIT,
    _ensure_safe_target,
    _is_safe_contained_path,
    clamp_max_parallel,
    config_path_for,
    history_path_for,
    load_config,
    load_history,
    record_completion_time,
    roadmap_lock,
    runs_dir_for,
    save_config,
    user_state_dir_for,
    write_text_atomic,
)
from roadmap_pkg.git_ops import (  # noqa: E402,F401
    COMMON_AGENT_GITIGNORE_PATTERNS,
    auto_commit_and_push_roadmap,
    check_ticket_branch_merged,
    ensure_roadmap_gitignored,
    ensure_ticket_worktree,
    git_short_head,
    is_git_repo,
    merge_and_cleanup_worktree,
    worktree_branch_for,
    worktree_path_for,
)
from roadmap_pkg.parser import (  # noqa: E402,F401
    CHECKBOX_RE,
    DEP_LINE_RE,
    DEP_TAG_RE,
    ID_PREFIX_RE,
    ID_TOKEN_RE,
    STORY_HEADING_RE,
    TAG_RE,
    RoadmapItem,
    _clean_display_title,
    _epic_slug_and_label,
    _extract_blocked_block,
    _extract_completed_block,
    _extract_completed_sha,
    _extract_story,
    _extract_structured_sections,
    add_roadmap_ticket,
    update_roadmap_ticket,
    analyze_dependencies,
    derive_project_prefix,
    extract_deps,
    parse_roadmap,
    render_terminal,
    set_item_status,
    sort_dev_order,
)
from roadmap_pkg.analytics import compute_analytics  # noqa: E402,F401
from roadmap_pkg.commits import (  # noqa: E402,F401
    get_commit_diff,
    list_run_commits,
    summarize_run_commits,
)
from roadmap_pkg.cli_models import (  # noqa: E402,F401
    SUPPORTED_CLIS,
    _discover_agy_models,
    _discover_claude_efforts,
    _discover_claude_models,
    _discover_codex_models,
    _discover_grok_models,
    _effort_label,
    _sanitize_model_id,
    _split_model_effort,
    allowed_clis_for_role,
    command_for_cli,
    default_roles,
    detect_installed_clis,
    discover_all_models,
    discover_models_for_cli,
    effective_audit_config,
    effective_models,
    effective_roles,
    failover_candidates,
)
from roadmap_pkg.runner import (  # noqa: E402,F401
    _detached_popen_kwargs,
    _extract_plan_question,
    _extract_tail_question,
    _format_stream_line,
    _has_human_approval,
    _has_plan_approval,
    _pid_is_alive,
    _pick_free_port,
    _requires_mockup_first,
    _server_alive,
    _stage_prompts,
    _summarize_tool_input,
    _terminate_pid,
    active_run_info,
    active_run_path_for,
    active_runs_info,
    add_ticket_comment,
    cancel_active_run,
    comments_path_for,
    ensure_auto_started,
    ensure_server_running,
    feedback_path_for,
    find_ticket_mockups,
    finish_active,
    last_stopped_stage,
    load_run_statuses,
    load_ticket_comments,
    plan_path_for,
    prune_orphan_worktrees,
    record_run_status,
    resolve_ticket_mockup,
    resume_ticket,
    run_status_path_for,
    run_chain_delay_worker,
    run_ticket_pipeline,
    server_state_path,
    spawn_agent_for_ticket,
    start_next_in_chain,
    start_next_ready,
    stop_server,
)
from roadmap_pkg.audit import (  # noqa: E402,F401
    _audit_renderer_path,
    _audit_workflow_path,
    active_audit_info,
    apply_ticket_enrichments,
    audit_active_path_for,
    audit_log_path_for,
    build_audit_prompt,
    cancel_active_audit,
    check_stale_tickets,
    check_stale_tickets_llm,
    delete_all_audit_reports,
    delete_audit_report,
    draft_ticket_enrichments,
    find_thin_tickets,
    get_audit_branch_status,
    import_audit_findings_to_roadmap,
    latest_audit_md_path,
    list_audit_reports,
    merge_and_push_audit_branch,
    parse_audit_markdown_file,
    parse_latest_audit,
    resequence_backlog_dependencies,
    resequence_backlog_llm,
    resolve_audit_md_path,
    run_audit_sequence,
    run_audit_task,
    spawn_audit_task,
)
from roadmap_pkg.server import (  # noqa: E402,F401
    _MAX_DRAIN_BYTES,
    _extract_completed_date,
    _safe_json_for_html,
    build_board_state,
    drain_unread_body,
    open_uri,
    render_analytics_html,
    render_board_html,
    render_commits_html,
    serve_board,
    write_board_atomic,
)


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI parser (also used by the docs/CLI contract tests)."""
    parser = argparse.ArgumentParser(description="ROADMAP.md terminal checklist & live static Kanban generator")
    sub = parser.add_subparsers(dest="cmd")

    p_status = sub.add_parser("status", help="Print dependency-sorted terminal checklist and regenerate Kanban HTML")
    p_status.add_argument("file", nargs="?", default="ROADMAP.md")

    p_board = sub.add_parser("board", help="Regenerate Kanban HTML (optionally open in browser)")
    p_board.add_argument("file", nargs="?", default="ROADMAP.md")
    p_board.add_argument("--open", action="store_true")

    p_add = sub.add_parser("add", help="Append a new ticket to ROADMAP.md with a consistent prefix")
    p_add.add_argument("title", help="Short ticket title")
    p_add.add_argument("--epic", default=None, help="Target epic/section heading (creates a new ## section if not found)")
    p_add.add_argument("--depends", action="append", default=[], help="Dependency ticket ID (repeatable or comma-separated)")
    p_add.add_argument("--tag", action="append", default=[], help="Tag to attach to the ticket (repeatable)")
    p_add.add_argument("--parked", action="store_true", help="Create the ticket in parked [P] status")
    p_add.add_argument("--notes", default=None, help="Optional one-line note/context bullet under the ticket")
    p_add.add_argument("--json", action="store_true", help="Print the created ticket as JSON")
    p_add.add_argument("file", nargs="?", default="ROADMAP.md")

    p_set = sub.add_parser("set", help="Move an item to todo|in_progress|blocked|parked|done and update board")
    p_set.add_argument("id")
    p_set.add_argument("status", choices=["todo", "in_progress", "blocked", "parked", "done", "archived"])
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
    p_agents.add_argument("--planner", default=None, help="CLI for Planner stage (claude|codex|agy|grok|none)")
    p_agents.add_argument("--builder", default=None, help="CLI for Builder stage (claude|codex|agy|grok)")
    p_agents.add_argument("--tester", default=None, help="CLI for Tester stage (claude|codex|agy|grok|none)")
    p_agents.add_argument("--planner-model", dest="planner_model", default=None, help="Model ID for Planner stage (or 'default')")
    p_agents.add_argument("--builder-model", dest="builder_model", default=None, help="Model ID for Builder stage (or 'default')")
    p_agents.add_argument("--tester-model", dest="tester_model", default=None, help="Model ID for Tester stage (or 'default')")
    p_agents.add_argument("--worktrees", choices=["on", "off"], default=None, help="Isolate each ticket in its own git worktree (default: on)")
    p_agents.add_argument("--plan-approval", dest="plan_approval", choices=["on", "off"], default=None, help="Require human approval of the Planner output before Builder starts (default: off)")
    p_agents.add_argument("--mockup-first", dest="mockup_first", choices=["on", "off"], default=None, help="Pause [UI: HTML Mockup First] tickets for mockup approval before building production UI (default: on)")
    p_agents.add_argument("--auto-push", dest="auto_push", choices=["on", "off"], default=None, help="Auto-commit ROADMAP.md and push to origin after finishing a ticket (default: off)")
    p_agents.add_argument("--auto-failover", dest="auto_failover", choices=["on", "off"], default=None, help="Automatically fail over a stage to another installed CLI if its pinned agent fails (default: off)")
    p_agents.add_argument("--check-stale-on-startup", dest="check_stale_on_startup", choices=["on", "off"], default=None, help="Run fast deterministic stale-ticket check when the board server starts (default: off)")
    p_agents.add_argument("--auto-start-chain", dest="auto_start_chain", choices=["on", "off"], default=None, help="Automatically start the next ready ticket in the same dependency chain when a ticket finishes (default: off)")
    p_agents.add_argument("--timeout", type=int, default=None, help="Per-stage timeout in seconds (0 disables, max 86400, default: 1800)")
    p_agents.add_argument("--max-cost-usd", dest="max_cost_usd", type=float, default=None, help="Optional per-ticket USD spend cap across stages (0 disables, default: 0)")
    p_agents.add_argument("--max-parallel", type=int, default=None, help="Max concurrent ticket worktree pipelines (default: 1)")
    p_agents.add_argument("--audit-cli", dest="audit_cli", default=None, help="Default CLI for Audit Repo runs (claude|codex|agy|grok)")
    p_agents.add_argument("--audit-model", dest="audit_model", default=None, help="Default model ID for Audit Repo runs (or 'default')")
    p_agents.add_argument("--audit-scope", dest="audit_scope", default=None, help="Default comma-separated audit scope (bugs,refactor,features)")
    p_agents.add_argument("--audit-depth", dest="audit_depth", choices=["quick", "standard", "deep"], default=None, help="Default audit depth (quick|standard|deep)")
    p_agents.add_argument("file", nargs="?", default="ROADMAP.md")

    p_run_pub = sub.add_parser("run", help="Execute a single ticket's 3-stage agent pipeline (enforcing dependency order)")
    p_run_pub.add_argument("id", help="Ticket ID (e.g. RM-001)")
    p_run_pub.add_argument("--detach", action="store_true", help="Spawn the pipeline in the background and return immediately")
    p_run_pub.add_argument("--fresh", action="store_true", help="Start from Planner instead of resuming the last stopped stage")
    p_run_pub.add_argument("--start-stage", dest="start_stage", choices=["planner", "builder", "tester"], default=None, help="Start pipeline at a specific stage")
    p_run_pub.add_argument("file", nargs="?", default="ROADMAP.md")

    p_resume = sub.add_parser("resume", aliases=["approve"], help="Approve or send revision feedback on a paused ticket gate and resume its pipeline")
    p_resume.add_argument("id", help="Ticket ID (e.g. RM-001)")
    p_resume.add_argument("--action", choices=["approve", "feedback"], default="approve", help="Gate action (default: approve)")
    p_resume.add_argument("--message", default="", help="Optional approval note or revision feedback")
    p_resume.add_argument("file", nargs="?", default="ROADMAP.md")

    p_comment = sub.add_parser("comment", help="Append an owner comment to a ticket (injected into agent prompts)")
    p_comment.add_argument("id", help="Ticket ID (e.g. RM-001)")
    p_comment.add_argument("body", help="Comment text")
    p_comment.add_argument("--author", default="Owner", help="Author name (default: Owner)")
    p_comment.add_argument("--json", action="store_true", help="Print the created comment as JSON")
    p_comment.add_argument("file", nargs="?", default="ROADMAP.md")

    p_edit = sub.add_parser("edit", help="Edit a ticket's title, tags, or dependencies in ROADMAP.md")
    p_edit.add_argument("id", help="Ticket ID (e.g. RM-001)")
    p_edit.add_argument("--title", default=None, help="New ticket title")
    p_edit.add_argument("--tag", action="append", default=None, help="Replace tags (repeatable)")
    p_edit.add_argument("--depends", action="append", default=None, help="Replace dependencies (repeatable or comma-separated)")
    p_edit.add_argument("--json", action="store_true", help="Print the updated ticket as JSON")
    p_edit.add_argument("file", nargs="?", default="ROADMAP.md")

    p_run = sub.add_parser("_run-ticket", help=argparse.SUPPRESS)
    p_run.add_argument("id")
    p_run.add_argument("file", nargs="?", default="ROADMAP.md")
    p_run.add_argument("--skip-planner", action="store_true", help=argparse.SUPPRESS)
    p_run.add_argument("--start-stage", dest="start_stage", choices=["planner", "builder", "tester"], default=None, help=argparse.SUPPRESS)

    p_run_audit = sub.add_parser("_run-audit", help=argparse.SUPPRESS)
    p_run_audit.add_argument("file", nargs="?", default="ROADMAP.md")
    p_run_audit.add_argument("--cli", default=None)
    p_run_audit.add_argument("--model", default=None)
    p_run_audit.add_argument("--scope", default="bugs,refactor")
    p_run_audit.add_argument("--depth", default="quick")
    p_run_audit.add_argument("--mode", default="readonly")
    p_run_audit.add_argument("--max-passes", dest="max_passes", type=int, default=None)
    p_run_audit.add_argument("--auto-merge-push", dest="auto_merge_push", action="store_true", default=False)
    p_run_audit.add_argument("--auto-import", dest="auto_import", action="store_true", default=False)
    p_run_audit.add_argument("--auto-sequence", dest="auto_sequence", action="store_true", default=False)
    p_run_audit.add_argument("--focus", default="")

    p_chain_delay = sub.add_parser("_chain-delay", help=argparse.SUPPRESS)
    p_chain_delay.add_argument("file", nargs="?", default="ROADMAP.md")
    p_chain_delay.add_argument("--from", dest="from_id", required=True)
    p_chain_delay.add_argument("--next", dest="next_id", required=True)
    p_chain_delay.add_argument("--delay", type=int, default=10)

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

    p_reseq = sub.add_parser("resequence", help="Wire missing [depends:] edges across open tickets to prevent build-order drift")
    p_reseq.add_argument("file", nargs="?", default="ROADMAP.md")
    p_reseq.add_argument("--llm", action="store_true", help="Also run a Planner LLM pass for semantic dependencies and drift notes")

    p_stale = sub.add_parser("check-stale", help="Scan open tickets against git history and repo files to flag already-shipped or obsolete tickets")
    p_stale.add_argument("file", nargs="?", default="ROADMAP.md")
    p_stale.add_argument("--llm", action="store_true", help="Also run a Planner LLM pass to detect semantically shipped or obsolete tickets")
    p_stale.add_argument("--json", action="store_true", help="Print the stale-ticket report as JSON")

    p_enrich = sub.add_parser("enrich", help="Find basic open tickets and enrich them into the structured User Story / Technical Context format via the Planner LLM")
    p_enrich.add_argument("file", nargs="?", default="ROADMAP.md")
    p_enrich.add_argument("--id", action="append", default=[], help="Specific ticket ID to enrich (repeatable; default scans all basic open tickets)")
    p_enrich.add_argument("--apply", action="store_true", help="Run the Planner LLM and write enriched sections into ROADMAP.md (without --apply, lists basic tickets needing enrichment)")
    p_enrich.add_argument("--json", action="store_true", help="Print output as JSON")

    p_audit = sub.add_parser("audit", help="Run a codebase audit (readonly, bug-loop, or sweep loop) headlessly")
    p_audit.add_argument("file", nargs="?", default="ROADMAP.md")
    p_audit.add_argument("--cli", default=None, help="Agent CLI to run the audit with (default: configured audit CLI)")
    p_audit.add_argument("--model", default=None, help="Optional model override for the audit CLI")
    p_audit.add_argument("--scope", default="bugs,refactor", help="Comma-separated scopes: bugs,refactor,features (default: bugs,refactor)")
    p_audit.add_argument("--depth", choices=["quick", "standard", "deep"], default="quick", help="Audit depth (default: quick)")
    p_audit.add_argument("--mode", choices=["readonly", "bug-loop", "loop"], default="readonly", help="Audit mode (default: readonly)")
    p_audit.add_argument("--max-passes", dest="max_passes", type=int, default=None, help="Maximum passes for bug-loop or loop mode")
    p_audit.add_argument("--merge-push", "--auto-merge-push", dest="auto_merge_push", action="store_true", default=False, help="Auto-merge and push audit branch when loop converges")
    p_audit.add_argument("--auto-import", dest="auto_import", action="store_true", default=False, help="Auto-import audit findings into ROADMAP.md")
    p_audit.add_argument("--auto-sequence", dest="auto_sequence", action="store_true", default=False, help="Auto-sequence imported audit findings")
    p_audit.add_argument("--focus", default="", help="Optional focus area or subdirectory for the audit")
    p_audit.add_argument("--list", dest="list_reports", action="store_true", default=False, help="List existing audit reports under docs/audits/ without starting a new run")
    p_audit.add_argument("--import", dest="import_nums", default=None, help="Comma-separated finding numbers from the latest (or --report-file) audit report to import into ROADMAP.md")
    p_audit.add_argument("--report-file", dest="report_file", default=None, help="Specific audit report path (relative to repo) for --import")
    p_audit.add_argument("--merge-branch", dest="merge_branch", default=None, help="Merge an existing audit/run-* branch into the default branch (combine with --merge-push to push)")
    p_audit.add_argument("--json", action="store_true", help="Print a JSON summary after the audit completes")

    p_doctor = sub.add_parser("doctor", help="Check prerequisites (Python, git, agent CLIs) and recommend OS-specific installs")
    p_doctor.add_argument("--json", action="store_true", help="Print the report as JSON")
    p_doctor.add_argument("--fix", action="store_true", help="Offer to install missing prerequisites with the platform package manager")
    p_doctor.add_argument("--yes", "-y", action="store_true", help="With --fix, run install commands without prompting")

    return parser


def parse_cli_args(parser: argparse.ArgumentParser, argv: list[str] | None = None) -> argparse.Namespace:
    """parse_args() that also accepts a trailing ROADMAP path after options on Python < 3.12.

    Before 3.12, argparse binds an optional positional (`file`, nargs="?") to its default as soon as
    the leading positionals are consumed, so `set ID blocked --reason R ROADMAP.md` failed with
    "unrecognized arguments". Assign that single leftover path to `file` instead.
    """
    args, extra = parser.parse_known_args(argv)
    if extra:
        if len(extra) == 1 and not extra[0].startswith("-") and getattr(args, "file", None) == "ROADMAP.md":
            args.file = extra[0]
        else:
            parser.error("unrecognized arguments: " + " ".join(extra))
    return args


def main() -> int:
    args = parse_cli_args(build_parser())
    cmd = args.cmd or "status"
    if cmd == "doctor":
        from roadmap_pkg.doctor import run_doctor
        return run_doctor(as_json=args.json, fix=args.fix, assume_yes=args.yes)
    roadmap_path = Path(getattr(args, "file", "ROADMAP.md"))
    if roadmap_path.is_symlink():
        print(f"Refusing to follow symlinked ROADMAP.md: {roadmap_path}", file=sys.stderr)
        return 1
    if not roadmap_path.exists():
        print(f"ROADMAP.md not found at {roadmap_path.resolve()}", file=sys.stderr)
        return 1
    ensure_roadmap_gitignored(roadmap_path.resolve().parent)

    if cmd == "add":
        res = add_roadmap_ticket(
            roadmap_path,
            args.title,
            epic=getattr(args, "epic", None),
            depends=getattr(args, "depends", []),
            tags=getattr(args, "tag", []),
            parked=bool(getattr(args, "parked", False)),
            notes=getattr(args, "notes", None),
        )
        if not res.get("ok"):
            print(res.get("error", "Failed to add ticket."), file=sys.stderr)
            return 1
        if getattr(args, "json", False):
            print(json.dumps(res, indent=2))
        else:
            print(f"Added {res['id']} ({res['status']}) in {res['section']}: {res['title']}")
        return 0

    if cmd == "set":
        try:
            with roadmap_lock(roadmap_path):
                if args.status == "done":
                    items_chk = parse_roadmap(roadmap_path)
                    target_it = next((i for i in items_chk if i.id.upper() == args.id.strip().upper()), None)
                    if target_it is not None:
                        cfg_chk = load_config(roadmap_path)
                        roles_chk = effective_roles(cfg_chk)
                        if cfg_chk.get("plan_approval", False) and roles_chk.get("planner", "none") != "none" and not _has_plan_approval(roadmap_path, target_it.id):
                            raise RuntimeError(f"Cannot mark {target_it.id} done: awaiting human plan approval.")
                        if _requires_mockup_first(target_it, cfg_chk) and not _has_human_approval(roadmap_path, target_it.id):
                            raise RuntimeError(f"Cannot mark {target_it.id} done: awaiting human HTML mockup approval.")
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
        if args.status == "done":
            cfg = load_config(roadmap_path)
            if cfg.get("auto_push"):
                auto_commit_and_push_roadmap(roadmap_path, args.id)
            if cfg.get("auto_start_chain"):
                start_next_in_chain(roadmap_path, args.id)
            elif cfg.get("auto_start"):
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
        cfg_updates: dict = {}
        if changed:
            cfg_updates["roles"] = roles
        models_cfg = effective_models(cfg)
        models_changed = False
        for role in ("planner", "builder", "tester"):
            mval = getattr(args, f"{role}_model", None)
            if mval is not None:
                models_cfg[role] = _sanitize_model_id(mval)
                models_changed = True
        if models_changed:
            cfg_updates["models"] = models_cfg
        if getattr(args, "worktrees", None) is not None:
            cfg_updates["worktrees"] = args.worktrees == "on"
        if getattr(args, "plan_approval", None) is not None:
            cfg_updates["plan_approval"] = args.plan_approval == "on"
        if getattr(args, "mockup_first", None) is not None:
            cfg_updates["mockup_first"] = args.mockup_first == "on"
        if getattr(args, "auto_push", None) is not None:
            cfg_updates["auto_push"] = args.auto_push == "on"
        if getattr(args, "auto_failover", None) is not None:
            cfg_updates["auto_failover"] = args.auto_failover == "on"
        if getattr(args, "auto_start_chain", None) is not None:
            cfg_updates["auto_start_chain"] = args.auto_start_chain == "on"
        if getattr(args, "check_stale_on_startup", None) is not None:
            cfg_updates["check_stale_on_startup"] = args.check_stale_on_startup == "on"
        if getattr(args, "timeout", None) is not None:
            cfg_updates["stage_timeout_sec"] = max(0, min(86400, int(args.timeout)))
        if getattr(args, "max_cost_usd", None) is not None:
            cfg_updates["max_cost_usd"] = round(max(0.0, float(args.max_cost_usd)), 4)
        if getattr(args, "max_parallel", None) is not None:
            cfg_updates["max_parallel"] = clamp_max_parallel(args.max_parallel)
        audit_cfg = effective_audit_config(cfg, installed)
        audit_changed = False
        if getattr(args, "audit_cli", None) is not None:
            ac = str(args.audit_cli).strip().lower()
            if ac in SUPPORTED_CLIS:
                audit_cfg["cli"] = ac
                audit_changed = True
        if getattr(args, "audit_model", None) is not None:
            audit_cfg["model"] = _sanitize_model_id(args.audit_model)
            audit_changed = True
        if getattr(args, "audit_scope", None) is not None:
            sc_list = [s.strip().lower() for s in str(args.audit_scope).split(",") if s.strip().lower() in ("bugs", "refactor", "features")]
            if sc_list:
                audit_cfg["scope"] = sc_list
                audit_changed = True
        if getattr(args, "audit_depth", None) is not None:
            audit_cfg["depth"] = str(args.audit_depth).strip().lower()
            audit_changed = True
        if audit_changed:
            cfg_updates["audit"] = audit_cfg
        saved_cfg = save_config(roadmap_path, cfg_updates) if cfg_updates else cfg
        wt_on = saved_cfg.get("worktrees", True)
        pa_on = saved_cfg.get("plan_approval", False)
        mf_on = saved_cfg.get("mockup_first", True)
        ap_on = saved_cfg.get("auto_push", False)
        af_on = saved_cfg.get("auto_failover", False)
        cs_on = saved_cfg.get("check_stale_on_startup", False)
        ac_on = saved_cfg.get("auto_start_chain", False)
        t_sec = int(saved_cfg.get("stage_timeout_sec", 1800) or 0)
        mp = clamp_max_parallel(saved_cfg.get("max_parallel", 1))
        eff_models = effective_models(saved_cfg)
        eff_audit = effective_audit_config(saved_cfg, installed)
        print(f"Detected CLIs: {', '.join(installed) if installed else '(none)'}")
        print(
            f"Roles: planner={roles['planner']}  builder={roles['builder']}  tester={roles['tester']}  "
            f"worktrees={'on' if wt_on else 'off'}  plan_approval={'on' if pa_on else 'off'}  "
            f"mockup_first={'on' if mf_on else 'off'}  auto_push={'on' if ap_on else 'off'}  "
            f"auto_failover={'on' if af_on else 'off'}  check_stale_on_startup={'on' if cs_on else 'off'}  "
            f"auto_start_chain={'on' if ac_on else 'off'}  timeout={t_sec}s  max_parallel={mp}"
        )
        print(
            f"Models: planner={eff_models.get('planner') or 'default'}  "
            f"builder={eff_models.get('builder') or 'default'}  "
            f"tester={eff_models.get('tester') or 'default'}"
        )
        print(
            f"Audit: cli={eff_audit.get('cli') or 'auto'}  model={eff_audit.get('model') or 'default'}  "
            f"depth={eff_audit.get('depth')}  scope={','.join(eff_audit.get('scope') or [])}"
        )
    elif cmd == "run":
        items = parse_roadmap(roadmap_path)
        item = next((i for i in items if i.id.upper() == args.id.strip().upper()), None)
        if item is None:
            print(f"Ticket '{args.id}' not found in {roadmap_path}", file=sys.stderr)
            return 2
        if item.status in ("done", "archived"):
            print(f"Cannot start {item.id}: ticket is already {item.status}.", file=sys.stderr)
            return 1
        if active_run_info(roadmap_path, item_id=item.id):
            print(f"Ticket {item.id} already has an active pipeline running.", file=sys.stderr)
            return 1
        if item.waiting_on:
            print(
                f"Cannot start {item.id}: waiting on prerequisite(s) {', '.join(item.waiting_on)}",
                file=sys.stderr,
            )
            return 1
        prev_status = item.status
        req_stage = getattr(args, "start_stage", None)
        fresh = bool(getattr(args, "fresh", False))
        if not fresh and not req_stage and prev_status in ("in_progress", "blocked"):
            req_stage = last_stopped_stage(roadmap_path, item.id)
        if prev_status != "in_progress":
            with roadmap_lock(roadmap_path):
                set_item_status(roadmap_path, item.id, "in_progress", None, None)
        if getattr(args, "detach", False):
            info = spawn_agent_for_ticket(
                roadmap_path,
                item,
                append_log=bool(req_stage or prev_status == "blocked"),
                start_stage=req_stage,
            )
            if not info:
                if prev_status != "in_progress":
                    with roadmap_lock(roadmap_path):
                        set_item_status(roadmap_path, item.id, prev_status, None, None)
                print(f"Could not spawn agent pipeline for {item.id}.", file=sys.stderr)
                return 1
            try:
                rr = roadmap_path.resolve().parent
                write_board_atomic(rr / ".roadmap" / "board.html", render_board_html(parse_roadmap(roadmap_path), rr.name, roadmap_path))
            except Exception:
                pass
            print(f"Spawned {info['agent']} (PID {info['pid']}) for {item.id}")
            return 0
        try:
            rr = roadmap_path.resolve().parent
            write_board_atomic(rr / ".roadmap" / "board.html", render_board_html(parse_roadmap(roadmap_path), rr.name, roadmap_path))
        except Exception:
            pass
        return run_ticket_pipeline(
            roadmap_path,
            item.id,
            start_stage=req_stage,
        )
    elif cmd in ("resume", "approve"):
        action = "approve" if cmd == "approve" else getattr(args, "action", "approve")
        info = resume_ticket(roadmap_path, args.id.strip(), action, getattr(args, "message", "") or "")
        if not info:
            print(f"Could not resume {args.id} (not found, blocked on dependencies, or no CLI available).", file=sys.stderr)
            return 1
        print(f"Resumed {info['id']} ({action}) via {info['agent']} (PID {info['pid']})")
        return 0
    elif cmd == "comment":
        items = parse_roadmap(roadmap_path)
        item = next((i for i in items if i.id.upper() == args.id.strip().upper()), None)
        if item is None:
            print(f"Ticket '{args.id}' not found in {roadmap_path}", file=sys.stderr)
            return 2
        try:
            entry = add_ticket_comment(roadmap_path, item.id, args.body, author=getattr(args, "author", "Owner") or "Owner")
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        if getattr(args, "json", False):
            print(json.dumps(entry, indent=2))
        else:
            print(f"Added comment to {item.id}: {entry['body']}")
        return 0
    elif cmd == "edit":
        raw_deps = getattr(args, "depends", None)
        deps_arg = None
        if raw_deps is not None:
            deps_arg = [tok.strip() for chunk in raw_deps for tok in re.split(r"[\s,]+", str(chunk)) if tok.strip()]
        res = update_roadmap_ticket(
            roadmap_path,
            args.id.strip(),
            title=getattr(args, "title", None),
            tags=getattr(args, "tag", None),
            depends=deps_arg,
        )
        if not res.get("ok"):
            print(res.get("error", "Could not edit ticket."), file=sys.stderr)
            return 1
        if getattr(args, "json", False):
            print(json.dumps(res, indent=2))
        else:
            print(f"Updated {res['id']}: {res['title']}")
        return 0
    elif cmd == "_run-ticket":
        return run_ticket_pipeline(
            roadmap_path,
            args.id,
            skip_planner=bool(getattr(args, "skip_planner", False)),
            start_stage=getattr(args, "start_stage", None),
        )
    elif cmd in ("_run-audit", "audit"):
        if cmd == "audit" and getattr(args, "list_reports", False):
            reports = list_audit_reports(roadmap_path)
            if getattr(args, "json", False):
                print(json.dumps({"ok": True, "reports": reports}, indent=2))
            elif not reports:
                print("No audit reports found under docs/audits/.")
            else:
                for r in reports:
                    print(f"{r['file']}  (open: {r.get('open', 0)}, done: {r.get('done', 0)})")
            return 0
        if cmd == "audit" and getattr(args, "import_nums", None) is not None:
            nums = [int(tok) for tok in re.split(r"[\s,]+", str(args.import_nums)) if tok.strip().isdigit()]
            if not nums:
                print("No valid finding numbers supplied to --import.", file=sys.stderr)
                return 2
            added = import_audit_findings_to_roadmap(roadmap_path, nums, rel_file=getattr(args, "report_file", None))
            if getattr(args, "json", False):
                print(json.dumps({"ok": bool(added), "added": added, "count": len(added)}, indent=2))
            elif not added:
                print("No matching open audit findings imported.", file=sys.stderr)
                return 1
            else:
                print(f"Imported {len(added)} finding(s): {', '.join(added)}")
            return 0 if added else 1
        if cmd == "audit" and getattr(args, "merge_branch", None):
            res = merge_and_push_audit_branch(
                roadmap_path,
                branch=str(args.merge_branch).strip(),
                push=bool(getattr(args, "auto_merge_push", False)),
            )
            if getattr(args, "json", False):
                print(json.dumps(res, indent=2))
            elif res.get("ok"):
                print(res.get("message") or f"Merged {args.merge_branch}")
            else:
                print(res.get("error") or "Audit branch merge failed.", file=sys.stderr)
            return 0 if res.get("ok") else 1
        sc = [s.strip().lower() for s in str(getattr(args, "scope", "bugs,refactor")).split(",") if s.strip()]
        rc = run_audit_task(
            roadmap_path,
            cli=getattr(args, "cli", None),
            model=getattr(args, "model", None),
            scope=sc,
            depth=getattr(args, "depth", "quick"),
            focus=getattr(args, "focus", ""),
            mode=getattr(args, "mode", "readonly"),
            max_passes=getattr(args, "max_passes", None),
            auto_merge_push=bool(getattr(args, "auto_merge_push", False)),
            auto_import=bool(getattr(args, "auto_import", False)),
            auto_sequence=bool(getattr(args, "auto_sequence", False)),
        )
        if cmd == "audit":
            latest_md = latest_audit_md_path(roadmap_path)
            parsed = (
                parse_audit_markdown_file(latest_md, roadmap_path.resolve().parent)
                if latest_md
                else {}
            )
            findings = parsed.get("findings", []) if isinstance(parsed, dict) else []
            br = get_audit_branch_status(roadmap_path)
            summary = {
                "ok": rc == 0,
                "returncode": rc,
                "mode": getattr(args, "mode", "readonly"),
                "scope": sc,
                "depth": getattr(args, "depth", "quick"),
                "report": str(latest_md) if latest_md else None,
                "findings_count": len(findings),
                "branch": br.get("branch") if br.get("exists") else None,
            }
            if getattr(args, "json", False):
                print(json.dumps(summary, indent=2))
            else:
                rep_s = f" · report: {latest_md.name}" if latest_md else ""
                print(f"Audit finished (exit {rc}, {len(findings)} finding(s){rep_s}).")
        return rc
    elif cmd == "_chain-delay":
        return run_chain_delay_worker(
            roadmap_path,
            getattr(args, "from_id", ""),
            getattr(args, "next_id", ""),
            int(getattr(args, "delay", 10)),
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
    elif cmd == "resequence":
        res = resequence_backlog_llm(roadmap_path) if getattr(args, "llm", False) else resequence_backlog_dependencies(roadmap_path)
        print(res.get("message", "Done."))
        for entry in res.get("edges_added", []):
            reasons = ", ".join(entry.get("reasons", []))
            print(f"  {entry['id']} -> depends on {', '.join(entry['added'])}" + (f" ({reasons})" if reasons else ""))
        for note in res.get("drift_notes", []):
            print(f"  [drift] {note['id']}: {note['note']}")
        if res.get("cycles"):
            print(f"  WARNING: dependency cycles detected: {', '.join(res['cycles'])}")
        return 0
    elif cmd == "check-stale":
        res = check_stale_tickets_llm(roadmap_path) if getattr(args, "llm", False) else check_stale_tickets(roadmap_path)
        if getattr(args, "json", False):
            print(json.dumps(res, indent=2))
            return 0
        print(res.get("message", "Done."))
        for entry in res.get("stale", []):
            conf = str(entry.get("confidence", "medium")).upper()
            print(f"  [{conf}] {entry['id']} ({entry['status']}): {entry['title']}")
            for sig in entry.get("signals", []):
                print(f"      - {sig.get('summary', '')}")
        return 0
    elif cmd == "enrich":
        req_ids = [x.strip() for x in (getattr(args, "id", None) or []) if x.strip()]
        if not getattr(args, "apply", False):
            res = find_thin_tickets(roadmap_path)
            if req_ids:
                want = {i.upper() for i in req_ids}
                res["thin"] = [t for t in res["thin"] if t["id"].upper() in want]
                res["thin_count"] = len(res["thin"])
            if getattr(args, "json", False):
                print(json.dumps(res, indent=2))
                return 0
            print(res.get("message", "Done."))
            for t in res.get("thin", []):
                miss = ", ".join(t.get("missing", []))
                print(f"  {t['id']} ({t['status']}): {t['title']}  [missing: {miss}]")
            return 0
        draft_res = draft_ticket_enrichments(roadmap_path, req_ids or None)
        if not draft_res.get("ok"):
            if getattr(args, "json", False):
                print(json.dumps(draft_res, indent=2))
            else:
                print(draft_res.get("error", "Enrichment failed."), file=sys.stderr)
            return 1
        apply_res = apply_ticket_enrichments(roadmap_path, draft_res.get("drafts", []))
        combined = {**draft_res, "applied": apply_res.get("applied", []), "errors": apply_res.get("errors", [])}
        if getattr(args, "json", False):
            print(json.dumps(combined, indent=2))
            return 0
        print(f"Enriched {len(combined['applied'])} ticket(s) via {draft_res.get('cli', 'llm')}: {', '.join(combined['applied']) or '(none)'}")
        return 0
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



if __name__ == "__main__":
    raise SystemExit(main())
