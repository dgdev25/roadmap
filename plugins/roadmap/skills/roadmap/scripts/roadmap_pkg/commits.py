"""Live git commit & diff inspection for /roadmap ticket runs (stdlib only)."""

from __future__ import annotations

import datetime
import re
import subprocess
from pathlib import Path

from .cli_models import git_exe

from .git_ops import is_git_repo, worktree_branch_for, worktree_path_for

SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")


def _relative_time(iso_str: str) -> str:
    if not iso_str:
        return ""
    try:
        dt = datetime.datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
        now = datetime.datetime.now(datetime.timezone.utc)
        delta = max(0, int((now - dt.astimezone(datetime.timezone.utc)).total_seconds()))
        if delta < 60:
            return f"{delta}s ago"
        if delta < 3600:
            return f"{delta // 60}m ago"
        if delta < 86400:
            return f"{delta // 3600}h ago"
        return f"{delta // 86400}d ago"
    except Exception:
        return iso_str[:16]


def _infer_stage(msg: str, body: str, author: str) -> str:
    hay = f"{msg}\n{body}\n{author}".lower()
    if any(k in hay for k in ("tester", "verify", "verification", "test suite", "phpunit", "pytest", "unittest")):
        return "tester"
    if any(k in hay for k in ("planner", "plan:")):
        return "planner"
    if any(k in hay for k in ("merge branch", "merged", "human")):
        return "human"
    return "builder"


def _parse_commit_files(repo_root: Path, full_sha: str) -> list[dict]:
    """Return [{status, path, add, del}] for a commit via git show --numstat and --name-status."""
    status_map: dict[str, str] = {}
    ns = subprocess.run(
        [git_exe(), "-C", str(repo_root), "show", "--format=", "--name-status", full_sha],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True, encoding="utf-8", errors="replace",
        timeout=10,
        check=False,
    )
    if ns.returncode == 0:
        for ln in (ns.stdout or "").splitlines():
            parts = ln.split("\t")
            if len(parts) >= 2:
                code = parts[0].strip()[:1].upper() or "M"
                path = parts[-1].strip()
                status_map[path] = code

    files: list[dict] = []
    num = subprocess.run(
        [git_exe(), "-C", str(repo_root), "show", "--format=", "--numstat", full_sha],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True, encoding="utf-8", errors="replace",
        timeout=10,
        check=False,
    )
    if num.returncode == 0:
        for ln in (num.stdout or "").splitlines():
            parts = ln.split("\t")
            if len(parts) >= 3:
                a_raw, d_raw, path = parts[0].strip(), parts[1].strip(), parts[2].strip()
                add_n = int(a_raw) if a_raw.isdigit() else 0
                del_n = int(d_raw) if d_raw.isdigit() else 0
                files.append({
                    "status": status_map.get(path, "M"),
                    "path": path,
                    "add": add_n,
                    "del": del_n,
                })
    return files


def _list_local_branches(repo_root: Path) -> set[str]:
    res = subprocess.run(
        [git_exe(), "-C", str(repo_root), "for-each-ref", "--format=%(refname:short)", "refs/heads/"],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True, encoding="utf-8", errors="replace",
        timeout=5,
        check=False,
    )
    if res.returncode != 0:
        return set()
    return {ln.strip() for ln in (res.stdout or "").splitlines() if ln.strip()}


