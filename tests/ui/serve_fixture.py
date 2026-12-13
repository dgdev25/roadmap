"""Start an isolated roadmap board server for the Playwright UI tests.

Creates a throwaway git repository with a fixture ROADMAP.md (plus a merged ticket
branch so the /commits workspace has data), then runs `roadmap.py serve` on a free
port in the foreground. The first stdout line is JSON: {"url": ..., "repo": ...}.
Terminating this process stops the server and deletes the repository.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "plugins" / "roadmap" / "skills" / "roadmap" / "scripts" / "roadmap.py"

ROADMAP = """# Acme Roadmap

## Now
### [Epic] Foundations
- [x] AA-01 Database schema [Feature]
- [~] AA-02 Authentication [depends: AA-01] [Feature]
- [ ] AA-03 Billing webhooks [depends: AA-02] [Feature]
- [ ] AA-06 Fix session fixation bug [Bug] [depends: AA-02]

## Next
### [Epic] Product
- [ ] AA-04 Dashboard [depends: AA-02] [UI: HTML Mockup First]
- [ ] AA-05 Export reports [depends: AA-03, AA-04]
- [ ] AA-07 Harden CSP headers [Security]
"""


def git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="roadmap-ui-"))
    repo = tmp / "acme-app"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.email", "ui@example.invalid")
    git(repo, "config", "user.name", "UI Tests")
    git(repo, "config", "commit.gpgsign", "false")
    (repo / "ROADMAP.md").write_text(ROADMAP, encoding="utf-8", newline="\n")
    (repo / "README.md").write_text("# acme-app\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "chore: bootstrap")
    # A ticket branch with commits so the Run Commits workspace has something to show.
    git(repo, "checkout", "-q", "-b", "roadmap/aa-02")
    (repo / "auth.py").write_text("def login(user):\n    return True\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "feat(AA-02): add login")
    git(repo, "checkout", "-q", "main")

    port = free_port()
    env = os.environ.copy()
    env["ROADMAP_STATE_DIR"] = str(tmp / "state")
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env.pop("ROADMAP_AGENT_CMD", None)
    # Hide real agent CLIs so toggling Auto-Start / Run Ticket can never launch a paid agent run.
    env["PATH"] = os.pathsep.join(
        d for d in env.get("PATH", "").split(os.pathsep)
        if d and not any(shutil.which(c, path=d) for c in ("claude", "codex", "agy", "grok"))
    )
    server_log = tmp / "server.log"
    log_fh = open(server_log, "wb")
    # stdin=DEVNULL: our own stdin is a pipe we block reading below. On Windows, a child that
    # inherits a synchronous pipe handle with a read pending hangs on it (git's startup checks
    # stdin), so every git call the server makes for / and /commits would stall until killed.
    proc = subprocess.Popen([sys.executable, str(SCRIPT), "serve", str(repo / "ROADMAP.md"), "--port", str(port)],
                            cwd=repo, env=env, stdin=subprocess.DEVNULL, stdout=log_fh, stderr=subprocess.STDOUT)

    def shutdown(*_a) -> None:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        log_fh.close()
        shutil.rmtree(tmp, ignore_errors=True)
        sys.exit(0)

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    if hasattr(signal, "SIGBREAK"):
        signal.signal(signal.SIGBREAK, shutdown)

    url = f"http://127.0.0.1:{port}"
    # Never consult system/env proxies for the loopback health check.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    started, last_error = False, "timed out"
    # Give up before the Playwright fixture's own 30 s timeout so this diagnosis reaches the test log.
    deadline = time.time() + 25
    while time.time() < deadline:
        if proc.poll() is not None:
            last_error = f"server exited with code {proc.returncode}"
            break
        try:
            with opener.open(url + "/health", timeout=1) as r:
                if r.status == 200:
                    started = True
                    break
        except OSError as exc:
            last_error = f"timed out; last health check error: {exc!r}"
        time.sleep(0.1)
    if not started:
        log_fh.flush()
        tail = server_log.read_text(encoding="utf-8", errors="replace")[-4000:]
        # stderr is inherited by the Playwright worker, so this shows up in the CI log.
        print(f"serve_fixture: board server did not start ({last_error}) on {sys.platform}, "
              f"python {sys.version.split()[0]}\n--- server output ---\n{tail}", file=sys.stderr, flush=True)
        try:
            print(json.dumps({"error": f"server did not start: {last_error}"}), flush=True)
        except OSError:
            pass
        shutdown()
    state_runs_dir = str((tmp / "state") / "roadmap" / hashlib.sha256(str((repo / "ROADMAP.md").resolve()).encode("utf-8")).hexdigest()[:16] / "runs")
    print(json.dumps({"url": url, "repo": str(repo), "roadmap": str(repo / "ROADMAP.md"), "stateRunsDir": state_runs_dir}), flush=True)
    try:
        # Exit when the parent closes our stdin (works on every OS, even if signals are not delivered).
        sys.stdin.read()
    except Exception:
        pass
    shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
