import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Page } from "@playwright/test";

/**
 * Step 9 real-API e2e (project `e2e`): backend in labelled fake/local
 * modes + seeded synthetic demo DB + Next production build, driven via
 * scripts/e2e-real-api.sh. Dev-stub login only (APP_ENV=test).
 */
async function devLogin(page: Page, locale: string, user: string, role: string) {
  await page.goto(`/${locale}/login`);
  await page.locator("#dev-user").fill(user);
  await page.locator("#dev-role").selectOption(role);
  await page.getByRole("button", { name: locale === "ja" ? "ローカル開発ログイン" : "Local dev sign-in" }).click();
  await expect(page).toHaveURL(new RegExp(`/${locale}$`));
}
async function logout(page: Page, locale: string) {
  await page.getByRole("button", { name: locale === "ja" ? "ログアウト" : "Sign out" }).click();
  await expect(page).toHaveURL(new RegExp(`/${locale}/login`));
}

test("EN full flow: create -> approve -> outcome -> steward write-back, no mocks", async ({ page }) => {
  await devLogin(page, "en", "analyst-e2e", "analyst");
  await expect(page.getByTestId("mock-data-banner")).toHaveCount(0);
  await page.locator("#question").fill("Should we prioritize route TYO-OI-B3 delivery tomorrow?");
  await page.getByRole("button", { name: "Create decision" }).click();
  await expect(page.getByTestId("decision-detail")).toBeVisible({ timeout: 30_000 });
  await expect(page.locator("#comparison-table-heading")).toBeVisible();
  await expect(page.getByText("awaiting_approval").first()).toBeVisible();
  if (process.env.E2E_SCREENSHOT_DIR) await page.screenshot({ path: `${process.env.E2E_SCREENSHOT_DIR}/workspace-en-light.png`, fullPage: true });
  const axe = await new AxeBuilder({ page }).analyze();
  expect(axe.violations).toEqual([]);

  await logout(page, "en");
  await devLogin(page, "en", "approver-e2e", "approver");
  await page.goto("/en/approvals");
  await page.getByRole("button", { name: /TYO-OI-B3/ }).first().click();
  await expect(page.getByTestId("decision-detail")).toBeVisible();
  await page.locator("#rationale").fill("Approved: evidence and gates reviewed, buffer held.");
  await page.getByRole("button", { name: "Approve", exact: true }).click();
  await expect(page.getByText(/Approval recorded/)).toBeVisible({ timeout: 30_000 });

  // Outcome entry (approver has outcomes:review)
  await expect(page.locator("#kpis")).toBeVisible();
  await page.locator("select[id^=label-]").first().selectOption("confirmed");
  await page.locator("#variance").fill("Cold-chain SLA held with buffer");
  await page.getByRole("button", { name: "Submit outcome" }).click();
  await expect(page.getByText(/Outcome saved/)).toBeVisible({ timeout: 30_000 });

  await logout(page, "en");
  await devLogin(page, "en", "steward-e2e", "knowledge_steward");
  await page.goto("/en/outcomes");
  await page.locator('li', { hasText: /dec_[0-9a-f]{10}/ }).locator('button').first().click({ timeout: 15000 });
  await expect(page.locator("#lesson-en")).toBeVisible();
  if (!(await page.locator("#lesson-en").inputValue())) await page.locator("#lesson-en").fill("Hold a cold-chain buffer on TYO-OI-B3 when gates are unverified.");
  if (!(await page.locator("#lesson-ja").inputValue())) await page.locator("#lesson-ja").fill("未検証ゲートがある場合はTYO-OI-B3で定温バッファを確保する。");
  await page.getByRole("button", { name: "Approve lesson" }).click();
  await expect(page.getByText(/Lesson written back/)).toBeVisible({ timeout: 30_000 });
  if (process.env.E2E_SCREENSHOT_DIR) await page.screenshot({ path: `${process.env.E2E_SCREENSHOT_DIR}/outcomes-en.png`, fullPage: true });
});

