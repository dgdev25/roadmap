import { test as base, expect, type Page } from "@playwright/test";
import { spawn, type ChildProcess } from "node:child_process";
import { readFileSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { createInterface } from "node:readline";

const here = path.dirname(fileURLToPath(import.meta.url));
const serveFixture = path.resolve(here, "..", "serve_fixture.py");
const python = process.env.PYTHON || (process.platform === "win32" ? "python" : "python3");

export type Board = {
  url: string;
  repo: string;
  roadmap: string;
  stateRunsDir: string;
  readRoadmap: () => string;
};

async function startBoard(): Promise<{ board: Board; proc: ChildProcess }> {
  const proc = spawn(python, [serveFixture], { stdio: ["pipe", "pipe", "inherit"] });
  const rl = createInterface({ input: proc.stdout! });
  const first = await new Promise<string>((resolve, reject) => {
    const timer = setTimeout(() => reject(new Error("board fixture did not start within 30s")), 30_000);
    rl.once("line", (line) => {
      clearTimeout(timer);
      resolve(line);
    });
    proc.once("exit", (code) => reject(new Error(`board fixture exited early (${code})`)));
  });
  const info = JSON.parse(first);
  if (info.error) throw new Error(info.error);
  return {
    proc,
    board: { ...info, readRoadmap: () => readFileSync(info.roadmap, "utf8") },
  };
}

/** Collects console errors and uncaught exceptions so every test can assert a clean page. */
export function trackErrors(page: Page): string[] {
  const errors: string[] = [];
  page.on("pageerror", (e) => errors.push(`pageerror: ${e.message}`));
  page.on("console", (m) => {
    // HTTP failures are reported (with their URL) by the response listener below.
    if (m.type() === "error" && !m.text().startsWith("Failed to load resource")) errors.push(`console: ${m.text()}`);
  });
  page.on("response", (r) => {
    const url = new URL(r.url());
    if (r.status() >= 400 && url.pathname !== "/favicon.ico") errors.push(`http ${r.status()}: ${url.pathname}`);
  });
  return errors;
}

export const test = base.extend<{ board: Board; pageErrors: string[] }>({
  board: async ({}, use) => {
    const { board, proc } = await startBoard();
    await use(board);
    // Closing stdin tells the fixture to stop the server and delete the repo (portable shutdown).
    proc.stdin?.end();
    await new Promise<void>((resolve) => {
      const t = setTimeout(() => {
        proc.kill();
        resolve();
      }, 15_000);
      proc.once("exit", () => {
        clearTimeout(t);
        resolve();
      });
    });
  },
  pageErrors: async ({ page }, use) => {
    const errors = trackErrors(page);
    await use(errors);
    expect(errors, "no console errors or uncaught exceptions").toEqual([]);
  },
});

export { expect };

export async function openBoard(page: Page, board: Board): Promise<void> {
  await page.goto(board.url + "/");
  await expect(page.locator("#mount .card").first()).toBeVisible();
}

export function card(page: Page, id: string) {
  return page.locator(`#mount .card[data-id="${id}"]`);
}

export function column(page: Page, title: string) {
  return page.locator("#mount section.col").filter({ has: page.locator(".col-title", { hasText: title }) });
}

/** Calls the board's JSON API with the page's own session token (same as the UI does). */
export async function api(page: Page, method: "GET" | "POST", route: string, body?: unknown) {
  return page.evaluate(
    async ({ method, route, body }) => {
      const headers: Record<string, string> = { "Content-Type": "application/json" };
      // @ts-expect-error ROADMAP_META is injected by the server-rendered template
      if (method === "POST") headers["X-Roadmap-Token"] = ROADMAP_META.api_token;
      const res = await fetch(route, { method, headers, body: body === undefined ? undefined : JSON.stringify(body) });
      return { status: res.status, json: await res.json().catch(() => null) };
    },
    { method, route, body },
  );
}
