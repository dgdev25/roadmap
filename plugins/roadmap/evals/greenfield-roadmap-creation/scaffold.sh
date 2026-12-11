#!/usr/bin/env bash
# A brand-new repository with only a product brief: the skill must plan ROADMAP.md from it.
set -euo pipefail
git init -q -b main
git config user.email evals@example.invalid
git config user.name "Roadmap Evals"
cat > README.md <<'MD'
# Tasklane

A team task tracker. MVP scope:

1. Postgres schema for users, teams, and tasks.
2. Email + password sign-in (needs the schema).
3. Team workspaces with invitations (needs sign-in).
4. A Kanban web UI for tasks (needs workspaces).
5. Stripe subscription billing per workspace (needs workspaces).
MD
git add -A
git commit -q -m "docs: product brief"