def _git_log_commits(repo_root: Path, rev_range: str, *, max_count: int = 40) -> list[dict]:
    fmt = "%x1e%H%x1f%h%x1f%an%x1f%aI%x1f%s%x1f%b%x1f"
    res = subprocess.run(
        [git_exe(), "-C", str(repo_root), "log", f"-n{max_count}", f"--format={fmt}", "--numstat", "--summary", rev_range],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True, encoding="utf-8", errors="replace",
        timeout=10,
        check=False,
    )
    if res.returncode != 0 or not (res.stdout or "").strip():
        return []
    commits: list[dict] = []
    for rec in res.stdout.split("\x1e"):
        if not rec.strip():
            continue
        fields = rec.split("\x1f")
        if len(fields) < 6:
            continue
        full_sha = fields[0].strip()
        short_sha = fields[1].strip()
        author = fields[2].strip()
        iso = fields[3].strip()
        subject = fields[4].strip()
        body = fields[5].strip()
        tail = fields[6] if len(fields) > 6 else ""
        status_map: dict[str, str] = {}
        raw_files: list[tuple[str, int, int]] = []
        for ln in tail.splitlines():
            s = ln.strip()
            if not s:
                continue
            m_add = re.match(r"^create mode \d+\s+(.+)$", s)
            if m_add:
                status_map[m_add.group(1).strip()] = "A"
                continue
            m_del = re.match(r"^delete mode \d+\s+(.+)$", s)
            if m_del:
                status_map[m_del.group(1).strip()] = "D"
                continue
            if s.startswith("rename "):
                continue
            parts = ln.split("\t")
            if len(parts) >= 3:
                a_raw, d_raw, path = parts[0].strip(), parts[1].strip(), parts[2].strip()
                add_n = int(a_raw) if a_raw.isdigit() else 0
                del_n = int(d_raw) if d_raw.isdigit() else 0
                raw_files.append((path, add_n, del_n))
        files = [
            {
                "status": "R" if " => " in path else status_map.get(path, "M"),
                "path": path,
                "add": add_n,
                "del": del_n,
            }
            for path, add_n, del_n in raw_files
        ]
        commits.append({
            "sha": short_sha,
            "full_sha": full_sha,
            "msg": subject,
            "body": body,
            "author": author,
            "stage": _infer_stage(subject, body, author),
            "time_iso": iso,
            "time_rel": _relative_time(iso),
            "files": files,
            "add": sum(f["add"] for f in files),
            "del": sum(f["del"] for f in files),
        })
    return commits


def _git_single_commit(repo_root: Path, sha: str) -> list[dict]:
    if not sha or not SHA_RE.match(sha.strip()):
        return []
    return _git_log_commits(repo_root, f"{sha.strip()}^..{sha.strip()}", max_count=1) or _git_log_commits(
        repo_root, sha.strip(), max_count=1
    )


def _git_current_branch(repo_root: Path) -> str:
    res = subprocess.run(
        [git_exe(), "-C", str(repo_root), "rev-parse", "--abbrev-ref", "HEAD"],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True, encoding="utf-8", errors="replace",
        timeout=5,
        check=False,
    )
    return (res.stdout or "").strip() or "main"


def _git_short_rev(repo_root: Path, rev: str) -> str:
    res = subprocess.run(
        [git_exe(), "-C", str(repo_root), "rev-parse", "--short", rev],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True, encoding="utf-8", errors="replace",
        timeout=5,
        check=False,
    )
    return (res.stdout or "").strip()


def _branch_exists(repo_root: Path, branch: str) -> bool:
    return (
        subprocess.run(
            [git_exe(), "-C", str(repo_root), "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"],
            check=False,
        ).returncode
        == 0
    )


