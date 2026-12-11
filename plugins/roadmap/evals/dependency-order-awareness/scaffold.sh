#!/usr/bin/env bash
# Creates a small git repository with a dependency-ordered ROADMAP.md in the run workspace.
set -euo pipefail
git init -q -b main
git config user.email evals@example.invalid
git config user.name "Roadmap Evals"
cat > README.md <<'MD'
# acme-app
Invoicing SaaS (Next.js + Postgres + Stripe).
MD
cat > ROADMAP.md <<'MD'
# Acme Roadmap

## Now
### [Epic] Foundations
- [x] AA-01 Database schema
- [~] AA-02 Authentication [depends: AA-01]
- [ ] AA-03 Billing webhooks [depends: AA-02]

## Next
### [Epic] Product
- [ ] AA-04 Dashboard [depends: AA-02] [UI: HTML Mockup First]
- [ ] AA-05 Export reports [depends: AA-03, AA-04]
MD
git add -A
git commit -q -m "chore: bootstrap"
