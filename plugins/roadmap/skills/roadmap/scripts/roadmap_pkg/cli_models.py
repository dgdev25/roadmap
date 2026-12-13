"""Coding CLI detection, dynamic model discovery, and CLI command builders (stdlib only)."""

from __future__ import annotations

import concurrent.futures
import datetime
import json
import os
import re
import shutil
import ssl
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

SUPPORTED_CLIS = ("claude", "codex", "agy", "grok")


def which_safe(cmd: str, path: str | None = None) -> str | None:
    """Resolve an executable on PATH without searching the current working directory.

    On Windows, shutil.which() prepends os.curdir ahead of PATH unless
    NoDefaultCurrentDirectoryInExePath is set, which lets an untrusted cloned
    repository hijack binary resolution via a repo-local executable.
    """
    raw_path = os.environ.get("PATH", "") if path is None else path
    if not raw_path:
        return None
    parts = [p for p in raw_path.split(os.pathsep) if p and p.strip() not in (".", "./", ".\\")]
    if not parts:
        return None
    clean_path = os.pathsep.join(parts)
    if sys.platform == "win32":
        os.environ.setdefault("NoDefaultCurrentDirectoryInExePath", "1")
    found = shutil.which(cmd, path=clean_path)
    if not found:
        return None
    try:
        cwd_real = Path.cwd().resolve()
    except OSError:
        # CWD was deleted (e.g. a reaped git worktree): found binary cannot be inside it.
        return found
    try:
        found_dir = Path(found).resolve().parent
        if found_dir == cwd_real:
            explicit_dirs = {Path(p).resolve() for p in parts if Path(p).is_absolute()}
            if cwd_real not in explicit_dirs:
                return None
    except OSError:
        return None
    return found


def git_exe() -> str:
    """Resolve `git` via which_safe() so Windows never executes a repo-local git.exe."""
    exe = which_safe("git")
    if not exe:
        raise FileNotFoundError("git executable not found on system PATH")
    return exe


def detect_installed_clis() -> list[str]:
    return [name for name in SUPPORTED_CLIS if which_safe(name)]


def default_roles(installed: list[str]) -> dict[str, str]:
    if len(installed) >= 3:
        return {"planner": installed[0], "builder": installed[1], "tester": installed[2]}
    if len(installed) == 2:
        return {"planner": installed[0], "builder": installed[1], "tester": installed[0]}
    if len(installed) == 1:
        return {"planner": "none", "builder": installed[0], "tester": "none"}
    return {"planner": "none", "builder": "none", "tester": "none"}


def allowed_clis_for_role(role: str, installed: list[str]) -> set[str]:
    allowed = set(installed)
    if os.environ.get("ROADMAP_AGENT_CMD", "").strip():
        allowed.add("custom")
    if role != "builder":
        allowed.add("none")
    return allowed


def effective_roles(cfg: dict, installed: list[str] | None = None) -> dict[str, str]:
    avail = installed if installed is not None else detect_installed_clis()
    defaults = default_roles(avail)
    raw = cfg.get("roles") if isinstance(cfg.get("roles"), dict) else {}
    custom_env = bool(os.environ.get("ROADMAP_AGENT_CMD", "").strip())
    valid_opt = set(avail) | {"none"} | ({"custom"} if custom_env else set())
    valid_req = set(avail) | ({"custom"} if custom_env else set())
    out: dict[str, str] = {}
    for role in ("planner", "builder", "tester"):
        val = str(raw.get(role, "")).strip().lower()
        allowed = valid_req if role == "builder" else valid_opt
        if val in allowed:
            out[role] = val
        elif custom_env and role == "builder":
            out[role] = "custom"
        else:
            out[role] = defaults[role]
    return out


def failover_candidates(
    failed_cli: str,
    roles: dict[str, str] | None = None,
    installed: list[str] | None = None,
    *,
    tried: set[str] | None = None,
) -> list[str]:
    """Return ordered fallback CLIs when `failed_cli` fails a pipeline stage.

    Prefers other installed CLIs already assigned to another pipeline role (likely already
    authenticated), then any remaining installed CLIs in SUPPORTED_CLIS order.
    """
    avail = list(installed) if installed is not None else detect_installed_clis()
    excluded = {c.strip().lower() for c in (tried or set()) if c}
    if failed_cli:
        excluded.add(failed_cli.strip().lower())
    excluded.update({"none", "custom", ""})

    ordered: list[str] = []
    seen: set[str] = set()
    if roles:
        for role in ("builder", "planner", "tester"):
            cand = str(roles.get(role, "")).strip().lower()
            if cand in avail and cand not in excluded and cand not in seen:
                seen.add(cand)
                ordered.append(cand)
    for cand in avail:
        c = str(cand).strip().lower()
        if c not in excluded and c not in seen:
            seen.add(c)
            ordered.append(c)
    return ordered


