---
name: roadmap-audit
description: Standalone codebase audit bundled inside /roadmap. Runs read-only security, bug, refactoring, and gap audits streaming live to the Kanban board SSE console and produces docs/audits/audit-YYYY-MM-DD.md for one-click import into ROADMAP.md.
---

# Roadmap Standalone Audit

Self-contained audit workflow vendored inside `/roadmap` with zero external skill dependencies.

- Full headless-safe procedure: `WORKFLOW.md`
- Markdown parser & optional static HTML exporter: `scripts/render_audit_html.py`
