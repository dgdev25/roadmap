---
name: roadmap-audit
description: Standalone, read-only codebase audit bundled inside /roadmap. Produces a prioritized, self-challenged markdown backlog (docs/audits/audit-YYYY-MM-DD.md) that streams live via SSE and imports selected findings into ROADMAP.md.
---

# Standalone Codebase Audit (Bundled in `/roadmap`)

You are running a focused, **read-only** codebase audit. Do **not** edit production source files, commit, or push during an audit run — your only output is the datestamped audit backlog under `docs/audits/audit-YYYY-MM-DD.md` so the owner can triage findings and promote selected items into `ROADMAP.md` tickets.

## Inputs (passed via prompt / UI)

- **Scope:** Any combination of `bugs` (`Bug`, `Security`, `Performance`, `Dead Code`, `UX`, `Architecture`), `refactor` (`Refactor`), and `features` (`Gap`, `Feature`). Default: `bugs,refactor`.
- **Depth:**
  - `quick` (default): Bounded to hot paths — files changed in the last 50 commits (`git log --name-only --pretty=format: -50 | sort -u`) plus the entry points, routes, and registries they touch. If the directory is not a git repo, has no commits, or is a shallow clone returning an empty/minimal list, fall back to the 50 most recently modified source files (excluding `.git`, `node_modules`, `dist`, `build`, `target`, `.venv`) plus discovered entry points and route/handler registries.
  - `deep`: Full repository inspection across backend, frontend, tests, schema/migrations, and build/CI config.
- **Focus:** Optional directive biasing reconnaissance and prioritization toward a specific subsystem or concern.

## Phase 0: Built-In Security Pass (when `bugs` is in scope)

Inspect entry points, auth/session middleware, webhook handlers, SQL/ORM queries, shell/process calls, file-path handling, and secret loading for concrete, exploitable issues:
- Auth/authorization bypasses, missing CSRF/origin/signature checks, empty-secret fallbacks
- SQL/command/template injection, path traversal, SSRF, unsafe deserialization
- Secret leakage in logs/responses/client bundles, broken tenant isolation

Drop theoretical or textbook-only concerns. Every security finding must point to a real `file:line` and concrete impact.

## Phase 1: Focused Reconnaissance

1. Discover the real layout first (`ls`, `package.json`, `Cargo.toml`, `composer.json`, `pyproject.toml`, `docs/adr/`, `CLAUDE.md`). Never assume paths.
2. Respect locked decisions in `CLAUDE.md` and `docs/adr/` — drop any finding that contradicts a locked architectural decision.
3. Examine only in-scope dimensions:
   - **Bugs & Security (`bugs`):** Logic errors, race conditions, broken error propagation, N+1 queries/missing indexes, broken UI state/a11y/empty states, API contract mismatches, missing critical-path tests, dead code.
   - **Refactoring (`refactor`):** Duplicated logic, overlong/tangled functions, inconsistent patterns that can be simplified **with zero external behavior change**.
   - **Features & Gaps (`features`):** Tier 1 missing foundations that block end-to-end flows (`Gap`, P0/P1) and Tier 2 grounded enhancements (`Feature`, P2/P3).

## Phase 2: Synthesis & Self-Challenge

Before keeping any finding, challenge it:
1. **Deduplicate & collapse:** Merge overlapping findings; if B is a symptom of A, keep A and fold B into A's note.
2. **Real-cost bar:** Would a senior engineer flag this? If cost is negligible or it contradicts an ADR, drop it.
3. **Refactor bar:** Must genuinely shrink/simplify code while preserving 100% of current behavior.
4. **Priority ranking:**
   - **P0 — Critical:** Data loss, exploitable security issue, or broken core flow right now.
   - **P1 — High:** User-facing bug, severe performance issue, or missing foundation blocking a major flow.
   - **P2 — Medium:** Worthwhile fix, refactor, or grounded feature.
   - **P3 — Low:** Minor polish or nice-to-have enhancement.

## Phase 3: Write the Audit Document

Create `docs/audits/` if needed and write `docs/audits/audit-YYYY-MM-DD.md` (if today's file exists, append `-2`, `-3`, etc.). Before writing, verify that `docs/`, `docs/audits/`, and the target `.md` path are not symlinks and resolve inside the repository root; if a symlink is present, stop and report it rather than writing through it. Sort findings `P0 → P3` within each section and number sequentially across the whole document (`[1]`, `[2]`, …).

Use this exact markdown format (parsed by `roadmap.py` and `audit/scripts/render_audit_html.py`):

```markdown
# Codebase Audit — YYYY-MM-DD

Quick run (--quick): bounded to hot paths. Absence of findings in a section is not a clean bill of health.

Focus: <focus directive or "full audit">
Scope: <comma-separated scopes>

## Bugs

- [ ] **[1] [P0] Security** — <Short clear title>
      <One sentence: what the issue is>
      <One sentence: why it matters / concrete impact>
      📍 path/to/file.ext:42

## Refactoring

- [ ] **[2] [P2] Refactor** — <Short clear title>
      <One sentence: what is duplicated or tangled>
      <One sentence: what it simplifies to with identical behavior>
      📍 path/to/file.ext:18

## Features

Excluded from this run by switch.
```

Rules:
- Write the **title** and the **second sentence (impact)** in short, plain English (avoid raw method-name/code soup in the title and impact so a human can scan findings in seconds; keep specific symbol/method names in the first technical detail line).
- Omit the `Quick run (--quick): ...` line on `deep` runs.
- Always include all three headings (`## Bugs`, `## Refactoring`, `## Features`). Write `None found.` if examined and clean, or `Excluded from this run by switch.` if out of scope.
- Supported categories: `Bug`, `Security`, `Performance`, `Dead Code`, `UX`, `Architecture` (under `## Bugs`), `Refactor` (under `## Refactoring`), and `Gap`, `Feature` (under `## Features`).
- Print a crisp final summary line with the file path and counts (`P0 / P1 / P2 / P3`) and exit `0`. Do NOT prompt for interactive input.
