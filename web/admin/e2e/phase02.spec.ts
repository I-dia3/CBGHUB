import type { Page } from "@playwright/test";

import {
  ADMIN_URL,
  createCustomer,
  expect,
  freshTotp,
  STAFF,
  STAFF_PASSWORD,
  syncFixture,
  test,
} from "../../e2e-support/harness";

const REASON = "Customer reported a stolen laptop, ticket #881";
const SECRET_TITLE = "Secret Working Title 4471";

async function staffLogin(page: Page, email: string) {
  await page.goto(`${ADMIN_URL}/login`);
  await page.getByLabel("Email").fill(email);
  await page.getByLabel("Password").fill(STAFF_PASSWORD);
  await page.getByLabel("Authenticator code").fill(await freshTotp(email));
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page).toHaveURL(`${ADMIN_URL}/users`);
}

async function openVaultTab(page: Page, email: string) {
  await page.getByLabel("Search users").fill(email);
  await page.getByRole("button", { name: "Search" }).click();
  await page.getByTestId("users-table").getByRole("link").first().click();
  await page.getByRole("tab", { name: "Vault & stamp" }).click();
}

test("vault summary shows counts and sizes only, never titles or paths", async ({ page }) => {
  const c = await createCustomer();
  await syncFixture(c.email, "universe-v2.branch", SECRET_TITLE);
  await staffLogin(page, STAFF.support);
  await openVaultTab(page, c.email);
  await expect(page.getByTestId("vault-projects")).toHaveText("1");
  await expect(page.getByTestId("vault-stories")).toHaveText("2 of 3");
  const html = await page.content();
  expect(html).not.toContain(SECRET_TITLE);
  expect(html).not.toContain("manuscript/");
  expect(html).not.toContain("Fixture Universe Story");
});

test("signing-key actions follow roles; compromise issues a new key and is audited", async ({ page }) => {
  const c = await createCustomer();
  // billing: neither action
  await staffLogin(page, STAFF.billing);
  await openVaultTab(page, c.email);
  await expect(page.getByText("Your role can't change signing keys.")).toBeVisible();
  await expect(page.getByRole("button", { name: "Mark compromised" })).toHaveCount(0);
  // support: rotate only
  await staffLogin(page, STAFF.support);
  await openVaultTab(page, c.email);
  await expect(page.getByRole("button", { name: "Mark compromised" })).toHaveCount(0);
  await page.getByRole("button", { name: "Rotate signing key" }).click();
  await page.getByLabel(/Reason/).fill(REASON);
  await page.getByTestId("confirm-action").click();
  await expect(page.getByTestId("audit-result")).toContainText("stamp.rotate");
  await page.getByRole("button", { name: "Close" }).click();
  const rows = page.getByTestId("stamp-keys").locator("tbody tr");
  await expect(rows).toHaveCount(2);
  await expect(rows.nth(0).getByTestId("status-badge")).toHaveText("retired");
  // super_admin: mark the active key (#2) compromised -> #3 issued
  await staffLogin(page, STAFF.super);
  await openVaultTab(page, c.email);
  await rows.nth(1).getByRole("button", { name: "Mark compromised" }).click();
  const confirm = page.getByTestId("confirm-action");
  await expect(confirm).toBeDisabled();
  await page.getByLabel(/Reason/).fill(REASON);
  await confirm.click();
  await expect(page.getByTestId("audit-result")).toContainText("stamp.key_compromise");
  await page.getByRole("button", { name: "Close" }).click();
  await expect(rows).toHaveCount(3);
  await expect(rows.nth(1).getByTestId("status-badge")).toHaveText("compromised");
  await expect(rows.nth(2).getByTestId("status-badge")).toHaveText("active");
});
