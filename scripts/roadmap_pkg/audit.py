"""Standalone read-only codebase audit runner, markdown parser, and ROADMAP importer (stdlib only)."""

from __future__ import annotations

import datetime
import json
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

from . import ROADMAP_SCRIPT, SKILL_ROOT, resolve_override
from .cli_models import (
    _sanitize_model_id,
    command_for_cli,
    effective_audit_config,
)
from .parser import derive_project_prefix, parse_roadmap
from .runner import (
    _detached_popen_kwargs,
    _format_stream_line,
    _pid_is_alive,
    _terminate_pid,
)
from .storage import (
    _ensure_safe_target,
    _is_safe_contained_path,
    load_config,
    runs_dir_for,
    write_text_atomic,
)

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
    return SKILL_ROOT / "audit" / "WORKFLOW.md"


def _audit_renderer_path() -> Path:
    return SKILL_ROOT / "audit" / "scripts" / "render_audit_html.py"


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


def _audits_dir_for(roadmap_path: Path) -> Path:
    return roadmap_path.resolve().parent / "docs" / "audits"


def list_audit_reports(roadmap_path: Path) -> list[dict]:
    repo_root = roadmap_path.resolve().parent
    audits_dir = _audits_dir_for(roadmap_path)
    if not audits_dir.exists() or audits_dir.is_symlink():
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
            "file": str(p.relative_to(repo_root)),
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
    if not audits_dir.exists() or audits_dir.is_symlink():
        return None
    cand = (repo_root / rel_file.strip()).resolve()
    if (
        cand.suffix.lower() == ".md"
        and cand.is_file()
        and not cand.is_symlink()
        and _is_safe_contained_path(cand, audits_dir)
    ):
        return cand
    return None


def latest_audit_md_path(roadmap_path: Path) -> Path | None:
    audits_dir = _audits_dir_for(roadmap_path)
    if not audits_dir.exists() or audits_dir.is_symlink():
        return None
    files = [p for p in audits_dir.glob("audit-*.md") if p.is_file() and not p.is_symlink()]
    if not files:
        return None
    files.sort(key=lambda p: (p.stat().st_mtime, p.name), reverse=True)
    return files[0]


def previous_audit_md_path(roadmap_path: Path, exclude: Path | None = None) -> Path | None:
    audits_dir = _audits_dir_for(roadmap_path)
    if not audits_dir.exists() or audits_dir.is_symlink():
        return None
    excluded = exclude.resolve() if exclude else None
    files = [
        p for p in audits_dir.glob("audit-*.md")
        if p.is_file() and not p.is_symlink() and (excluded is None or p.resolve() != excluded)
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
    if not audits_dir.exists() or audits_dir.is_symlink():
        return False, "No docs/audits directory found.", []
    raw = (rel_file or "").strip()
    if not raw:
        return False, "Missing audit report path.", []
    target = (repo_root / raw).resolve()
    if target.suffix.lower() not in (".md", ".html") or not _is_safe_contained_path(target, audits_dir):
        return False, "Invalid audit report path.", []
    stem = target.stem
    candidates = [audits_dir / f"{stem}{ext}" for ext in (".md", ".html", ".json")]
    deleted: list[str] = []
    for cand in candidates:
        if cand.exists() and cand.is_file() and not cand.is_symlink() and _is_safe_contained_path(cand, audits_dir):
            try:
                cand.unlink()
                deleted.append(str(cand.relative_to(repo_root)))
            except OSError:
                pass
    if not deleted:
        return False, "Audit report not found.", []
    # Clear AUDIT.log when no audit reports remain so the console starts clean
    if not latest_audit_md_path(roadmap_path):
        rdir = runs_dir_for(roadmap_path)
        lp = audit_log_path_for(roadmap_path)
        if lp.exists() and lp.is_file() and not lp.is_symlink() and _is_safe_contained_path(lp, rdir):
            try:
                lp.unlink()
                deleted.append(str(lp.relative_to(repo_root)))
            except OSError:
                pass
    return True, f"Deleted {len(deleted)} audit file(s).", deleted


def delete_all_audit_reports(roadmap_path: Path) -> tuple[bool, str, list[str]]:
    if active_audit_info(roadmap_path):
        return False, "Cannot delete audit reports while an audit is running.", []
    repo_root = roadmap_path.resolve().parent
    audits_dir = _audits_dir_for(roadmap_path)
    deleted: list[str] = []
    if audits_dir.exists() and not audits_dir.is_symlink():
        for cand in sorted(audits_dir.iterdir()):
            if (
                cand.is_file()
                and not cand.is_symlink()
                and cand.suffix.lower() in (".md", ".html", ".json")
                and _is_safe_contained_path(cand, audits_dir)
            ):
                try:
                    cand.unlink()
                    deleted.append(str(cand.relative_to(repo_root)))
                except OSError:
                    pass
    rdir = runs_dir_for(roadmap_path)
    lp = audit_log_path_for(roadmap_path)
    if lp.exists() and lp.is_file() and not lp.is_symlink() and _is_safe_contained_path(lp, rdir):
        try:
            lp.unlink()
            deleted.append(str(lp.relative_to(repo_root)))
        except OSError:
            pass
    if not deleted:
        return False, "No audit reports found to delete.", []
    return True, f"Deleted {len(deleted)} audit file(s).", deleted


def import_audit_findings_to_roadmap(
    roadmap_path: Path,
    finding_nums: list[int],
    rel_file: str | None = None,
) -> list[str]:
    latest = parse_latest_audit(roadmap_path, rel_file=rel_file)
    if not latest.get("exists"):
        return []
    wanted = {int(n) for n in finding_nums}
    items = parse_roadmap(roadmap_path)
    existing_titles = [it.title for it in items if it.title]
    selected = [
        f for f in latest["findings"]
        if int(f["num"]) in wanted and not any(f["title"] in t for t in existing_titles)
    ]
    if not selected:
        return []
    # Detect the repo's dominant ID prefix (falling back to project-derived initials like FC, MC) and highest numeric suffix
    default_prefix = derive_project_prefix(roadmap_path.resolve().parent.name)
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
    new_ids: list[str] = []
    m_date = re.search(r"audit-(\d{4}-\d{2}-\d{2}(?:-\d+)?)\.md$", str(latest.get("file", "")), re.IGNORECASE)
    audit_date_tag = f" [Audit {m_date.group(1)}]" if m_date else f" [Audit {datetime.date.today().isoformat()}]"
    block_lines: list[str] = [f"\n### [Epic] Codebase Audit Remediation ({latest['file']})"]
    for f in selected:
        max_num += 1
        nid = f"{prefix}-{max_num:0{pad}d}"
        new_ids.append(nid)
        loc = f" (`{f['location']}`)" if f.get("location") else ""
        block_lines.append(f"- [ ] `{nid}` [{f['sev']} {f['category']}]{audit_date_tag} {f['title']}{loc}")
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
    _cmd_fn = resolve_override("command_for_cli", command_for_cli)
    resolved = (
        _cmd_fn(chosen_cli, prompt, model=chosen_model)
        if chosen_model
        else _cmd_fn(chosen_cli, prompt)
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
                    render_cmd = [sys.executable, "-B", str(renderer), str(latest_md)]
                    prev_md = previous_audit_md_path(roadmap_path, exclude=latest_md)
                    if prev_md:
                        render_cmd.extend(["--compare", str(prev_md)])
                    subprocess.run(
                        render_cmd,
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
        str(ROADMAP_SCRIPT),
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


