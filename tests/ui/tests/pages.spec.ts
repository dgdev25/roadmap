import { test, expect } from "./fixtures";

test.describe("Run Commits and Analytics workspaces", () => {
  test("/commits lists the ticket branch and its diff", async ({ page, board, pageErrors }) => {
    await page.goto(board.url + "/");
    await expect(page.locator("#commits-unmerged-pill")).toContainText("1");
    await page.locator("#view-commits").click();
    await expect(page).toHaveURL(/\/commits$/);
    await expect(page.locator("body")).toContainText("AA-02");
    await expect(page.locator("body")).toContainText("add login");
    await page.getByText(/Files Changed/i).first().click();
    await expect(page.locator("body")).toContainText("auth.py");
    expect(pageErrors).toEqual([]);
  });

  test("/analytics renders without errors", async ({ page, board, pageErrors }) => {
    await page.goto(board.url + "/analytics");
    await expect(page.locator("body")).toContainText(/velocity|burndown/i);
    expect(pageErrors).toEqual([]);
  });
});
