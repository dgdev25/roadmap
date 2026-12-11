import { test, expect, openBoard } from "./fixtures";

test("board is usable on a phone-sized viewport", async ({ page, board, pageErrors }) => {
  await openBoard(page, board);
  await expect(page.locator("#mount .card")).toHaveCount(7);
  await page.locator('#mount .card[data-id="AA-03"]').tap();
  await expect(page.locator("#modal-backdrop")).toHaveClass(/open/);
  await expect(page.locator("#m-close")).toBeInViewport();
  expect(pageErrors).toEqual([]);
});
