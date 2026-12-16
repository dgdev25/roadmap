"""Atomic file writes, cross-process locking, config & history storage (stdlib only)."""

from __future__ import annotations

import contextlib
import datetime
import hashlib
import json
import os
import tempfile
import threading
import time
from pathlib import Path

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None  # type: ignore[assignment]

try:
    import msvcrt
except ImportError:  # pragma: no cover - POSIX fallback
    msvcrt = None  # type: ignore[assignment]

_FILE_LOCK = threading.Lock()
MAX_PARALLEL_LIMIT = 4


def runs_dir_for(roadmap_path: Path) -> Path:
    return roadmap_path.resolve().parent / ".roadmap" / "runs"


def history_path_for(roadmap_path: Path) -> Path:
    return roadmap_path.resolve().parent / ".roadmap" / "history.json"


def load_history(roadmap_path: Path) -> dict[str, str]:
    hp = history_path_for(roadmap_path)
    repo_root = roadmap_path.resolve().parent
    if hp.exists() and _is_safe_contained_path(hp, repo_root):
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
        if allowed_root.is_symlink() or path.is_symlink():
            return False
        root_real = allowed_root.resolve()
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


def write_text_atomic(path: Path, text: str, *, allowed_root: Path | None = None) -> None:
    """Atomically write UTF-8 text via mkstemp + os.replace, refusing symlinks."""
    if allowed_root is not None:
        _ensure_safe_target(path, allowed_root)
    elif path.is_symlink():
        raise ValueError(f"Refusing to overwrite symlink: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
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


def clamp_max_parallel(value: object) -> int:
    try:
        n = int(value or 1)
    except (TypeError, ValueError):
        n = 1
    return max(1, min(MAX_PARALLEL_LIMIT, n))


@contextlib.contextmanager
def roadmap_lock(roadmap_path: Path):
    """Cross-process exclusive lock serializing git merges and ROADMAP.md mutations (POSIX fcntl + Windows msvcrt)."""
    repo_root = roadmap_path.resolve().parent
    rdir = runs_dir_for(roadmap_path).parent
    lock_path = rdir / "merge.lock"
    if not _is_safe_contained_path(rdir, repo_root) or not _is_safe_contained_path(lock_path, repo_root):
        raise ValueError(f"Refusing unsafe or symlinked lock path outside {repo_root}: {lock_path}")
    rdir.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a+", encoding="utf-8") as fh:
        locked_msvcrt = False
        if fcntl is not None:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        elif msvcrt is not None:
            fh.seek(0, os.SEEK_END)
            if fh.tell() == 0:
                fh.write("0")
                fh.flush()
            fh.seek(0)
            deadline = time.monotonic() + 60.0
            while True:
                try:
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(0.05)
            locked_msvcrt = True
        try:
            yield
        finally:
            if fcntl is not None:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            elif locked_msvcrt and msvcrt is not None:
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)


def record_completion_time(roadmap_path: Path, item_id: str) -> None:
    hist = load_history(roadmap_path)
    hist[item_id.upper()] = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    hp = history_path_for(roadmap_path)
    write_text_atomic(hp, json.dumps(hist, indent=2, sort_keys=True) + "\n", allowed_root=roadmap_path.resolve().parent)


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
                out["auto_start_chain"] = bool(out.get("auto_start_chain", False))
                out["worktrees"] = bool(out.get("worktrees", True))
                out["plan_approval"] = bool(out.get("plan_approval", False))
                out["mockup_first"] = bool(out.get("mockup_first", True))
                out["auto_push"] = bool(out.get("auto_push", False))
                out["auto_failover"] = bool(out.get("auto_failover", False))
                return out
        except Exception:
            pass
    return {
        "auto_start": False,
        "auto_start_chain": False,
        "worktrees": True,
        "plan_approval": False,
        "mockup_first": True,
        "auto_push": False,
        "auto_failover": False,
    }


_CONFIG_LOCK = threading.Lock()


def save_config(roadmap_path: Path, updates: dict) -> dict:
    with _CONFIG_LOCK:
        cp = config_path_for(roadmap_path)
        merged = load_config(roadmap_path)
        merged.update(updates)
        merged["auto_start"] = bool(merged.get("auto_start", False))
        merged["auto_start_chain"] = bool(merged.get("auto_start_chain", False))
        merged["worktrees"] = bool(merged.get("worktrees", True))
        merged["plan_approval"] = bool(merged.get("plan_approval", False))
        merged["mockup_first"] = bool(merged.get("mockup_first", True))
        merged["auto_push"] = bool(merged.get("auto_push", False))
        merged["auto_failover"] = bool(merged.get("auto_failover", False))
        write_text_atomic(cp, json.dumps(merged, indent=2) + "\n", allowed_root=cp.parent)
        return merged
