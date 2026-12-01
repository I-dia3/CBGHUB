import { defineConfig } from "@playwright/test";

// Runs against the Compose test stack (`just e2e-up`): real Postgres, real API
// (CBG_ENV=test, frozen clock), built SPAs behind nginx on *.cbg.localhost:8088.
// One worker: tests share the DB and the server clock and reset both.
export default defineConfig({
  testDir: ".",
  fullyParallel: false,
  workers: 1,
  retries: 0,
  timeout: 30_000,
  expect: { timeout: 7_000 },
  forbidOnly: !!process.env.CI,
  reporter: [["list"], ["html", { open: "never", outputFolder: "playwright-report" }]],
  outputDir: "test-results",
  use: {
    trace: "retain-on-failure",
    screenshot: "only-on-failure",
    video: "retain-on-failure",
    serviceWorkers: "block",
  },
  projects: [
    { name: "auth", testMatch: "auth/e2e/**/*.spec.ts" },
    { name: "admin", testMatch: "admin/e2e/**/*.spec.ts" },
  ],
});
