import AxeBuilder from "@axe-core/playwright";
import { test, expect, openBoard, card } from "./fixtures";

// Automated WCAG 2.x A/AA scan. Fails on critical violations; serious ones are attached to the report.
for (const view of ["board", "modal"] as const) {
  test(`no critical accessibility violations: ${view}`, async ({ page, board }, testInfo) => {
    await openBoard(page, board);
    if (view === "modal") {
      await card(page, "AA-03").click();
      await expect(page.locator("#modal-backdrop")).toHaveClass(/open/);
    }
    const results = await new AxeBuilder({ page }).withTags(["wcag2a", "wcag2aa"]).analyze();
    await testInfo.attach("axe-results.json", { body: JSON.stringify(results.violations, null, 2), contentType: "application/json" });
    const critical = results.violations.filter((v) => v.impact === "critical");
    expect(critical.map((v) => `${v.id}: ${v.help} (${v.nodes.length} nodes)`)).toEqual([]);
  });
}
