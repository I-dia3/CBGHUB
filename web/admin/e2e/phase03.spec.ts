import type { Page } from "@playwright/test";

import {
  ADMIN_URL,
  createCustomer,
  customerSession,
  expect,
  freshTotp,
  hooks,
  STAFF,
  STAFF_PASSWORD,
  syncFixture,
  test,
} from "../../e2e-support/harness";

const SECRET_TITLE = "Secret Working Title 9902";
const SECRET_QUERY = "where did Mara hide the lantern 6631";

async function staffLogin(page: Page, email: string) {
  await page.goto(`${ADMIN_URL}/login`);
  await page.getByLabel("Email").fill(email);
  await page.getByLabel("Password").fill(STAFF_PASSWORD);
  await page.getByLabel("Authenticator code").fill(await freshTotp(email));
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page).toHaveURL(`${ADMIN_URL}/users`);
}

async function openAiTab(page: Page, email: string) {
  await page.getByLabel("Search users").fill(email);
  await page.getByRole("button", { name: "Search" }).click();
  await page.getByTestId("users-table").getByRole("link").first().click();
  await page.getByRole("tab", { name: "AI" }).click();
}

test("AI tab shows usage counts and index status only, never content", async ({ page }) => {
  const c = await createCustomer();
  const { project_id } = await syncFixture(c.email, "story-schema11.branch", SECRET_TITLE);
  await hooks.runIndex();
  const s = await customerSession(c.email);
  for (let i = 0; i < 2; i++) {
    const r = await s.call("POST", "/api/v1/ai/retrieve", { project_id, query: SECRET_QUERY });
    expect(r.status, JSON.stringify(r.json)).toBe(200);
  }
  const assist = await s.call("POST", "/api/v1/ai/assist", { feature: "ask", intent: "ask", project_id });
  expect(assist.status, JSON.stringify(assist.json)).toBe(200);

  for (const role of [STAFF.support, STAFF.billing]) {
    await staffLogin(page, role);
    await openAiTab(page, c.email);
    await expect(page.getByTestId("ai-requests").first()).toHaveText("3");
    await expect(page.getByTestId("ai-index-state")).toHaveText("Up to date");
    const html = await page.content();
    expect(html).not.toContain(SECRET_TITLE);
    expect(html).not.toContain(SECRET_QUERY);
    expect(html).not.toContain("The bridge held");
    expect(html).not.toContain("manuscript/");
  }
});

test("AI tab for a writer with no AI activity", async ({ page }) => {
  const c = await createCustomer();
  await staffLogin(page, STAFF.support);
  await openAiTab(page, c.email);
  await expect(page.getByTestId("ai-usage-empty")).toBeVisible();
});