test("JA pages + KB search + quality render from real API with axe clean", async ({ page }) => {
  await devLogin(page, "ja", "analyst-ja", "analyst");
  for (const path of ["/ja", "/ja/approvals", "/ja/knowledge", "/ja/outcomes", "/ja/quality"]) {
    await page.goto(path);
    await expect(page.locator("h1")).toBeVisible();
    const axe = await new AxeBuilder({ page }).analyze();
    expect(axe.violations, path).toEqual([]);
  }
  await page.goto("/ja/knowledge");
  await page.locator("#kb-query").fill("cold chain SLA");
  await page.getByRole("button", { name: "検索", exact: true }).click();
  await expect(page.getByText(/検索結果: [1-9]/)).toBeVisible({ timeout: 30_000 });
  await page.goto("/ja/quality");
  await expect(page.getByText(/22 サーバー · 43 ツール/)).toBeVisible({ timeout: 30_000 });
  if (process.env.E2E_SCREENSHOT_DIR) await page.screenshot({ path: `${process.env.E2E_SCREENSHOT_DIR}/quality-ja.png`, fullPage: true });
});


test("theme toggle: dark mode persists, axe clean, screenshot", async ({ page }) => {
  await page.goto("/en/login");
  if (process.env.E2E_SCREENSHOT_DIR) await page.screenshot({ path: `${process.env.E2E_SCREENSHOT_DIR}/login-en.png`, fullPage: true });
  await devLogin(page, "en", "theme-e2e", "analyst");
  await expect(page.getByTestId("sidebar")).toBeVisible();
  await page.locator('[data-theme-option="dark"]').click();
  await expect(page.locator("html")).toHaveAttribute("data-theme", "dark");
  await page.reload();
  await expect(page.locator("html")).toHaveAttribute("data-theme", "dark");
  await expect(page.locator("#question")).toBeVisible();
  const axeDark = await new AxeBuilder({ page }).analyze();
  expect(axeDark.violations).toEqual([]);
  if (process.env.E2E_SCREENSHOT_DIR) await page.screenshot({ path: `${process.env.E2E_SCREENSHOT_DIR}/workspace-en-dark.png`, fullPage: true });
  await page.locator('[data-theme-option="light"]').click();
  await expect(page.locator("html")).toHaveAttribute("data-theme", "light");
  const axeLight = await new AxeBuilder({ page }).analyze();
  expect(axeLight.violations).toEqual([]);
  // Cmd+K palette opens and navigates
  await page.keyboard.press("Control+k");
  await expect(page.getByPlaceholder(/Search pages and decisions/)).toBeVisible();
  await page.keyboard.press("Escape");
});

test("unauthenticated proxy and pages require sign-in", async ({ page, request }) => {
  const res = await request.get("/api/proxy/v1/decisions");
  expect(res.status()).toBe(401);
  await page.goto("/en");
  await expect(page.getByText(/Sign in to use/)).toBeVisible();
});

test("steward: polite read-only composer, no 403, role-gated quality sections hidden", async ({ page }) => {
  await devLogin(page, "en", "steward-polish", "knowledge_steward");
  // Workspace: composer disabled with a role note, never a red 403 banner.
  await expect(page.getByTestId("composer-role-note")).toBeVisible();
  await expect(page.locator("#question")).toBeDisabled();
  await expect(page.getByText("Your role cannot do this (403).")).toHaveCount(0);
  // Sidebar identity is not truncated away; DEV AUTH is a small badge.
  await expect(page.getByTestId("session-badge")).toContainText("steward-polish");
  await expect(page.getByTestId("dev-auth-badge")).toBeVisible();
  // Quality: structured/grouped views; MCP catalogue + evals hidden for steward.
  await page.goto("/en/quality");
  await expect(page.getByTestId("guardrail-events")).toBeVisible();
  await expect(page.getByTestId("tools-catalogue")).toHaveCount(0);
  await expect(page.getByTestId("eval-reports")).toHaveCount(0);
  await expect(page.getByText("Your role cannot do this (403).")).toHaveCount(0);
  // Knowledge: structured status + ontology relations, no raw JSON dump.
  await page.goto("/en/knowledge");
  await expect(page.getByTestId("kb-status")).toBeVisible();
  await expect(page.getByTestId("ontology")).toBeVisible();
  const axe = await new AxeBuilder({ page }).analyze();
  expect(axe.violations).toEqual([]);
});
