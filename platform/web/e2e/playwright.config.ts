import { defineConfig } from "@playwright/test";

// Serves the BUILT static export (e2e/.out, see run.sh) with a tiny static server; /api is mocked in
// the tests (page.route), so no platform-api is needed.
export default defineConfig({
  testDir: "./tests",
  fullyParallel: false,
  workers: 1,
  retries: 0,
  reporter: [["list"]],
  timeout: 90_000,
  use: {
    baseURL: "http://127.0.0.1:4173",
    viewport: { width: 1440, height: 900 },
    browserName: "chromium",
    screenshot: "only-on-failure",
  },
  webServer: {
    command: "node serve.mjs",
    url: "http://127.0.0.1:4173/healthz",
    reuseExistingServer: false,
    timeout: 20_000,
  },
});