_MODEL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@-]{0,119}$")
_EFFORT_LABELS = {
    "low": "Low",
    "medium": "Medium",
    "high": "High",
    "xhigh": "XHigh",
    "max": "Max",
    "ultra": "Ultra",
}
_MODEL_CACHE_LOCK = threading.Lock()
_MODEL_CACHE: dict[str, tuple[float, list[dict[str, str]]]] = {}
_MODEL_CACHE_TTL_SEC = 900.0


def _sanitize_model_id(raw: object) -> str:
    val = str(raw or "").strip()
    if not val or val.lower() in ("default", "none", "auto"):
        return ""
    return val if _MODEL_ID_RE.fullmatch(val) else ""


def _split_model_effort(raw: str) -> tuple[str, str]:
    if "@" in raw:
        base, eff = raw.rsplit("@", 1)
        eff_low = eff.strip().lower()
        if base and re.fullmatch(r"[a-z0-9_-]{1,20}", eff_low):
            return base, eff_low
    return raw, ""


def _effort_label(effort: str) -> str:
    low = effort.strip().lower()
    return _EFFORT_LABELS.get(low, low.title())


def effective_models(cfg: dict) -> dict[str, str]:
    saved = cfg.get("models") if isinstance(cfg.get("models"), dict) else {}
    return {
        role: _sanitize_model_id(saved.get(role, ""))
        for role in ("planner", "builder", "tester")
    }


def effective_audit_config(cfg: dict, installed: list[str] | None = None) -> dict:
    clis = installed if installed is not None else detect_installed_clis()
    saved = cfg.get("audit") if isinstance(cfg.get("audit"), dict) else {}
    default_cli = "claude" if "claude" in clis else (clis[0] if clis else "none")
    raw_cli = str(saved.get("cli", "")).strip().lower()
    cli = raw_cli if raw_cli in clis else default_cli
    model = _sanitize_model_id(saved.get("model", ""))
    raw_scope = saved.get("scope")
    valid_scopes = ("bugs", "refactor", "features")
    if isinstance(raw_scope, list):
        scope = [s for s in (str(x).strip().lower() for x in raw_scope) if s in valid_scopes]
    else:
        scope = ["bugs", "refactor"]
    if not scope:
        scope = ["bugs", "refactor"]
    depth = str(saved.get("depth", "quick")).strip().lower()
    if depth not in ("quick", "standard", "deep"):
        depth = "quick"
    return {"cli": cli, "model": model, "scope": scope, "depth": depth}


def _discover_agy_models() -> list[dict[str, str]]:
    exe = which_safe("agy")
    if not exe:
        return []
    try:
        res = subprocess.run([exe, "models"], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=8,
                             stdin=subprocess.DEVNULL, check=False)
    except Exception:
        return []
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for line in (res.stdout or "").splitlines():
        raw = line.strip()
        if not raw or raw.lower().startswith("fetching"):
            continue
        parts = [p.strip() for p in line.split("\t") if p.strip()]
        mid = _sanitize_model_id(parts[0] if parts else "")
        if not mid or mid in seen:
            continue
        label = parts[1] if len(parts) > 1 else mid
        seen.add(mid)
        out.append({"id": mid, "label": label})
    return out


def _discover_grok_models() -> list[dict[str, str]]:
    exe = which_safe("grok")
    if not exe:
        return []
    try:
        res = subprocess.run([exe, "models"], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=8,
                             stdin=subprocess.DEVNULL, check=False)
    except Exception:
        return []
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for line in (res.stdout or "").splitlines():
        m = re.match(r"^\s*[*-]\s+([A-Za-z0-9][A-Za-z0-9._:/@-]+)(.*)$", line)
        if not m:
            continue
        mid = _sanitize_model_id(m.group(1))
        if not mid or mid in seen:
            continue
        seen.add(mid)
        for eff in ("low", "medium", "high"):
            out.append({"id": f"{mid}@{eff}", "label": f"{mid} ({_effort_label(eff)})"})
    return out