def list_run_commits(
    roadmap_path: Path,
    items: list,
    active_runs: list[dict],
    extract_completed_sha_fn,
    *,
    ticket_id: str | None = None,
) -> dict:
    """Return structured accumulated commits per ticket run (unmerged branches + merged SHAs)."""
    repo_root = roadmap_path.resolve().parent
    if not is_git_repo(repo_root):
        return {"is_git": False, "base_branch": "", "head_sha": "", "runs": []}

    base_branch = _git_current_branch(repo_root)
    head_sha = _git_short_rev(repo_root, "HEAD")
    local_branches = _list_local_branches(repo_root)
    active_by_id = {str(r.get("id", "")).upper(): r for r in active_runs}
    wanted = ticket_id.strip().upper() if ticket_id else None

    runs: list[dict] = []
    for it in items:
        tid = it.id
        if wanted and tid.upper() != wanted:
            continue
        branch = worktree_branch_for(tid)
        has_branch = branch in local_branches
        has_wt = worktree_path_for(repo_root, tid).exists()
        active_run = active_by_id.get(tid.upper())

        # Completed SHA from item details if done
        comp_sha = ""
        for ln in getattr(it, "details", []) or []:
            s = extract_completed_sha_fn(ln)
            if s:
                comp_sha = s
                break
        if not comp_sha:
            m = re.search(r"\b([0-9a-f]{7,12})\b", getattr(it, "title", "") or "")
            if m and it.status == "done":
                comp_sha = m.group(1)

        # Only include tickets that have an active run, worktree/branch, are in_progress, or have a completed SHA
        if not (has_branch or has_wt or active_run or it.status == "in_progress" or comp_sha or wanted):
            continue

        commits: list[dict] = []
        unmerged = False
        if has_branch:
            commits = _git_log_commits(repo_root, f"HEAD..{branch}", max_count=50)
            unmerged = len(commits) > 0
        if not commits and comp_sha:
            commits = _git_single_commit(repo_root, comp_sha)

        if active_run:
            st = active_run.get("stage") or "running"
            state = f"Running · {st.capitalize()}"
            state_tone = "brand"
        elif unmerged:
            state = f"Unmerged · {len(commits)} commit{'s' if len(commits) != 1 else ''}"
            state_tone = "amber"
        elif it.status == "done":
            state = f"Merged to {base_branch}"
            state_tone = "green"
        elif has_branch or has_wt:
            state = "Clean worktree · 0 commits"
            state_tone = "gray"
        else:
            state = "In Progress · 0 commits"
            state_tone = "gray"

        unique_files: set[str] = set()
        total_add = 0
        total_del = 0
        for c in commits:
            total_add += int(c.get("add", 0))
            total_del += int(c.get("del", 0))
            for f in c.get("files", []):
                unique_files.add(f["path"])

        runs.append({
            "id": tid,
            "title": it.title,
            "status": it.status,
            "tags": list(getattr(it, "tags", []) or []),
            "branch": branch if has_branch else f"merged → {base_branch}",
            "has_branch": has_branch,
            "unmerged": unmerged,
            "base": f"{base_branch}@{head_sha}" if head_sha else base_branch,
            "state": state,
            "state_tone": state_tone,
            "commit_count": len(commits),
            "file_count": len(unique_files),
            "add": total_add,
            "del": total_del,
            "commits": commits,
        })

    # Include audit/run-* branches so automated audit fixes can be reviewed in /commits
    audit_base = base_branch
    if audit_base.startswith("audit/run-"):
        for cand_base in ("main", "master"):
            if cand_base in local_branches:
                audit_base = cand_base
                break
    for abr in sorted(b for b in local_branches if b.startswith("audit/run-")):
        audit_id = abr.replace("audit/", "AUDIT-").upper()
        if wanted and audit_id != wanted:
            continue
        rng = f"{audit_base}..{abr}" if abr != audit_base else f"HEAD~20..{abr}"
        a_commits = _git_log_commits(repo_root, rng, max_count=50)
        a_unmerged = len(a_commits) > 0 and abr != audit_base
        a_files: set[str] = set()
        a_add = 0
        a_del = 0
        for c in a_commits:
            a_add += int(c.get("add", 0))
            a_del += int(c.get("del", 0))
            for f in c.get("files", []):
                a_files.add(f["path"])
        runs.append({
            "id": audit_id,
            "title": f"Audit Loop ({abr})",
            "status": "in_progress",
            "tags": ["Audit"],
            "branch": abr,
            "has_branch": True,
            "unmerged": a_unmerged,
            "base": f"{audit_base}@{head_sha}" if head_sha else audit_base,
            "state": (
                f"Unmerged · {len(a_commits)} commit{'s' if len(a_commits) != 1 else ''}"
                if a_unmerged
                else f"Audit · {len(a_commits)} commit{'s' if len(a_commits) != 1 else ''}"
            ),
            "state_tone": "amber" if a_unmerged else "gray",
            "commit_count": len(a_commits),
            "file_count": len(a_files),
            "add": a_add,
            "del": a_del,
            "commits": a_commits,
        })

    # Sort: unmerged & running first, then in_progress, then done
    def _sort_key(r: dict) -> tuple[int, int, str]:
        prio = 0 if r["unmerged"] else (1 if r["state_tone"] == "brand" else (2 if r["status"] == "in_progress" else 3))
        return (prio, -r["commit_count"], r["id"])

    runs.sort(key=_sort_key)
    return {
        "is_git": True,
        "base_branch": base_branch,
        "head_sha": head_sha,
        "runs": runs,
    }


