"""Git repository, worktree lifecycle, merge & push helpers (stdlib only)."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

from .cli_models import git_exe

from .storage import write_text_atomic

COMMON_AGENT_GITIGNORE_PATTERNS = (
    ".roadmap/",
    ".claude-flow/",
    ".swarm/",
    ".skilvault/",
    ".arc/",
    ".superpowers/",
    ".agentic-qe/",
    ".playwright-mcp/",
    "ruvector.db*",
    "agentdb.rvf*",
)

IGNORED_WORKTREE_PREFIXES = (
    ".roadmap/",
    ".claude-flow/",
    ".swarm/",
    ".claude/",
    ".skilvault/",
    ".arc/",
    ".superpowers/",
    ".agentic-qe/",
    ".playwright-mcp/",
)


def is_ignored_worktree_path(rel_path: str) -> bool:
    p = rel_path.strip().strip('"')
    if any(p == pref.rstrip("/") or p.startswith(pref) for pref in IGNORED_WORKTREE_PREFIXES):
        return True
    return p.startswith("ruvector.db") or p.startswith("agentdb.rvf")


def is_git_repo(repo_root: Path) -> bool:
    try:
        out = subprocess.check_output(
            [git_exe(), "-C", str(repo_root), "rev-parse", "--is-inside-work-tree"],
            stderr=subprocess.DEVNULL,
            text=True, encoding="utf-8", errors="replace",
            timeout=5,
        ).strip()
        return out == "true"
    except Exception:
        return False


def worktree_path_for(repo_root: Path, item_id: str) -> Path:
    return repo_root / ".roadmap" / "worktrees" / item_id


def _is_safe_worktree_path(repo_root: Path, wt: Path) -> bool:
    """Return True only if .roadmap, .roadmap/worktrees, and wt are non-symlinks strictly inside repo_root."""
    try:
        repo_real = repo_root.resolve()
        dot_roadmap = repo_root / ".roadmap"
        wt_root = dot_roadmap / "worktrees"
        for part in (dot_roadmap, wt_root, wt):
            if part.is_symlink():
                return False
        wt_real = wt.resolve()
        wt_root_real = wt_root.resolve()
        return (
            wt_root_real.is_relative_to(repo_real)
            and wt_real.is_relative_to(wt_root_real)
            and wt_real != wt_root_real
        )
    except OSError:
        return False


def worktree_branch_for(item_id: str) -> str:
    slug = re.sub(r"[^a-z0-9._-]+", "-", item_id.lower()).strip("-") or "ticket"
    return f"roadmap/{slug}"


def ensure_ticket_worktree(repo_root: Path, item_id: str) -> tuple[Path, str] | None:
    if not is_git_repo(repo_root):
        return None
    wt = worktree_path_for(repo_root, item_id)
    if not _is_safe_worktree_path(repo_root, wt):
        return None
    branch = worktree_branch_for(item_id)
    if (wt / ".git").exists():
        return wt, branch
    wt.parent.mkdir(parents=True, exist_ok=True)
    branch_exists = subprocess.run(
        [git_exe(), "-C", str(repo_root), "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"],
        check=False,
    ).returncode == 0
    cmd = (
        [git_exe(), "-C", str(repo_root), "worktree", "add", str(wt), branch]
        if branch_exists
        else [git_exe(), "-C", str(repo_root), "worktree", "add", "-b", branch, str(wt), "HEAD"]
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
    if not _is_safe_worktree_path(repo_root, wt):
        return False, f"Refusing unsafe or symlinked worktree path for {item_id}: {wt}"
    if wt.exists() and (wt / ".git").exists():
        status_res = subprocess.run(
            [git_exe(), "-C", str(wt), "status", "--porcelain"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace",
            check=False,
        )
        dirty_lines = [
            ln for ln in (status_res.stdout or "").splitlines()
            if ln.strip() and not is_ignored_worktree_path(ln[3:])
        ]
        if dirty_lines:
            return (
                False,
                f"Cannot mark {item_id} done: worktree {wt} has uncommitted changes ({len(dirty_lines)} path(s)). Commit and merge branch '{branch}' first or run 'roadmap.py finish'.",
            )
    branch_exists = subprocess.run(
        [git_exe(), "-C", str(repo_root), "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"],
        check=False,
    ).returncode == 0
    if not branch_exists:
        return True, ""
    anc_res = subprocess.run(
        [git_exe(), "-C", str(repo_root), "merge-base", "--is-ancestor", branch, "HEAD"],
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


def merge_and_cleanup_worktree(repo_root: Path, item_id: str, *, auto_commit: bool = False) -> tuple[bool, str]:
    if not is_git_repo(repo_root):
        return True, ""
    wt = worktree_path_for(repo_root, item_id)
    if not _is_safe_worktree_path(repo_root, wt):
        return False, f"Refusing unsafe or symlinked worktree path for {item_id}: {wt}"
    branch = worktree_branch_for(item_id)
    branch_exists = subprocess.run(
        [git_exe(), "-C", str(repo_root), "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"],
        check=False,
    ).returncode == 0
    if not wt.exists() and not branch_exists:
        return True, ""
    if wt.exists() and (wt / ".git").exists():
        status_res = subprocess.run(
            [git_exe(), "-C", str(wt), "status", "--porcelain"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace",
            check=False,
        )
        dirty_lines = [
            ln for ln in (status_res.stdout or "").splitlines()
            if ln.strip() and not is_ignored_worktree_path(ln[3:])
        ]
        if dirty_lines:
            if not auto_commit:
                return False, f"Worktree {wt} has uncommitted changes ({len(dirty_lines)} path(s)); commit or stash them before finishing."
            add_res = subprocess.run(
                [git_exe(), "-C", str(wt), "add", "-A"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True, encoding="utf-8", errors="replace",
                check=False,
            )
            if add_res.returncode != 0:
                return False, f"Failed to stage worktree changes for {item_id}: {(add_res.stderr or add_res.stdout).strip()}"
            # Unstage agent runtime files. Deleting them instead would commit the deletion of any the project tracks.
            leave_out = [*(pref.rstrip("/") for pref in IGNORED_WORKTREE_PREFIXES), ":(glob)ruvector.db*", ":(glob)agentdb.rvf*"]
            reset_res = subprocess.run(
                [git_exe(), "-C", str(wt), "reset", "-q", "--", *leave_out],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True, encoding="utf-8", errors="replace",
                check=False,
            )
            if reset_res.returncode != 0:
                return False, f"Failed to leave agent files out of the commit for {item_id}: {(reset_res.stderr or reset_res.stdout).strip()}"
            c_res = subprocess.run(
                [git_exe(), "-C", str(wt), "commit", "-m", f"chore(roadmap): auto-commit worktree changes for {item_id}"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True, encoding="utf-8", errors="replace",
                check=False,
            )
            if c_res.returncode != 0:
                return False, f"Failed to auto-commit worktree changes for {item_id}: {(c_res.stderr or c_res.stdout).strip()}"
    if branch_exists:
        saved_untracked_gi: str | None = None
        repo_gi = repo_root / ".gitignore"
        if repo_gi.exists() and repo_gi.is_file() and not repo_gi.is_symlink():
            gi_st = subprocess.run(
                [git_exe(), "-C", str(repo_root), "status", "--porcelain", "--", ".gitignore"],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True, encoding="utf-8", errors="replace",
                check=False,
            ).stdout or ""
            br_gi = subprocess.run(
                [git_exe(), "-C", str(repo_root), "diff", "--name-only", f"HEAD..{branch}", "--", ".gitignore"],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True, encoding="utf-8", errors="replace",
                check=False,
            ).stdout or ""
            if gi_st.strip().startswith("??") and br_gi.strip():
                try:
                    saved_untracked_gi = repo_gi.read_text(encoding="utf-8", errors="replace")
                    repo_gi.unlink()
                except OSError:
                    saved_untracked_gi = None
        merge_res = subprocess.run(
            [git_exe(), "-C", str(repo_root), "merge", "--no-edit", branch],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace",
            check=False,
        )
        if merge_res.returncode != 0:
            err_msg = (merge_res.stderr or merge_res.stdout or "merge conflict").strip()
            subprocess.run(
                [git_exe(), "-C", str(repo_root), "merge", "--abort"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
            if saved_untracked_gi is not None and not repo_gi.exists():
                try:
                    write_text_atomic(repo_gi, saved_untracked_gi, allowed_root=repo_root)
                except OSError:
                    pass
            return False, f"Failed to merge branch '{branch}': {err_msg}"
        if saved_untracked_gi is not None:
            _append_missing_gitignore_patterns(repo_root, COMMON_AGENT_GITIGNORE_PATTERNS)
    if wt.exists():
        # Clean ignored agent runtime directories so `git worktree remove` succeeds without --force
        for pref in IGNORED_WORKTREE_PREFIXES:
            r_dir = wt / pref.rstrip("/")
            if r_dir.exists() and not r_dir.is_symlink():
                try:
                    shutil.rmtree(r_dir)
                except OSError:
                    pass
        rm_res = subprocess.run(
            [git_exe(), "-C", str(repo_root), "worktree", "remove", str(wt)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        if rm_res.returncode != 0 and wt.exists():
            subprocess.run(
                [git_exe(), "-C", str(repo_root), "worktree", "remove", "--force", str(wt)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
    if branch_exists:
        subprocess.run(
            [git_exe(), "-C", str(repo_root), "branch", "-d", branch],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
    return True, ""


def git_short_head(repo_root: Path) -> str | None:
    try:
        out = subprocess.check_output(
            [git_exe(), "-C", str(repo_root), "rev-parse", "--short", "HEAD"],
            stderr=subprocess.DEVNULL,
            text=True, encoding="utf-8", errors="replace",
            timeout=5,
        ).strip()
        return out or None
    except Exception:
        return None


def _gitignore_covers(existing_lines: set[str], pat: str) -> bool:
    """Return True if an existing .gitignore rule already covers `pat`."""
    if pat in existing_lines or f"/{pat}" in existing_lines:
        return True
    if pat.endswith("/"):
        bare = pat.rstrip("/")
        if bare in existing_lines or f"/{bare}" in existing_lines or f"{pat}**" in existing_lines or f"/{pat}**" in existing_lines:
            return True
    return False


def _append_missing_gitignore_patterns(repo_root: Path, patterns: tuple[str, ...]) -> None:
    repo_gi = repo_root / ".gitignore"
    if repo_gi.is_symlink():
        return
    cur_gi = ""
    if repo_gi.exists():
        if not repo_gi.is_file():
            return
        cur_gi = repo_gi.read_text(encoding="utf-8", errors="replace")
    existing_gi = {
        ln.strip()
        for ln in cur_gi.splitlines()
        if ln.strip() and not ln.lstrip().startswith("#")
    }
    missing_gi = [pat for pat in patterns if not _gitignore_covers(existing_gi, pat)]
    if not missing_gi:
        return
    sep = "" if not cur_gi else ("\n" if cur_gi.endswith("\n") else "\n\n")
    block = "# Local agent & roadmap runtime state\n" + "\n".join(missing_gi) + "\n"
    write_text_atomic(repo_gi, cur_gi + sep + block, allowed_root=repo_root)


def ensure_roadmap_gitignored(repo_root: Path) -> None:
    """Shield target repositories from accidentally staging `.roadmap/` and local agent runtime directories."""
    rm_dir = repo_root / ".roadmap"
    try:
        rm_dir.mkdir(parents=True, exist_ok=True)
        gi = rm_dir / ".gitignore"
        if not gi.exists() and not gi.is_symlink():
            write_text_atomic(gi, "# Generated by roadmap.py — do not commit runtime state\n*\n", allowed_root=rm_dir)
        dot_git = repo_root / ".git"
        is_primary_worktree = dot_git.exists() and not dot_git.is_symlink() and dot_git.is_dir()
        if is_primary_worktree:
            seeded_marker = rm_dir / ".gitignore-seeded"
            if not seeded_marker.exists() and not seeded_marker.is_symlink():
                _append_missing_gitignore_patterns(repo_root, COMMON_AGENT_GITIGNORE_PATTERNS)
                write_text_atomic(seeded_marker, "1\n", allowed_root=rm_dir)
            exclude = dot_git / "info" / "exclude"
            if exclude.exists() and exclude.is_file() and not exclude.is_symlink():
                cur = exclude.read_text(encoding="utf-8", errors="replace")
                existing = {ln.strip() for ln in cur.splitlines() if ln.strip() and not ln.lstrip().startswith("#")}
                exclude_patterns = COMMON_AGENT_GITIGNORE_PATTERNS + (
                    "/mockups/*.html",
                    "/mockups/**/*.html",
                    "/docs/mockups/*.html",
                    "/docs/mockups/**/*.html",
                )
                missing = [pat for pat in exclude_patterns if not _gitignore_covers(existing, pat)]
                if missing:
                    sep = "" if (not cur or cur.endswith("\n")) else "\n"
                    with open(exclude, "a", encoding="utf-8") as fh:
                        fh.write(sep + "\n".join(missing) + "\n")
    except OSError:
        pass


def auto_commit_and_push_roadmap(roadmap_path: Path, item_id: str) -> tuple[bool, str]:
    """Commit only ROADMAP.md (never unrelated dirty files) and push current branch to origin if configured."""
    resolved = roadmap_path.resolve()
    repo_root = resolved.parent
    if not is_git_repo(repo_root):
        return False, ""
    rel_rm = resolved.name
    committed = False
    subprocess.run(
        [git_exe(), "-C", str(repo_root), "add", "--", rel_rm],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    has_staged = subprocess.run(
        [git_exe(), "-C", str(repo_root), "diff", "--cached", "--quiet", "--", rel_rm],
        check=False,
    ).returncode != 0
    if has_staged:
        c_res = subprocess.run(
            [git_exe(), "-C", str(repo_root), "commit", "-m", f"chore(roadmap): mark {item_id} done", "--", rel_rm],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace",
            check=False,
        )
        if c_res.returncode != 0:
            err = (c_res.stderr or c_res.stdout or "git commit failed").strip()
            return False, f"Auto-commit failed: {err}"
        committed = True
    has_origin = subprocess.run(
        [git_exe(), "-C", str(repo_root), "remote", "get-url", "origin"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    ).returncode == 0
    if not has_origin:
        return True, "Committed ROADMAP.md locally (no origin remote)" if committed else "No origin remote configured"
    try:
        p_res = subprocess.run(
            [git_exe(), "-C", str(repo_root), "push", "origin", "HEAD"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace",
            timeout=30,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return False, "Auto-push timed out after 30s"
    if p_res.returncode != 0:
        err = (p_res.stderr or p_res.stdout or "git push failed").strip()
        return False, f"Auto-push failed: {err}"
    return True, "Committed ROADMAP.md and pushed to origin" if committed else "Pushed to origin"
