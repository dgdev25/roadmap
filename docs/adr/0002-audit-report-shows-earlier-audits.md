# 0002. The audit report shows earlier audits

- Status: Accepted
- Date: 2026-12-24

## Context

A repository collects many audits in `docs/audits/`, but each report only described itself.

## Decision

- The report draws one bar per audit in the same folder, fixed against not fixed, from the second audit on.
- An audit whose layout cannot be read is drawn as unread, never as zero findings.
- `render_audit_html.py` stays identical to the copy in Atlas.
- Bars link to earlier reports only when the page is opened from disk.

## Consequences

- A report shows the history as it was when it was built.
- The Atlas page that shows a scan while it runs is not copied: this audit is one agent without separate scanners or reviewers, and the board already streams its output.

## Alternatives

- **Links on the board's copy too:** rejected, because the page runs in a sandbox and the board does not serve the neighbouring files.
