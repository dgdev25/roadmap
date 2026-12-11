import { defineConfig, devices } from "@playwright/test";

// Supported Node.js lines are the three newest in support (22, 24, 26). `npm ci` already refuses
// older Node through .npmrc engine-strict; this guard also covers `npx playwright test` run directly.
const MIN_NODE_MAJOR = 22;
const nodeMajor = Number(process.versions.node.split(".")[0]);
if (nodeMajor < MIN_NODE_MAJOR) {
  throw new Error(`The UI tests require Node.js ${MIN_NODE_MAJOR}+ (found ${process.versions.node}).`);
}

// Each test gets its own throwaway git repo + board server (see tests/fixtures.ts),
// so tests are fully isolated and can run in parallel on Linux, macOS, and Windows.
const executablePath = process.env.PW_CHROMIUM_EXECUTABLE || undefined;

export default defineConfig({
  testDir: "./tests",
  fullyParallel: true,
  forbidOnly: !!process.env.CI,
  retries: process.env.CI ? 1 : 0,
  workers: process.env.CI ? 2 : undefined,
  timeout: 45_000,
  expect: { timeout: 10_000 },
  reporter: process.env.CI
    ? [["list"], ["html", { open: "never" }], ["junit", { outputFile: "test-results/junit.xml" }]]
    : [["list"], ["html", { open: "never" }]],
  use: {
    trace: "retain-on-failure",
    screenshot: "only-on-failure",
    video: "off",
    launchOptions: { executablePath },
  },
  projects: [
    { name: "chromium", use: { ...devices["Desktop Chrome"] }, testIgnore: /responsive\.spec\.ts/ },
    { name: "mobile", use: { ...devices["Pixel 7"] }, testMatch: /responsive\.spec\.ts/ },
  ],
});
