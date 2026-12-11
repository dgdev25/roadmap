import { test, expect, openBoard, card, column } from "./fixtures";

test.describe("Kanban board", () => {
  test("renders every ticket in the right column, in dev order", async ({ page, board, pageErrors }) => {
    await openBoard(page, board);
    await expect(column(page, "To Do").locator(".card")).toHaveCount(5);
    await expect(column(page, "In Progress").locator(".card")).toHaveCount(1);
    await expect(column(page, "Blocked").locator(".card")).toHaveCount(0);
    await expect(column(page, "Done").locator(".card")).toHaveCount(1);
    await expect(column(page, "In Progress").locator(".card")).toHaveAttribute("data-id", "AA-02");
    await expect(column(page, "Done").locator(".card")).toHaveAttribute("data-id", "AA-01");

    // Dev-order badges respect [depends:] edges.
    const order = async (id: string) => Number((await card(page, id).locator(".corder").textContent())!.replace("#", ""));
    expect(await order("AA-01")).toBeLessThan(await order("AA-02"));
    expect(await order("AA-02")).toBeLessThan(await order("AA-03"));
    expect(await order("AA-03")).toBeLessThan(await order("AA-05"));
    expect(await order("AA-04")).toBeLessThan(await order("AA-05"));
    await expect(card(page, "AA-03").locator(".badge", { hasText: "After AA-02" })).toBeVisible();
    expect(pageErrors).toEqual([]);
  });

  test("KPI strip summarises progress", async ({ page, board }) => {
    await openBoard(page, board);
    await expect(page.locator("#kpi-pct")).toHaveText("14%");
    await expect(page.locator("#kpi-frac")).toContainText("1 / 7");
    await expect(page.locator("#kpi-next")).toContainText("AA-02");
    await expect(page.locator("#kpi-parked")).toHaveText("0");
    await expect(page.locator("#kpi-epics")).toHaveText("0 / 2");
  });

  test("category pills are colour-coded", async ({ page, board }) => {
    await openBoard(page, board);
    await expect(card(page, "AA-06").locator(".badge-red", { hasText: "Bug" })).toBeVisible();
    await expect(card(page, "AA-03").locator(".badge-orange", { hasText: "Feature" })).toBeVisible();
    await expect(card(page, "AA-07").locator(".badge-blue", { hasText: "Security" })).toBeVisible();
  });

  test("search, quick filters, epic filter, and Hide Done narrow the board", async ({ page, board, pageErrors }) => {
    await openBoard(page, board);
    await page.locator("#search").fill("webhooks");
    await expect(page.locator("#mount .card")).toHaveCount(1);
    await expect(card(page, "AA-03")).toBeVisible();
    await expect(page.locator("#result-meta")).toContainText("1 of 7");
    await page.locator("#clear-filters").click();
    await expect(page.locator("#mount .card")).toHaveCount(7);

    await page.locator('#quick-seg [data-quick="ui"]').click();
    await expect(page.locator("#mount .card")).toHaveCount(1);
    await expect(card(page, "AA-04")).toBeVisible();
    await page.locator('#quick-seg [data-quick="all"]').click();

    const epicOptions = await page.locator("#epic-select option").allTextContents();
    expect(epicOptions.some((o) => o.includes("Product"))).toBeTruthy();
    const product = (await page.locator("#epic-select option", { hasText: "Product" }).getAttribute("value"))!;
    await page.locator("#epic-select").selectOption(product);
    await expect(page.locator("#mount .card")).toHaveCount(3);
    await page.locator("#clear-filters").click();

    await page.locator('[data-collapse-col="done"]').click();
    await expect(page.locator('.col.col-done')).toHaveClass(/col-collapsed/);
    await expect(card(page, "AA-01")).not.toBeVisible();
    await page.locator('.col.col-done .col-rail').click();
    await expect(card(page, "AA-01")).toBeVisible();
    expect(pageErrors).toEqual([]);
  });

  test("theme toggle switches and persists across reloads", async ({ page, board }) => {
    await openBoard(page, board);
    const html = page.locator("html");
    const before = await html.getAttribute("data-theme");
    await page.locator("#theme-btn").click();
    const after = before === "dark" ? "light" : "dark";
    await expect(html).toHaveAttribute("data-theme", after);
    await page.reload();
    await expect(html).toHaveAttribute("data-theme", after);
  });

  test("By Epic and Dependency Map views render", async ({ page, board, pageErrors }) => {
    await openBoard(page, board);
    await page.locator("#view-lanes").click();
    await expect(page.locator("#mount")).toContainText("Foundations");
    await expect(page.locator("#mount")).toContainText("Product");

    await page.locator("#view-map").click();
    await expect(page.locator("#canvas-stage")).toBeVisible();
    // One edge per [depends:] link (AA-02<-AA-01, AA-03<-AA-02, AA-06<-AA-02, AA-04<-AA-02, AA-05<-AA-03, AA-05<-AA-04).
    await expect.poll(async () => page.locator("#canvas-edges path").count()).toBeGreaterThanOrEqual(6);
    const zoomBefore = await page.locator("#z-lbl").textContent();
    await page.locator("#z-in").click();
    await expect(page.locator("#z-lbl")).not.toHaveText(zoomBefore!);
    await page.locator("#z-fit").click();

    await page.locator("#view-board").click();
    await expect(column(page, "To Do")).toBeVisible();
    expect(pageErrors).toEqual([]);
  });
});
