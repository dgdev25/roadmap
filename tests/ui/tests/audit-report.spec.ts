import AxeBuilder from "@axe-core/playwright";
import { execFileSync } from "node:child_process";
import { mkdirSync, writeFileSync } from "node:fs";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
import type { Page } from "@playwright/test";
import { test, expect } from "./fixtures";

const here = path.dirname(fileURLToPath(import.meta.url));
const renderer = path.resolve(here, "../../../plugins/roadmap/skills/roadmap/audit/scripts/render_audit_html.py");
const python = process.env.PYTHON || (process.platform === "win32" ? "python" : "python3");

const finding = (num: number, mark: string, sev = "P2") => {
  const done = mark === "x";
  const s = done ? "~~" : "";
  return [
    `- [${mark}] ${s}**[${num}] [${sev}] Bug** — Finding number ${num}${done ? "~~ **COMPLETED 2026-12-10**" : ""}`,
    `      ${s}What ${num}.${s}`,
    `      ${s}Why ${num}.${s}`,
    `      📍 src/file${num}.py:${num}`,
    ...(done ? [`      ↳ Fixed: repaired ${num} (abc1234)`] : []),
    "",
  ].join("\n");
};
const audit = (...marks: string[]) =>
  `# Codebase Audit — 2026-12-10\n\n## Bugs\n\n${marks.map((m, i) => finding(i + 1, m, `P${i % 4}`)).join("\n")}\n## Refactoring\n\nNone found.\n`;

function writeAudit(repo: string, md: string): string {
  const dir = path.join(repo, "docs", "audits");
  mkdirSync(dir, { recursive: true });
  const file = path.join(dir, "audit-2026-12-10.md");
  writeFileSync(file, md, "utf8");
  return file;
}
const render = (file: string, repo: string) => execFileSync(python, [renderer, file, "--strict"], { cwd: repo });
const rows = (page: Page, state: string) => page.locator(`.row.${state}`);

test("report served by the board works under its sandboxed policy", async ({ page, board, pageErrors }) => {
  writeAudit(board.repo, audit(" ", "~", "x", " "));
  await page.goto(new URL("/api/audit/html", board.url).href);
  await expect(rows(page, "working")).toHaveCount(1);
  await expect(rows(page, "working")).toHaveCSS("animation-name", "pulse");
  // This page may not fetch, so it must not promise to update by itself.
  await expect(page.locator("#summary")).toContainText("Reload the page");
  await page.locator(".count.fixed").click();
  await expect(page.locator(".row")).toHaveCount(1);
  await page.locator(".row .title").click();
  await expect(page.locator("#panel")).toContainText("repaired 3");
  await page.locator("#themeToggle").click();
  await expect(page.locator("html")).toHaveAttribute("data-theme", "dark");
  expect(pageErrors).toEqual([]);
});

test("open report follows the work and keeps the reader's place", async ({ page, board, pageErrors }) => {
  const file = writeAudit(board.repo, audit("~", " ", " "));
  render(file, board.repo);
  await page.goto(pathToFileURL(file.replace(/\.md$/, ".html")).href);
  await page.getByLabel("Select finding 3").check();
  await page.locator("#searchBox").fill("finding");

  writeAudit(board.repo, audit("x", "~", " "));
  render(file, board.repo);
  await expect(page.locator(".row.just")).toContainText("Finding number 1");
  await expect(page.locator(".row.just")).toHaveCount(0);
  await expect(rows(page, "working")).toContainText("Finding number 2");
  await expect(page.locator("#panel")).toContainText("Finding number 2");
  await expect(page.locator("#selectionSummary")).toHaveText("1 selected");
  await expect(page.locator("#searchBox")).toHaveValue("finding");
  expect(pageErrors).toEqual([]);
});

test("a very long audit fits a phone and an empty one explains itself", async ({ page, board }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  const file = writeAudit(board.repo, audit(...Array<string>(300).fill(" ")));
  render(file, board.repo);
  await page.goto(pathToFileURL(file.replace(/\.md$/, ".html")).href);
  await expect(page.locator(".row")).toHaveCount(300);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
  writeAudit(board.repo, "# Codebase Audit — 2026-12-10\n\n## Bugs\n\nNone found.\n\n## Refactoring\n\nExcluded from this run by switch.\n");
  render(file, board.repo);
  await page.reload();
  await expect(page.locator("#list")).toContainText("No findings");
  await page.getByRole("tab", { name: "Refactoring 0" }).click();
  await expect(page.locator("#list")).toContainText("Excluded from this run by switch.");
});

for (const theme of ["light", "dark"] as const) {
  test(`report has no serious accessibility violations: ${theme}`, async ({ page, board }) => {
    const file = writeAudit(board.repo, audit("~", " ", "x", " "));
    render(file, board.repo);
    await page.emulateMedia({ reducedMotion: "reduce" });
    await page.goto(pathToFileURL(file.replace(/\.md$/, ".html")).href);
    if (theme === "dark") await page.locator("#themeToggle").click();
    const { violations } = await new AxeBuilder({ page }).withTags(["wcag2a", "wcag2aa"]).analyze();
    const bad = violations.filter((v) => v.impact === "critical" || v.impact === "serious");
    expect(bad.map((v) => `${v.id}: ${v.nodes.map((n) => n.target).join(", ")}`)).toEqual([]);
  });
}

test("audit history shows earlier audits and opens them", async ({ page, board, pageErrors }) => {
  const file = writeAudit(board.repo, audit("x", " "));
  const older = path.join(path.dirname(file), "audit-2026-12-01.md");
  writeFileSync(older, audit("x", "x", "x"), "utf8");
  writeFileSync(path.join(path.dirname(file), "audit-2026-11-30.md"), "# Audit\n\n## Bugs\n\n- an older layout\n", "utf8");
  render(older, board.repo);
  render(file, board.repo);

  await page.goto(new URL("/api/audit/html", board.url).href);
  await expect(page.locator("#hbars a")).toHaveCount(3);
  await expect(page.locator("#hsum")).toHaveText("3 audits, 4 of 5 findings fixed");
  await expect(page.locator("#hbars a[href]")).toHaveCount(0); // the board does not serve the files beside it
  expect((await new AxeBuilder({ page }).include(".hist").analyze()).violations).toEqual([]);

  await page.goto(pathToFileURL(file.replace(/\.md$/, ".html")).href);
  await page.locator("#hbars a").first().focus();
  await expect(page.locator("#tip")).toContainText("could not be read");
  await page.locator("#hbars a").nth(1).hover();
  await expect(page.locator("#tip")).toContainText("3 found, 3 fixed, 0 not fixed");
  await page.locator("#hbars a").nth(1).click();
  await expect(page).toHaveURL(/audit-2026-12-01\.html$/);
  expect(pageErrors).toEqual([]);
});
