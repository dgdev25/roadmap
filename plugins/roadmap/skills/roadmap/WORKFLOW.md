---
name: roadmap
description: >
  Maintains a persistent, dependency-ordered ROADMAP.md (creating or merging without clobbering
  custom formats) with a deterministic terminal checklist, progress bar, and live localhost
  Kanban board + interactive Dependency Map canvas + 3-stage agent pipeline (Planner -> Builder -> Tester). Supports four
  explicit modes: /roadmap (create if missing, otherwise print checklist & board without coding),
  /roadmap add <item> (append/merge preserving format), /roadmap sync (reconcile against git/ADRs),
  and /roadmap run [ID] (execute ready tasks in topological dev order while automatically moving
  cards across To Do, In Progress, Blocked, and Done). Use whenever the user invokes /roadmap or
  asks for a roadmap, project plan, or visual progress board.
---

# Roadmap

Produce, maintain, and track the strategic, forward-looking plan for a project in `ROADMAP.md` at the repo root, paired with a deterministic **terminal checklist**, a **live localhost Kanban board** (`.roadmap/board.html` served on `127.0.0.1`), and an optional **3-stage multi-CLI agent pipeline** (`Planner -> Builder -> Tester`) configured via `scripts/roadmap.py agents`.

## Modes (choose based on the user's invocation)

