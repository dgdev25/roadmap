# Using the skill

[← Documentation index](README.md)

- [Invoking the skill](#invoking-the-skill)
- [How it builds and organizes your roadmap](#how-it-builds-and-organizes-your-roadmap)
- [Example prompts](#example-prompts)
- [CLI usage](#cli-usage)

## Invoking the skill

Open your coding CLI (`claude`, `codex`, `agy` or `grok`) inside any repository and invoke the skill:

- **Claude Code:** `/roadmap:roadmap`. Plugin skills are namespaced as `/<plugin>:<skill>`, and Claude also picks the skill automatically when you ask about your roadmap.
- **Codex, AGY and Grok:** `/roadmap`.

## How it builds and organizes your roadmap

It works the same whether you start a **greenfield** repo or adopt `/roadmap` in a **brownfield** project:

1. **Reads existing docs and git history.** It scans `README.md`, `PRD.md`, `docs/`, ADRs, `TODO`s, any existing `ROADMAP.md` and recent `git log` commits. Completed work is kept as Done, and the remaining work is captured accurately.
2. **Extracts explicit dependencies (`[depends: ID]`).** Every task is linked to its upstream prerequisites, for example `APP-101` schema → `APP-102` auth → `APP-201` workspaces → `APP-202` billing.
3. **Sorts into dev order (`#1..#N`).** It resolves the dependency graph so foundations always come before the features that build on them. It flags unmet prerequisites (`After APP-202`) and picks the next unblocked **Ready** tickets for **Auto-Start**.
4. **Fills every board view automatically.** **Columns**, **By Epic**, **Dependency Map** and **Run Commits (`/commits`)** all render directly from `ROADMAP.md` and Git, so the board never needs manual upkeep.

The full agent workflow is in the skill's [SKILL.md](../plugins/roadmap/skills/roadmap/SKILL.md) and [WORKFLOW.md](../plugins/roadmap/skills/roadmap/WORKFLOW.md).

## Example prompts

**1. Brownfield repo (adopt from existing docs & git history):**
```text
/roadmap Scan our README, docs/PRD.md, and git history to create ROADMAP.md with completed work marked done, remaining work organized into epics with [depends: ID] links, and open the live Kanban board.
```

**2. Greenfield project (plan from a rough idea):**
```text
/roadmap We're building a SaaS invoicing app (Next.js + Postgres + Stripe). Break the MVP into epics and stories in strict development order with explicit dependencies, tag UI screens [UI: HTML Mockup First], and launch the board.
```

**3. Audit your codebase and promote findings into tickets:**
1. Click **Audit Repo** in the board toolbar, choose a scope (**Bugs & Security**, **Refactoring**, **Features & Gaps**) and a depth (**Quick** or **Deep**), and watch the read-only audit stream live.
2. Expand any finding to inspect its impact and code. Check the ones you want (or click **Select all**), then click **Add Selected to ROADMAP.md**.

**4. Hands-free parallel execution with Auto-Start:**
1. Click **Agents** in the board toolbar and assign the stages, for example **Planner** `claude`, **Builder** `codex` and **Tester** `agy`. Keep **Git Worktree Isolation** on, and set **Max Parallel Tickets** (`1`–`4`).
2. Turn **Auto-Start** on. The scheduler fills up to your parallel limit and streams live progress for each ticket, pausing only at explicit approval gates. You can inspect every commit and diff in **Commits (`/commits`)** before or after merging.

## CLI usage

The skill drives everything through one script. In a clone it lives at `plugins/roadmap/skills/roadmap/scripts/roadmap.py`; in an installed plugin, the skill refers to it as `${CLAUDE_SKILL_DIR}/scripts/roadmap.py`.

```bash
# Check prerequisites and get OS-specific install commands
python3 plugins/roadmap/skills/roadmap/scripts/roadmap.py doctor

# Show dependency-sorted checklist & open live Kanban board
python3 plugins/roadmap/skills/roadmap/scripts/roadmap.py board --open ROADMAP.md

# Configure Planner / Builder / Tester CLIs, worktree isolation, parallel limit (1-4), and auto-push
python3 plugins/roadmap/skills/roadmap/scripts/roadmap.py agents \
  --planner claude --builder codex --tester agy \
  --worktrees on --max-parallel 3 --auto-push off ROADMAP.md

# Enable Auto-Start (fills up to max-parallel unblocked tickets)
python3 plugins/roadmap/skills/roadmap/scripts/roadmap.py auto-start on ROADMAP.md

# Mark a specific ticket Done with deliverables (auto-merges worktree under merge.lock & starts next)
python3 plugins/roadmap/skills/roadmap/scripts/roadmap.py finish \
  --id APP-202 \
  --summary "Implemented webhook idempotency guard" \
  --detail "Added unique webhook_events index and replay check" \
  --detail "Verified via unit and integration tests" \
  ROADMAP.md
```

On Windows, use `py -3` or `python` in place of `python3`. Run `roadmap.py --help` (or `roadmap.py <command> --help`) for every command and option.
