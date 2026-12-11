import { test, expect } from "./fixtures";

// The board server is a local control plane that can launch agents; these are its guard rails.
test.describe("Local server hardening", () => {
  test("rejects a forged Host header (DNS rebinding)", async ({ request, board }) => {
    const res = await request.get(board.url + "/api/state", { headers: { Host: "evil.example:80" } });
    expect(res.status()).toBe(403);
  });

  test("rejects state-changing POSTs without the session token", async ({ request, board }) => {
    const res = await request.post(board.url + "/api/auto-start", { data: { enabled: true } });
    expect(res.status()).toBe(403);
    expect((await res.json()).code).toBe("invalid_token");
  });

  test("rejects cross-origin POSTs even with a token", async ({ page, board }) => {
    await page.goto(board.url + "/");
    const token = await page.evaluate(() => (globalThis as any).ROADMAP_META?.api_token ?? eval("ROADMAP_META.api_token"));
    const res = await page.request.post(board.url + "/api/auto-start", {
      data: { enabled: true },
      headers: { "X-Roadmap-Token": token, Origin: "https://evil.example" },
    });
    expect(res.status()).toBe(403);
  });

  test("rejects non-JSON POST bodies", async ({ request, board }) => {
    const res = await request.post(board.url + "/api/auto-start", {
      data: "enabled=true",
      headers: { "Content-Type": "application/x-www-form-urlencoded" },
    });
    expect(res.status()).toBe(415);
  });

  for (const route of ["/", "/commits", "/analytics"]) {
    test(`sends a nonce-based Content-Security-Policy on ${route}`, async ({ request, board }) => {
      const res = await request.get(board.url + route);
      expect(res.status()).toBe(200);
      expect(res.headers()["content-type"]).toContain("text/html");
      const csp = res.headers()["content-security-policy"];
      expect(csp, "Content-Security-Policy header").toBeTruthy();
      const directives = new Map(
        csp
          .split(";")
          .map((d) => d.trim())
          .filter(Boolean)
          .map((d) => [d.split(/\s+/)[0], d.split(/\s+/).slice(1)] as const),
      );
      expect(directives.get("default-src")).toEqual(["'none'"]);
      expect(directives.get("connect-src")).toEqual(["'self'"]);
      expect(directives.get("frame-ancestors")).toEqual(["'none'"]);
      const scriptSrc = directives.get("script-src") ?? [];
      expect(scriptSrc).toHaveLength(1);
      expect(scriptSrc[0]).toMatch(/^'nonce-[A-Za-z0-9_-]+'$/);
      // The page's own inline script and stylesheet carry that nonce; nothing else is allowed to run.
      const nonce = scriptSrc[0].slice("'nonce-".length, -1);
      const html = await res.text();
      expect(html).toContain(`<script nonce="${nonce}">`);
      expect(html).toContain(`<style nonce="${nonce}">`);
    });
  }

  test("pages load under the policy without CSP violations", async ({ page, board, pageErrors }) => {
    // pageErrors fails the test on any console error, which is where CSP violations are reported.
    await page.goto(board.url + "/");
    await expect(page.locator("#mount .card").first()).toBeVisible();
    // These two render from same-origin fetch() calls, so connect-src 'self' is exercised too.
    await page.goto(board.url + "/commits");
    await expect(page.locator("body")).toContainText("add login");
    await page.goto(board.url + "/analytics");
    await expect(page.locator("body")).toContainText(/velocity|burndown/i);
    // An inline script without the nonce must be refused.
    const injected = await page.evaluate(() => {
      (globalThis as any).__cspProbe = false;
      const s = document.createElement("script");
      s.textContent = "globalThis.__cspProbe = true";
      document.body.appendChild(s);
      return (globalThis as any).__cspProbe;
    });
    expect(injected).toBe(false);
    // The refused probe is logged as a console error by design; drop only that entry.
    const probe = pageErrors.findIndex((e) => e.includes("Content Security Policy") && e.includes("inline script"));
    expect(probe).toBeGreaterThanOrEqual(0);
    pageErrors.splice(probe, 1);
  });

  test("accepts the loopback aliases it advertises", async ({ request, board }) => {
    const port = new URL(board.url).port;
    for (const host of [`127.0.0.1:${port}`, `localhost:${port}`]) {
      const res = await request.get(board.url + "/health", { headers: { Host: host } });
      expect(res.status(), host).toBe(200);
    }
  });
});
