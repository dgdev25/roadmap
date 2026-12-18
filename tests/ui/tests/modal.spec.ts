import { mkdirSync, writeFileSync } from "node:fs";
import path from "node:path";
import { test, expect, openBoard, card, column, api } from "./fixtures";

test.describe("Ticket modal", () => {
  test("opens from a card, navigates, and closes with Escape", async ({ page, board, pageErrors }) => {
    await openBoard(page, board);
    await card(page, "AA-03").click();
    const modal = page.locator("#modal-backdrop");
    await expect(modal).toHaveClass(/open/);
    await expect(page.locator("#m-title")).toContainText("Billing webhooks");
    await expect(page.locator("#m-close")).toBeFocused();

    await page.locator("#m-next").click();
    await expect(page.locator("#m-title")).not.toContainText("Billing webhooks");
    await page.locator("#m-prev").click();
    await expect(page.locator("#m-title")).toContainText("Billing webhooks");

    await page.keyboard.press("Escape");
    await expect(modal).not.toHaveClass(/open/);
    expect(pageErrors).toEqual([]);
  });

  test("keyboard users can open a card with Enter", async ({ page, board }) => {
    await openBoard(page, board);
    await card(page, "AA-06").focus();
    await page.keyboard.press("Enter");
    await expect(page.locator("#modal-backdrop")).toHaveClass(/open/);
    await expect(page.locator("#m-title")).toContainText("session fixation");
  });

  test("blocking requires a reason and resolution and writes ROADMAP.md", async ({ page, board, pageErrors }) => {
    await openBoard(page, board);
    await card(page, "AA-03").click();
    await page.locator("#m-actions button", { hasText: "Block" }).click();
    await expect(page.locator("#m-blk-reason")).toBeFocused();
    await page.locator("#m-blk-submit").click();
    // Empty required fields: nothing is written.
    expect(board.readRoadmap()).not.toContain("Waiting on Stripe keys");

    await page.locator("#m-blk-reason").fill("Waiting on Stripe keys");
    await page.locator("#m-blk-resolve").fill("Owner adds live keys to .env");
    await page.locator("#m-blk-submit").click();
    await expect(column(page, "Blocked").locator('.card[data-id="AA-03"]')).toBeVisible();
    await expect.poll(() => board.readRoadmap()).toContain("Waiting on Stripe keys");
    expect(board.readRoadmap()).toContain("Owner adds live keys to .env");

    // And back to In Progress from the modal sidebar status selector.
    await page.keyboard.press("Escape");
    await card(page, "AA-03").click();
    await page.locator("#m-side-status").selectOption("in_progress");
    await expect(column(page, "In Progress").locator('.card[data-id="AA-03"]')).toBeVisible();
    expect(pageErrors).toEqual([]);
  });

  test("comments persist and are served back by the API", async ({ page, board }) => {
    await openBoard(page, board);
    await card(page, "AA-05").click();
    const input = page.locator("#m-comment-input");
    if (!(await input.isVisible())) {
      await page.locator(".modal-tab", { hasText: /comment/i }).first().click();
    }
    await input.fill("Please include CSV export.");
    await page.locator("#m-comment-post").click();
    await expect(page.locator("#m-comment-feed")).toContainText("Please include CSV export.");
    const res = await api(page, "GET", "/api/ticket/AA-05/comments");
    expect(res.status).toBe(200);
    expect(JSON.stringify(res.json)).toContain("Please include CSV export.");
  });

  test("stopped ticket shows failure stage banner and Resume from Tester action", async ({ page, board, pageErrors }) => {
    const runsDir = board.stateRunsDir;
    mkdirSync(runsDir, { recursive: true });
    writeFileSync(
      path.join(runsDir, "AA-02-status.json"),
      JSON.stringify({
        id: "AA-02",
        state: "failed",
        stage: "tester",
        agent: "codex",
        exit_code: 1,
        message: "Tester exited with code 1",
        question: "",
        updated_at: "2026-12-11T14:00:00Z",
      }),
      "utf8",
    );
    await openBoard(page, board);
    await card(page, "AA-02").click();
    await page.locator(".modal-tab", { hasText: /overview/i }).click();
    await expect(page.locator("#m-body")).toContainText("Stopped on Failure — Tester (codex)");
    await expect(page.locator("#ov-resume-stage-btn")).toHaveText("Resume from Tester");
    await expect(page.locator("#ov-restart-fresh-btn")).toHaveText("Restart from Beginning");
    await expect(page.locator("#m-actions button", { hasText: "Resume from Tester" })).toBeVisible();
    expect(pageErrors).toEqual([]);
  });

  test("completed dependency pills are styled green while open ones stay blue", async ({ page, board, pageErrors }) => {
    await openBoard(page, board);

    // AA-02 depends on AA-01 (already Done) -> pill should have dep-done class in overview and sidebar.
    await card(page, "AA-02").click();
    await page.locator(".modal-tab", { hasText: /overview/i }).click();
    const aa01SideChip = page.locator('.jira-side .dep-chip[data-jump="AA-01"]');
    const aa01MainChip = page.locator('.jira-main .dep-chip[data-jump="AA-01"]');
    await expect(aa01SideChip).toHaveClass(/dep-done/);
    await expect(aa01MainChip).toHaveClass(/dep-done/);
    const doneColor = await aa01SideChip.evaluate((el) => getComputedStyle(el).color);

    // AA-03 depends on AA-02 (In Progress) -> pill should not have dep-done class.
    await page.keyboard.press("Escape");
    await card(page, "AA-03").click();
    const aa02SideChip = page.locator('.jira-side .dep-chip[data-jump="AA-02"]');
    const aa02MainChip = page.locator('.jira-main .dep-chip[data-jump="AA-02"]');
    await expect(aa02SideChip).not.toHaveClass(/dep-done/);
    await expect(aa02MainChip).not.toHaveClass(/dep-done/);
    const openColor = await aa02SideChip.evaluate((el) => getComputedStyle(el).color);
    expect(doneColor).not.toBe(openColor);

    expect(pageErrors).toEqual([]);
  });

  test("title-only ticket Enrich button launches Enrich flow; saving reopens modal with only green Run", async ({ page, board, pageErrors }) => {
    await page.route("**/api/enrich/draft", async (route) => {
      const body = route.request().postDataJSON();
      expect(body).toEqual({ ids: ["AA-07"] });
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          ok: true,
          cli: "claude",
          drafts: [
            {
              id: "AA-07",
              title: "Harden CSP headers",
              status_check: "open",
              story: "As a security engineer, I want nonce-based CSP headers on all board endpoints so I can prevent inline script injection across every local dashboard route.",
              technical_context: ["Send per-response nonces on inline script and style tags across /, /commits, and /analytics while keeping style-src-attr scoped cleanly."],
              files: ["plugins/roadmap/skills/roadmap/scripts/roadmap_pkg/server.py", "Cargo.toml", "TECHNICAL_IMPLEMENTATION_PLAN.md:144", "ROADMAP.md:10"],
              verify: "Run Playwright security spec && cargo fmt --all -- --check && cargo clippy -p verinull-crypto --all-targets -- -D warnings && cargo test --workspace --all-targets",
              guardrails: "Do not allow unsafe-inline in script-src or style-src-elem, keep #![forbid(unsafe_code)] intact across every crate, and never break existing public APIs.",
              criteria: ["Zero CSP violations on board load"],
            },
          ],
        }),
      });
    });

    await openBoard(page, board);
    await card(page, "AA-07").click();

    const enrichBtn = page.locator("#m-actions button.btn-enrich");
    await expect(enrichBtn).toHaveText("Enrich");
    await expect(page.locator("#m-actions button.btn-approve")).toHaveCount(0);
    await expect(page.locator("#m-actions button", { hasText: "Done" })).toHaveClass(/btn-done-soft/);

    // Clicking Enrich immediately launches /api/enrich/draft and opens the Enrich review modal without horizontal overflow.
    await enrichBtn.click();
    await expect(page.locator("#enrich-backdrop")).toHaveClass(/open/);
    await expect(page.locator("#enrich-body")).toContainText("nonce-based CSP headers");
    const enrichOverflow = await page.locator("#enrich-body").evaluate((el) => el.scrollWidth - el.clientWidth);
    expect(enrichOverflow).toBeLessThanOrEqual(0);

    // Saving the enrichment writes ROADMAP.md and automatically reopens AA-07 with only a green "Run" button.
    await page.locator("#enrich-apply").click();
    await expect(page.locator("#enrich-backdrop")).not.toHaveClass(/open/);
    await expect(page.locator("#modal-backdrop")).toHaveClass(/open/);
    await expect(page.locator("#m-title")).toContainText("Harden CSP headers");
    const modalOverflow = await page.locator("#m-body").evaluate((el) => el.scrollWidth - el.clientWidth);
    expect(modalOverflow).toBeLessThanOrEqual(0);

    const runBtn = page.locator("#m-actions button.btn-approve");
    await expect(runBtn).toHaveText("Run");
    await expect(page.locator("#m-actions button", { hasText: /Enrich/ })).toHaveCount(0);

    // Verify & Guardrails render as stacked horizontal accordions that expand on click.
    const verifyAcc = page.locator("#m-body details.acc-verify");
    const guardAcc = page.locator("#m-body details.acc-guard");
    await expect(verifyAcc).toBeVisible();
    await expect(guardAcc).toBeVisible();
    await verifyAcc.locator("summary").click();
    await expect(verifyAcc.locator(".acc-cmd-block")).toContainText("Run Playwright security spec");
    await guardAcc.locator("summary").click();
    await expect(guardAcc.locator(".acc-prose")).toContainText("Do not allow unsafe-inline");
    expect(pageErrors).toEqual([]);
  });
});
