import { test, expect, openBoard, api } from "./fixtures";

test.describe("Toolbar controls", () => {
  test("Auto-Start toggle persists to the server state", async ({ page, board, pageErrors }) => {
    await openBoard(page, board);
    const toggle = page.locator("#auto-start-btn");
    await expect(toggle).toHaveAttribute("aria-checked", "false");
    await toggle.click();
    await expect(toggle).toHaveAttribute("aria-checked", "true");
    await expect.poll(async () => (await api(page, "GET", "/api/state")).json?.meta?.auto_start).toBe(true);
    await page.reload();
    await expect(page.locator("#auto-start-btn")).toHaveAttribute("aria-checked", "true");
    await page.locator("#auto-start-btn").click();
    await expect(page.locator("#auto-start-btn")).toHaveAttribute("aria-checked", "false");
    expect(pageErrors).toEqual([]);
  });

  test("Agents dialog opens, switches panes, and closes", async ({ page, board, pageErrors }) => {
    await openBoard(page, board);
    await page.locator("#agents-btn").click();
    const dlg = page.locator("#agents-backdrop");
    await expect(dlg).toHaveClass(/open/);
    await expect(page.locator("#ag-sel-builder")).toBeVisible();
    await expect(page.locator("#ag-max-parallel-btns button")).toHaveCount(4);
    await page.locator("#ag-close").click();
    await expect(dlg).not.toHaveClass(/open/);
    expect(pageErrors).toEqual([]);
  });

  test("Agents Auto-Failover toggle persists to server state and across reload", async ({ page, board, pageErrors }) => {
    await openBoard(page, board);
    await page.locator("#agents-btn").click();
    await page.locator('[data-agtab="automation"]').click();
    const toggle = page.locator("#ag-auto-failover-btn");
    await expect(toggle).toHaveAttribute("aria-checked", "false");
    await toggle.click();
    await expect(toggle).toHaveAttribute("aria-checked", "true");
    await page.locator("#ag-save").click();
    await expect.poll(async () => (await api(page, "GET", "/api/state")).json?.meta?.auto_failover).toBe(true);
    await page.reload();
    await page.locator("#agents-btn").click();
    await page.locator('[data-agtab="automation"]').click();
    await expect(page.locator("#ag-auto-failover-btn")).toHaveAttribute("aria-checked", "true");
    await page.locator("#ag-close").click();
    expect(pageErrors).toEqual([]);
  });

  test("Audit dialog opens cleanly and hides footer action buttons when no open findings or in loop modes", async ({ page, board, pageErrors }) => {
    await openBoard(page, board);
    await page.locator("#tools-btn").click();
    await expect(page.locator("#tools-menu")).toBeVisible();
    await page.locator("#audit-btn").click();
    await expect(page.locator("#audit-backdrop")).toHaveClass(/open/);
    await expect(page.locator("#aud-import-btn")).toBeHidden();
    await expect(page.locator("#aud-run-seq-btn")).toBeHidden();
    await page.locator('[data-rmode="bug-loop"]').click();
    await expect(page.locator("#aud-run-btn")).toHaveText("Start Bug-Fix Loop");
    await expect(page.locator("#aud-import-btn")).toBeHidden();
    await expect(page.locator("#aud-run-seq-btn")).toBeHidden();
    await page.locator('[data-rmode="loop"]').click();
    await expect(page.locator("#aud-run-btn")).toHaveText("Start Sweep Loop");
    await expect(page.locator("#aud-import-btn")).toBeHidden();
    await expect(page.locator("#aud-run-seq-btn")).toBeHidden();
    await page.locator('[data-rmode="readonly"]').click();
    await expect(page.locator("#aud-run-btn")).toHaveText("Run Audit");
    await expect(page.locator("#aud-import-btn")).toBeHidden();
    await expect(page.locator("#aud-run-seq-btn")).toBeHidden();
    await page.locator("#aud-close").click();
    await expect(page.locator("#audit-backdrop")).not.toHaveClass(/open/);
    expect(pageErrors).toEqual([]);
  });
});