def summarize_run_commits(repo_root: Path, items: list) -> dict:
    """Fast per-ticket unmerged commit counts for board topbar badge and card chips."""
    if not any((p / ".git").exists() for p in (repo_root, *repo_root.parents)):
        return {"unmerged_runs": 0, "by_id": {}}
    if not is_git_repo(repo_root):
        return {"unmerged_runs": 0, "by_id": {}}
    # List all roadmap/* and audit/run-* branches in one fast git call
    res = subprocess.run(
        [
            "git",
            "-C",
            str(repo_root),
            "for-each-ref",
            "--format=%(refname:short)",
            "refs/heads/roadmap/",
            "refs/heads/audit/",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True, encoding="utf-8", errors="replace",
        timeout=5,
        check=False,
    )
    existing_branches = {ln.strip() for ln in (res.stdout or "").splitlines() if ln.strip()}
    by_id: dict[str, dict] = {}
    unmerged_runs = 0
    for it in items:
        branch = worktree_branch_for(it.id)
        if branch in existing_branches:
            cnt_res = subprocess.run(
                [git_exe(), "-C", str(repo_root), "rev-list", "--count", f"HEAD..{branch}"],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True, encoding="utf-8", errors="replace",
                timeout=5,
                check=False,
            )
            cnt = int((cnt_res.stdout or "0").strip()) if (cnt_res.stdout or "").strip().isdigit() else 0
            if cnt > 0:
                unmerged_runs += 1
                by_id[it.id.upper()] = {"count": cnt, "unmerged": True, "branch": branch}
    for abr in sorted(b for b in existing_branches if b.startswith("audit/run-")):
        cnt_res = subprocess.run(
            [git_exe(), "-C", str(repo_root), "rev-list", "--count", f"HEAD..{abr}"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True, encoding="utf-8", errors="replace",
            timeout=5,
            check=False,
        )
        cnt = int((cnt_res.stdout or "0").strip()) if (cnt_res.stdout or "").strip().isdigit() else 0
        if cnt > 0:
            unmerged_runs += 1
            by_id[abr.replace("audit/", "AUDIT-").upper()] = {"count": cnt, "unmerged": True, "branch": abr}
    return {"unmerged_runs": unmerged_runs, "by_id": by_id}


def get_commit_diff(repo_root: Path, sha: str, file_path: str | None = None, *, max_bytes: int = 60000) -> dict:
    """Return parsed unified diff lines for a validated commit SHA (and optional file path)."""
    clean_sha = (sha or "").strip()
    if not SHA_RE.match(clean_sha):
        return {"ok": False, "error": "Invalid commit SHA"}
    if not is_git_repo(repo_root):
        return {"ok": False, "error": "Not a git repository"}
    cmd = [git_exe(), "-C", str(repo_root), "show", "--format=", "--unified=3", clean_sha]
    if file_path:
        clean_fp = file_path.strip()
        if clean_fp.startswith("-") or "\x00" in clean_fp:
            return {"ok": False, "error": "Invalid file path"}
        cmd.extend(["--", clean_fp])
    res = subprocess.run(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True, encoding="utf-8", errors="replace",
        timeout=10,
        check=False,
    )
    if res.returncode != 0:
        return {"ok": False, "error": (res.stderr or "git show failed").strip()}
    raw = res.stdout or ""
    truncated = len(raw) > max_bytes
    if truncated:
        raw = raw[:max_bytes]
    lines: list[dict[str, str]] = []
    for ln in raw.splitlines():
        if ln.startswith("@@"):
            kind = "hunk"
        elif ln.startswith("+") and not ln.startswith("+++"):
            kind = "add"
        elif ln.startswith("-") and not ln.startswith("---"):
            kind = "del"
        elif ln.startswith(("diff --git", "index ", "--- ", "+++ ")):
            kind = "meta"
        else:
            kind = "ctx"
        lines.append({"t": kind, "s": ln})
    return {"ok": True, "sha": clean_sha, "file": file_path or "", "truncated": truncated, "lines": lines}
