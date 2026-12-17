import { expect, test } from "@playwright/test";
// Explicit demo mode only (NEXT_PUBLIC_USE_MOCKS=true build): banner must show.
test("mock demo mode is labelled", async ({ page }) => {
  await page.goto("/en");
  await expect(page.getByTestId("mock-data-banner")).toBeVisible();
  await expect(page.getByRole("heading", { name: "Decision Workspace" })).toBeVisible();
});
