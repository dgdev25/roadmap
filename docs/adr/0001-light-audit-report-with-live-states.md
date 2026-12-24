# 0001. Light audit report with live work states

- **Status:** Accepted
- **Date:** 2026-12-24

## Context

The audit HTML report was a dark, terminal-styled page with three stacked tables. It was hard to read. "Being worked on" and "done" were both green, so progress was hard to follow.

## Decision

- The report is light by default. A softer dark theme is one click away.
- Findings are one list beside a details panel, with tabs for Bugs, Refactoring and Features.
- Every finding is in one of four states: being fixed (pulsing blue border), waiting, fixed or not fixed.
- Priority labels are solid colours that never use the blue or green of the states.
- The page builds its rows from embedded JSON, using text nodes only, so audit text cannot become markup.

## Consequences

- The Compact and Detailed views and the page-width buttons are gone. Audit focus and security details appear only in the Markdown view.
- The report needs JavaScript. The markdown file beside it holds the same findings.
- The board serves the report in a sandbox that blocks network requests, so that copy does not update by itself.

## Alternatives

- **Recolour the old page:** rejected, because the stacked tables and crowded controls would remain.
- **Relax the sandbox so the served page can update itself:** rejected, because it weakens the local server's security.