def _codex_models_from_catalog(data: object) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    entries = data.get("models", []) if isinstance(data, dict) else (data if isinstance(data, list) else [])
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        if str(entry.get("visibility", "list")).lower() == "hide":
            continue
        mid = _sanitize_model_id(entry.get("slug") or entry.get("id") or "")
        if not mid or mid in seen:
            continue
        label = str(entry.get("display_name") or entry.get("name") or mid).strip() or mid
        seen.add(mid)
        levels = [
            str(lvl.get("effort", "")).strip().lower()
            for lvl in (entry.get("supported_reasoning_levels") or [])
            if isinstance(lvl, dict) and str(lvl.get("effort", "")).strip()
        ]
        if levels:
            for eff in levels:
                out.append({"id": f"{mid}@{eff}", "label": f"{label} ({_effort_label(eff)})"})
        else:
            out.append({"id": mid, "label": label})
    return out


def _discover_codex_models() -> list[dict[str, str]]:
    # Codex writes models_cache.json only after its first signed-in run.
    for p in (Path.home() / ".codex" / "models_cache.json", Path.home() / ".codex" / "models.json"):
        if not p.exists() or p.is_symlink():
            continue
        try:
            data = json.loads(p.read_text(encoding="utf-8", errors="replace"))
        except Exception:
            continue
        out = _codex_models_from_catalog(data)
        if out:
            return out
    # Before that (a fresh install), `codex debug models` prints the same catalog, signed in or not.
    exe = which_safe("codex")
    if not exe:
        return []
    try:
        res = subprocess.run([exe, "debug", "models"], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15,
                             stdin=subprocess.DEVNULL, check=False)
        if res.returncode != 0:
            return []
        return _codex_models_from_catalog(json.loads(res.stdout or "null"))
    except Exception:
        return []


def _discover_claude_efforts() -> list[str]:
    default_efforts = ["low", "medium", "high", "xhigh", "max"]
    exe = which_safe("claude")
    if not exe:
        return default_efforts
    try:
        res = subprocess.run([exe, "--help"], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5,
                             stdin=subprocess.DEVNULL, check=False)
        txt = (res.stdout or "") + "\n" + (res.stderr or "")
        m = re.search(r"--effort\s+<[^>]+>.*?\(([a-z0-9_,\s-]+)\)", txt, re.IGNORECASE | re.DOTALL)
        if m:
            found = [tok.strip().lower() for tok in m.group(1).split(",") if tok.strip()]
            if found:
                return found
    except Exception:
        pass
    return default_efforts


def _discover_claude_models() -> list[dict[str, str]]:
    efforts = _discover_claude_efforts()
    base_models: list[tuple[str, str]] = [
        ("opus", "Opus"),
        ("sonnet", "Sonnet"),
        ("haiku", "Haiku"),
    ]
    seen = {mid for mid, _ in base_models}
    settings_path = Path.home() / ".claude" / "settings.json"
    if settings_path.exists() and not settings_path.is_symlink():
        try:
            sdata = json.loads(settings_path.read_text(encoding="utf-8", errors="replace"))
            sm = _sanitize_model_id(sdata.get("model", "")) if isinstance(sdata, dict) else ""
            if sm and sm not in seen:
                seen.add(sm)
                base_models.append((sm, sm))
        except Exception:
            pass
    api_key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    if api_key:
        try:
            opener = urllib.request.OpenerDirector()
            opener.add_handler(urllib.request.HTTPSHandler(context=ssl.create_default_context()))
            req = urllib.request.Request(
                "https://api.anthropic.com/v1/models",
                headers={"x-api-key": api_key, "anthropic-version": "2023-06-01"},
            )
            with opener.open(req, timeout=5) as resp:
                payload = json.loads(resp.read().decode("utf-8", errors="replace"))
                for entry in payload.get("data", []) if isinstance(payload, dict) else []:
                    if not isinstance(entry, dict):
                        continue
                    mid = _sanitize_model_id(entry.get("id", ""))
                    if not mid or mid in seen:
                        continue
                    label = str(entry.get("display_name") or mid).strip() or mid
                    seen.add(mid)
                    base_models.append((mid, label))
        except Exception:
            pass
    out: list[dict[str, str]] = []
    for mid, label in base_models:
        for eff in efforts:
            out.append({"id": f"{mid}@{eff}", "label": f"{label} ({_effort_label(eff)})"})
    return out