Run the bundled script located right beside this `WORKFLOW.md` (`scripts/roadmap.py` relative to this skill's directory — works identically in Claude Code, Codex, Grok, and Antigravity with zero hardcoded paths; on first run in a Git repo it automatically seeds `.gitignore` and `.git/info/exclude` with `.roadmap/`, `.claude-flow/`, and common local agent runtime directories):

- **`/roadmap` (or `/roadmap status` / `/roadmap board`)**:
  - If `ROADMAP.md` exists: run `python3 scripts/roadmap.py board ROADMAP.md --open` — this automatically starts (or reuses) the lightweight local board server on a free `127.0.0.1` port (no extra flags needed!), prints the terminal checklist, and opens the live interactive Kanban + Dependency Map in the browser with the **Auto-Start** toggle ready to click. If `board --open` ever fails to launch the detached server, fall back to running `python3 scripts/roadmap.py serve --open ROADMAP.md` as a background daemon — never hand back a static `file://` HTML path. Do **not** start coding unless the user asked to run.
  - If `ROADMAP.md` does **not** exist: run Steps 0–5 to create `ROADMAP.md`, then run `python3 scripts/roadmap.py board ROADMAP.md --open`.
- **`/roadmap add <item>`**:
  - Run `python3 scripts/roadmap.py add "<title>" --epic "<section>" ROADMAP.md` (optional flags: `--depends ID`, `--tag Tag`, `--parked`, `--notes "<context>"`) to append the new ticket atomically while preserving the repo's existing format and dominant ID prefix, then run `python3 scripts/roadmap.py status ROADMAP.md`.
- **`/roadmap audit`**:
  - Run a headless audit directly from the CLI via `python3 scripts/roadmap.py audit --mode readonly --depth quick --scope bugs,refactor ROADMAP.md` (or `--mode bug-loop` / `--mode loop` for isolated `audit/run-*` remediation loops, with `--json` for machine-readable output).
- **`/roadmap sync`**:
  - Start with the fast deterministic stale-ticket scan (`python3 scripts/roadmap.py check-stale ROADMAP.md`, or `python3 scripts/roadmap.py check-stale --llm ROADMAP.md` for an additional Planner semantic pass; users can also trigger **Check Stale** in the board toolbar or opt in to **Check Stale on Startup** in **Agents → Automation & Gates**). Then run Steps 0–5 to cross-check open items against `git log`, `docs/adr/`, and code; tick already-shipped items with date + commit SHA via `roadmap.py set <ID> done --sha <sha>`, wire any missing dependency edges with `python3 scripts/roadmap.py resequence ROADMAP.md` (or `python3 scripts/roadmap.py resequence --llm ROADMAP.md`), reconcile summary totals, and print the refreshed checklist + Kanban link.
- **`/roadmap run [ID]`**:
  - Execute the next ready `Now` item (or the named `ID`) directly in this session (Step 6) or via the configured 3-stage agent pipeline (`scripts/roadmap.py agents`). **Let `scripts/roadmap.py` drive all state transitions automatically**:
    - Auto-start next ready ticket: `python3 scripts/roadmap.py next ROADMAP.md` (or `set <ID> in_progress` for a specific ID)
    - If blocked on user decision: `python3 scripts/roadmap.py set <ID> blocked --reason "<simple reason>" --resolve "<what it takes to resolve>" ROADMAP.md` (and `set <ID> in_progress` once unblocked)
    - After tests pass & commit lands: `python3 scripts/roadmap.py finish --summary "<what was built>" --detail "<key deliverable 1>" --detail "<key deliverable 2>" --detail "<verification checks passed>" ROADMAP.md` (auto-detects active ticket + HEAD SHA, writes structured completion details into the ticket's **Done** tab, and if **Auto-Start** is enabled, immediately promotes the next ready ticket into `In Progress`!)
    - Toggle Auto-Start via CLI (`python3 scripts/roadmap.py auto-start on|off ROADMAP.md`) or interactively in the UI via `python3 scripts/roadmap.py serve --open ROADMAP.md`. To auto-advance only linked tickets in a dependency chain (with a cancelable 10s pause and automatic enrichment of bare title-only chained tickets), enable `python3 scripts/roadmap.py agents --auto-start-chain on ROADMAP.md` or flip **Auto-Chain** inside any chained ticket modal.
    - Enrich basic one-liner tickets into the structured User Story / Technical Context format via `python3 scripts/roadmap.py enrich ROADMAP.md` or `python3 scripts/roadmap.py enrich --apply ROADMAP.md` (which commits only `ROADMAP.md` after applying).
    - Park deferred tickets (`set <ID> parked`) or archive obsolete ones (`set <ID> archived`, hidden from the board UI while kept in `ROADMAP.md` for **Check Stale** history matching).
    - Failed, cancelled, or stopped tickets automatically resume from the last stage where they stopped (e.g. `tester` without re-running `planner`/`builder`); enable automatic failover to another installed CLI on stage failure via `python3 scripts/roadmap.py agents --auto-failover on ROADMAP.md` or the **Agents → Automation & Gates** toggle.
    - When running a scoping/design/ADR-only ticket, append follow-up implementation tickets directly into `ROADMAP.md` as Parked (`- [p]`) structured tickets with `[depends: ...]` instead of leaving them inside a design markdown file.
    - Use the **Audit Repo** modal in the board UI for `Read-Only Audit`, `Bug-Fix Loop` (until 0 bugs remain), or `Sweep Loop` (isolated audit branch, with one-click **Merge & Push** and opt-in auto-merge when clean). Fixed loop bugs are automatically recorded in `ROADMAP.md` as Done (`- [x]`) under an Audit Loop epic, and any unfixed survivors are added when the loop stops so nothing is lost.

**Format & dependency-order rules:**
- If `ROADMAP.md` already exists in a custom format (e.g., Release / Epic / Jira IDs), preserve that structure when appending or ticking items. Only use the default `Now / Next / Later` template below when creating a fresh `ROADMAP.md`.
- Always order tasks in **development order** (foundation before features that build on it) and declare explicit dependencies using `[depends: ID1, ID2]` (or `Depends on: ID1` in the task body). `scripts/roadmap.py` topologically sorts all tasks so every dependency precedes its dependents, shows `#1..#N` dev-order badges, flags unmet dependencies (`After ID`), and renders clickable ticket modals in the Atlassian Williams Racing Kanban board (`.roadmap/board.html`).
- In `/roadmap run`, never start a task whose dependencies are not yet `done` unless the user explicitly overrides.
- **Human approval policy:** Only pause for human approval when:
  1. The ticket has an explicit gate tag (`[owner-gated]`, `[needs-approval]`, or `[UI: HTML Mockup First]`) or **Require Human Plan Approval** is toggled ON.
  2. The task involves an irreversible, external, financial, or production action (live deploys, billing/Stripe changes, DNS/SSL cut-overs, destructive DB migrations/deletes, or missing owner secrets).
  3. There is material architectural/scope ambiguity not answered in the ticket or its comments.
  Routine features, UI screens, refactors, bugfixes, docs, and tests MUST run autonomously end-to-end without pausing. Whenever a pause IS required, present it in simple plain English with a single clear `Question: <question text>` line — never dump a wall of verbose text.

## Why this is not just another audit

A bug list and a roadmap answer different questions, and conflating them produces a roadmap that's
just a long flat list nobody reads:

| | `/audit` | `/roadmap` |
|---|---|---|
| Question | What's wrong with what exists right now? | What are the initiatives to reach where this project is going? |
| Unit | Individual finding (bug, dead code, gap) | Epic (themed initiative) containing several sub-tasks |
| Grouping | Severity (P0–P3) | Time horizon (Now/Next/Later) |
| Grounding | Code inspection (file:line) | Code inspection **+ stated intent** (README/PRD/ADRs/vision) vs reality |
| Lifespan | Datestamped snapshot, one run | Living document, merged across runs |
| Action | Auto-fixes approved items immediately | Hands Now items to `closeout`, which executes them to done with tests |

If the user wants "what's broken, fix it" → point them at `/audit`. If they want "catch me up on
where we left off" → that's `/primer`. This skill is for "step back and tell me the plan."

## Step 0: Reuse, don't re-derive

Repo analysis is expensive; other skills have often already paid for parts of it. Check before
scanning from scratch, in one parallel batch:

```bash
cat .primer/STATE.md 2>/dev/null                        # structure, stack, in-flight work, drift
ls docs/audits/*.md 2>/dev/null | tail -3                # recent tactical backlogs — unchecked items are still open
cat ROADMAP.md 2>/dev/null                               # last roadmap run, if any — this run MERGES into it
git log --oneline -30
git branch --show-current && git status -s
```

- If `.primer/STATE.md` exists, trust its structure/stack/drift sections instead of re-deriving them —
  spend your budget on the roadmap-specific analysis below instead.
- If a recent `docs/audits/*.md` exists, its **unchecked** items are real, already-vetted tactical
  work — fold them into the "Now" horizon as evidence rather than rediscovering them independently.
- If `ROADMAP.md` already exists, this run is a **merge**, not a rewrite (see Step 5).

## Step 1: Read what the project says about itself

One parallel batch, skipping anything already pulled in by Step 0 or already in context:

- `README.md` — stated purpose, and often a "Roadmap"/"Vision"/"Status" section
- `CLAUDE.md` / `AGENTS.md` — locked rules and decisions
- `docs/adr/*.md` (or `decisions/`) — **read every ADR title and Status**, not just the latest few.
  ADRs frequently commit to a *future* phase ("Phase 2: multi-tenant billing") that's a roadmap item
  in disguise. Also treat `Status: proposed` ADRs as evidence of intended-but-not-built work.
- `PRD.md` / `docs/prd*` / `docs/specs/*` — the fullest statement of intended scope
- `CHANGELOG.md` — what's already shipped, so proposed epics don't re-propose it
- The package manifest (`package.json` / `Cargo.toml` / `pyproject.toml` / `go.mod`) — declared
  scripts/deps hint at what infrastructure (tests, CI, deploy) is expected to exist
- `gh issue list -L 30 2>/dev/null` and `gh pr list -L 15 2>/dev/null` — externally stated asks; an
  open issue is stronger evidence than an inferred gap

## Step 2: Cross-reference intent against reality

This is the step that separates a roadmap from a vibe. For every forward-looking claim gathered in
Step 1 (a "Phase 2" ADR, a README "Roadmap" bullet, an open issue, a PRD requirement), check whether
the code already satisfies it:

```bash
# Architecture-level gaps only — this is not a bug hunt, skip line-level TODOs unless they
# describe a whole missing subsystem (that's what makes this different from /audit's TODO sweep)
grep -rniE 'not (yet )?implemented|unimplemented!\(|out of scope|coming soon|phase [2-9]' \
  README.md PRD.md docs/ 2>/dev/null | head -30
```

For each claim: **shipped** (drop it, it's not a roadmap item), **contradicted** (the code disagrees
with the doc — note as drift, still worth an epic to reconcile), or **genuinely still open** (a real
candidate). This mirrors primer's drift-detection discipline but applied specifically to
forward-looking claims rather than backward-looking status.

## Step 3: Gauge project maturity

What belongs on the roadmap depends heavily on the project's stage — recommending a horizontal
scaling epic for a 300-line prototype is noise, and recommending "add a README" for a mature product
is a waste of a slot. Form a one-line judgment from what Steps 0–2 turned up (commit count and
range, test/CI presence, whether it has real users/deploys referenced anywhere, ADR count) — early
prototype, MVP racing to first users, or established product hardening for scale. State this
judgment explicitly in the report; it's the lens every epic gets filtered through next.

## Step 4: Synthesize epics, then self-challenge

Group the surviving signals from Steps 1–3 into **epics** — a themed initiative a person could
actually own, not a single line item. "Multi-tenant billing (ADR 0031 Phase 2, 3 open issues)" is an
epic. "Fix null check in auth.rs:42" is not — that belongs in `/audit`, not here. If a signal doesn't
cluster into a coherent multi-step initiative, it's either too small for a roadmap (send it to
`/audit`) or evidence that needs more corroboration before it earns a slot.

For each epic draft: a one-line **why now** grounded in the specific evidence (ADR/issue/doc/gap,
not vibes), a rough size (S/M/L), and a **checklist of concrete sub-tasks** — the granularity that
actually gets checked off.

**Self-challenge every epic before it survives** — this is what keeps the roadmap a short, trusted
list instead of a wishlist that gets ignored:

- Is this grounded in real evidence gathered above, or did I just think it'd be nice? Drop invented
  items — an epic with no cited source (ADR/issue/doc/code gap) doesn't survive.
- Does it contradict a locked decision (CLAUDE.md, an `Accepted` ADR)? Drop or reframe as "revisit
  ADR NNNN" instead of silently proposing the opposite.
- Is it maturity-appropriate per Step 3? An early prototype doesn't need a scaling epic.
- Is it already fully shipped (Step 2 said "shipped")? Drop it.
- Is it actually a single bug/small fix wearing an epic's clothes? Redirect it to `/audit` instead
  of padding the roadmap with trivia.
- Does it overlap an existing epic already in `ROADMAP.md`? Merge into the existing one rather than
  duplicating.

Aim for a **small number of real epics** (roughly 2-4 Now, 3-6 Next, unbounded but clearly-labeled
Later) — a roadmap with thirty items at the same weight is not a roadmap, it's a backlog.

## Step 5: Sequence into horizons and merge into ROADMAP.md

- **Now** — actively blocking or immediately next; includes any unchecked `/audit` P0/P1 items that
  rise to epic-scale, and anything a locked ADR commits to imminently.
- **Next** — the following horizon; depends on Now items completing, or is next in stated priority.
- **Later** — real but not yet scheduled; still evidence-grounded, not speculative padding.

Order within a horizon by dependency where one exists (an epic that blocks another comes first), not
just by size.

**Merge, don't overwrite**, if `ROADMAP.md` already exists:
1. Keep every already-checked `[x]` sub-task and epic exactly as-is — completion history is the
   point of a persistent file.
2. For each existing open epic, check whether this run's evidence shows it's now done (tick it) or
   still open (keep it, updating sub-tasks only if evidence changed).
3. Add newly-synthesized epics that survived Step 4 and don't overlap an existing one.
4. Drop an existing open epic only if Step 2 found it's now moot (shipped or contradicted by a
   locked decision) — note why in the update log, don't just silently delete it.
