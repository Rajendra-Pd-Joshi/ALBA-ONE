import { defineConfig, devices } from "@playwright/test";
/**
 * Projects:
 * - `e2e`: real API (scripts/e2e-real-api.sh starts backend fake/local
 *   modes + seeded DB + Next build; NEXT_PUBLIC_USE_MOCKS=false).
 * - `mock`: explicit demo build only (NEXT_PUBLIC_USE_MOCKS=true).
 */
export default defineConfig({
  testDir: "./tests/e2e",
  fullyParallel: false,
  workers: 1,
  retries: process.env.CI ? 1 : 0,
  timeout: 120_000,
  use: {
    baseURL: process.env.PLAYWRIGHT_BASE_URL ?? "http://127.0.0.1:3000",
    trace: "on-first-retry",
  },
  projects: [
    { name: "e2e", testMatch: /decision-flow\.spec\.ts/, use: { ...devices["Desktop Chrome"] } },
    { name: "mock", testMatch: /mock-demo\.spec\.ts/, use: { ...devices["Desktop Chrome"] } },
  ],
});