def discover_models_for_cli(cli: str, *, force_refresh: bool = False) -> list[dict[str, str]]:
    name = cli.strip().lower()
    if name not in SUPPORTED_CLIS:
        return []
    now = time.time()
    with _MODEL_CACHE_LOCK:
        cached = _MODEL_CACHE.get(name)
        if cached and not force_refresh and (now - cached[0]) < _MODEL_CACHE_TTL_SEC:
            return list(cached[1])
    if name == "agy":
        found = _discover_agy_models()
    elif name == "grok":
        found = _discover_grok_models()
    elif name == "codex":
        found = _discover_codex_models()
    elif name == "claude":
        found = _discover_claude_models()
    else:
        found = []
    with _MODEL_CACHE_LOCK:
        _MODEL_CACHE[name] = (now, list(found))
    return found


def discover_all_models(installed_clis: list[str] | None = None, *, force_refresh: bool = False) -> dict:
    clis = installed_clis if installed_clis is not None else detect_installed_clis()
    models_by_cli: dict[str, list[dict[str, str]]] = {}
    if len(clis) <= 1:
        for c in clis:
            models_by_cli[c] = discover_models_for_cli(c, force_refresh=force_refresh)
    else:
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(clis)) as pool:
            futs = {pool.submit(discover_models_for_cli, c, force_refresh=force_refresh): c for c in clis}
            for c in clis:
                models_by_cli[c] = []
            for fut, c in futs.items():
                try:
                    models_by_cli[c] = fut.result()
                except Exception:
                    models_by_cli[c] = []
    return {
        "models": models_by_cli,
        "fetched_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


def command_for_cli(
    cli: str,
    prompt: str,
    model: str | None = None,
    *,
    disable_skills: bool = False,
    extra_dirs: list[Path] | tuple[Path, ...] | None = None,
    readonly: bool = False,
) -> tuple[str, list[str]] | None:
    custom = os.environ.get("ROADMAP_AGENT_CMD", "").strip()
    if custom:
        return (cli if cli and cli != "none" else "custom"), split_command_line(custom) + [prompt]
    name = cli.strip().lower()
    if name not in SUPPORTED_CLIS:
        return None
    exe = which_safe(name)
    if not exe:
        return None
    m = _sanitize_model_id(model)
    base_m, effort = _split_model_effort(m)
    if name == "claude":
        cmd = [exe, "-p", prompt]
        if base_m:
            cmd.extend(["--model", base_m])
        if effort:
            cmd.extend(["--effort", effort])
        if disable_skills:
            cmd.append("--disable-slash-commands")
        for d in (extra_dirs or ()):
            cmd.extend(["--add-dir", str(d)])
        if readonly:
            cmd.extend(["--permission-mode", "plan", "--allowedTools", "Read,Glob,Grep", "--output-format", "stream-json", "--verbose"])
        else:
            cmd.extend(["--permission-mode", "auto", "--output-format", "stream-json", "--verbose"])
        return "claude", cmd
    if name == "codex":
        cmd = [exe, "exec"]
        if base_m:
            cmd.extend(["-m", base_m])
        if effort:
            cmd.extend(["-c", f'model_reasoning_effort="{effort}"'])
        if readonly:
            cmd.extend(["--sandbox", "read-only", "--skip-git-repo-check", prompt])
        else:
            cmd.extend(["--dangerously-bypass-approvals-and-sandbox", "--skip-git-repo-check", prompt])
        return "codex", cmd
    if name == "agy":
        cmd = [exe, "-p", prompt]
        if m:
            cmd.extend(["--model", m])
        if disable_skills:
            cmd.append("--disable-slash-commands")
        if readonly:
            cmd.extend(["--mode", "plan", "--sandbox", "--output-format", "stream-json"])
        else:
            cmd.extend(["--dangerously-skip-permissions", "--output-format", "stream-json"])
        return "agy", cmd
    if name == "grok":
        cmd = [exe, "-p", prompt]
        if base_m:
            cmd.extend(["-m", base_m])
        if effort:
            cmd.extend(["--effort", effort])
        if readonly:
            cmd.extend(["--permission-mode", "plan"])
        return "grok", cmd
    return None


def split_command_line(command: str, *, posix: bool | None = None) -> list[str]:
    """Split a user-supplied command line (ROADMAP_AGENT_CMD) into argv.

    POSIX rules on Linux/macOS. On Windows, POSIX rules would treat the backslashes in
    paths such as C:\\Python\\python.exe as escapes, so quotes group words but backslashes
    are kept literally.
    """
    import shlex

    if posix is None:
        posix = os.name != "nt"
    if posix:
        return shlex.split(command)
    parts = shlex.split(command, posix=False)
    return [p[1:-1] if len(p) >= 2 and p[0] == p[-1] and p[0] in "\"'" else p for p in parts]