5. Append one line to the update log at the bottom: date, HEAD SHA, one phrase on what changed.

```markdown
# <Project> Roadmap
<!-- Maintained by the /roadmap skill. Merged on each run — checked items and history are preserved. -->

**Maturity:** <one-line judgment from Step 3> · **Last updated:** <YYYY-MM-DD> · HEAD `<sha>`

## Now
### [Epic] <name>
*Why now:* <evidence-grounded one-liner> · **Size:** S/M/L · *Source:* <ADR 0031 / issue #42 / audit item 7 / ...>
- [ ] <PREFIX>-01 <concrete sub-task>
- [ ] <PREFIX>-02 <concrete sub-task> [depends: <PREFIX>-01]

## Next
### [Epic] <name>
...

## Later
### [Epic] <name>
...

## Shipped
<!-- Epics moved here once every sub-task is checked — keeps Now/Next/Later free of clutter -->
- [x] <epic name> — completed <YYYY-MM-DD>

## Update log
- <YYYY-MM-DD> `<sha>` — <what this run changed>
```

When every sub-task under an epic is checked, move the whole epic to **Shipped** with its completion
date rather than leaving a fully-ticked epic cluttering Now/Next/Later. Always assign explicit stable IDs using 2–4 uppercase initials from the project name (e.g., `ForgeCMS` → `FC-01`, `mycalenda.com` → `MC-01`, `acme-app` → `AA-01`; or preserve the repo's existing dominant prefix if `ROADMAP.md` already has tickets) so moving items never shifts IDs or breaks `[depends:]` links, history, or run logs.

## Step 6: Execute Now items only in `/roadmap run` mode (and drive the Kanban automatically)

When invoked with `/roadmap run [ID]` (or when the user explicitly asks to start working the roadmap), execute the selected ticket end-to-end (or enable Auto-Start to run the configured `Planner -> Builder -> Tester` pipeline):

1. Before starting each item, mark it in progress so the terminal checklist and live Kanban move the card into **In Progress** immediately:
   ```bash
   python3 <skill_dir>/scripts/roadmap.py set <ID> in_progress ROADMAP.md
   ```
2. Work the item until tests pass and changes are committed (for `[UI: HTML Mockup First]` tickets, build a standalone HTML mockup in `docs/mockups/` and pause for approval before production UI code).
3. Mark it done with the commit SHA and a concise completion summary so the card moves to **Done**, merges any ticket worktree cleanly, and records provenance in `ROADMAP.md`:
   ```bash
   python3 scripts/roadmap.py finish --summary "<1-2 sentence summary of what was built & verified>" --detail "<key deliverable>" --detail "<verification checks>" ROADMAP.md
   ```
4. If an item needs a user decision, mark it `blocked` with a simple reason and resolution path (`roadmap.py set <ID> blocked --reason "<simple reason>" --resolve "<what it takes to resolve>" ROADMAP.md`), ask in simple terms on a clear `Question: <question text>` line (never a wall of text), and continue with the next independent item. Once unblocked, move it back to `in_progress` (`roadmap.py set <ID> in_progress ROADMAP.md` or **In Progress** in the modal).

When invoked as plain `/roadmap`, `/roadmap add`, or `/roadmap sync`, **stop after printing the terminal checklist and board link** — do not start editing project code unprompted.

## Step 7: Report

Report, in order:

1. **Maturity judgment** (Step 3), one line.
2. **Drift found** (Step 2) — doc/ADR/issue claims the code already contradicts. "None found" if clean.
3. **The roadmap itself** — Now/Next/Later epics with their one-line why-now, size, and source. Full
   detail lives in `ROADMAP.md`; state the path.
4. **What got dropped and why** — briefly note any epic Step 4's self-challenge killed, so the user
   can override if you were wrong to drop it. This is the accountability step that keeps the process
   honest instead of silently curating.
5. **What's starting now** — in `/roadmap run` mode, name the first ready task being started; in status/sync mode, list the next ready ticket and wait for user direction.

## Edge cases

- **Thin/new repo** (no commits worth analyzing, nothing decided yet): say so plainly and skip
  writing `ROADMAP.md` — a roadmap invented for an empty repo is a liability, not a plan. Suggest
  `brainstorming` instead to establish direction first.
- **No forward-looking evidence anywhere** (no ADRs, no README roadmap section, no open issues): say
  this explicitly rather than inventing epics from nothing, and ask the user what direction they
  actually want before fabricating a plan.
- **Monorepo**: analyze the whole repo as scoped (no sub-area argument by design — keep this simple
  and full-repo every run); note per-workspace themes as separate epics rather than trying to
  merge unrelated workspaces into one epic.
