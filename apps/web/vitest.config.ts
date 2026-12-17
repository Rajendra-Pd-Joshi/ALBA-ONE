import { defineConfig } from "vitest/config";

// Unit tests only: Playwright specs under tests/e2e run via `npm run test:e2e:*`,
// not vitest (collecting them here fails with "Playwright Test did not expect
// test() to be called here").
export default defineConfig({
  test: {
    include: ["tests/**/*.test.ts", "src/**/*.test.ts", "src/**/*.test.tsx"],
    exclude: ["**/node_modules/**", "tests/e2e/**"],
  },
});
