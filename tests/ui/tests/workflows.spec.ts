import { test, expect, openBoard, api } from "./fixtures";

test.describe("Workflows: inline edit, quick-add, shortcuts, and worktree hygiene", () => {
  test("Keyboard shortcuts switch views (1/2/3), focus search (/), and open Quick-Add (n) / Audit (a)", async ({ page, board, pageErrors }) => {
    await openBoard(page, board);
    await page.keyboard.press("2");
    await expect(page.locator("#view-lanes")).toHaveClass(/active/);
    await expect(page).toHaveURL(/view=lanes/);

    await page.keyboard.press("3");
    await expect(page.locator("#view-map")).toHaveClass(/active/);

    await page.keyboard.press("1");
    await expect(page.locator("#view-board")).toHaveClass(/active/);

    await page.keyboard.press("/");
    await expect(page.locator("#search")).toBeFocused();
    await page.locator("#search").blur();

    await page.keyboard.press("n");
    await expect(page.locator("#add-ticket-backdrop")).toHaveClass(/open/);
    await page.keyboard.press("Escape");
    await expect(page.locator("#add-ticket-backdrop")).not.toHaveClass(/open/);

    await page.keyboard.press("a");
    await expect(page.locator("#audit-backdrop")).toHaveClass(/open/);
    await page.keyboard.press("Escape");
    await expect(page.locator("#audit-backdrop")).not.toHaveClass(/open/);
    expect(pageErrors).toEqual([]);
  });

  test("Quick-Add modal creates a ticket and Inline Ticket Modal editor saves without dropping it", async ({ page, board, pageErrors }) => {
    await openBoard(page, board);
    await page.keyboard.press("n");
    await expect(page.locator("#add-ticket-backdrop")).toHaveClass(/open/);
    await page.locator("#add-t-title").fill("Playwright created ticket");
    await page.locator("#add-ticket-submit").click();
    await expect(page.locator("#add-ticket-backdrop")).not.toHaveClass(/open/);

    const card = page.locator(".card", { hasText: "Playwright created ticket" }).first();
    await expect(card).toBeVisible();
    await card.click();
    await expect(page.locator("#modal-backdrop")).toHaveClass(/open/);

    await page.locator("#m-actions button", { hasText: "Edit" }).click();
    await expect(page.locator("#inline-edit-panel")).toBeVisible();
    await expect(page.locator("#ie-save")).toHaveClass(/btn-primary/);
    await page.locator("#ie-title").fill("Playwright edited ticket");
    await page.locator("#ie-save").click();

    await expect(page.locator("#inline-edit-panel")).toHaveCount(0);
    await page.locator("#m-close").click();
    await expect(page.locator(".card", { hasText: "Playwright edited ticket" }).first()).toBeVisible();
    expect(pageErrors).toEqual([]);
  });

  test("Agents Worktree Hygiene panel loads /api/worktrees and runs Prune Orphans cleanly", async ({ page, board, pageErrors }) => {
    await openBoard(page, board);
    const wtRes = await api(page, "GET", "/api/worktrees");
    expect(wtRes.status).toBe(200);
    expect(Array.isArray(wtRes.json?.worktrees)).toBe(true);

    await page.locator("#agents-btn").click();
    await page.locator('[data-agtab="automation"]').click();
    await expect(page.locator('[data-agtab="automation"]')).toHaveAttribute("aria-selected", "true");
    await expect(page.locator("#ag-wt-summary")).toBeVisible();
    await page.locator("#ag-wt-prune-btn").click();
    await page.locator("#ag-close").click();
    expect(pageErrors).toEqual([]);
  });
});
