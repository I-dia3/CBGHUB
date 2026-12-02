import type { Page } from "@playwright/test";

import {
  ADMIN_URL,
  AUTH_URL,
  createCustomer,
  expect,
  freshTotp,
  PASSWORD,
  STAFF,
  STAFF_PASSWORD,
  test,
} from "../../e2e-support/harness";

async function staffLogin(page: Page, email: string) {
  await page.goto(`${ADMIN_URL}/login`);
  await page.getByLabel("Email").fill(email);
  await page.getByLabel("Password").fill(STAFF_PASSWORD);
  await page.getByLabel("Authenticator code").fill(await freshTotp(email));
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page).toHaveURL(`${ADMIN_URL}/users`);
}

async function openBilling(page: Page, email: string) {
  await page.getByLabel("Search users").fill(email);
  await page.getByRole("button", { name: "Search" }).click();
  await page.getByTestId("users-table").getByRole("link").first().click();
  await page.getByRole("tab", { name: "Billing" }).click();
}

test("Billing tab shows plan facts and Stripe ids only; actions follow roles", async ({ page, browser }) => {
  const c = await createCustomer();
  // The customer subscribes through the (fake) Checkout, which posts signed webhooks.
  const customer = await browser.newPage();
  await customer.goto(`${AUTH_URL}/sign-in`);
  await customer.getByLabel("Email").fill(c.email);
  await customer.getByLabel("Password").fill(PASSWORD);
  await customer.getByRole("button", { name: "Sign in" }).click();
  await customer.getByTestId("choose-series_annual").click();
  await customer.getByRole("button", { name: "Pay (test)" }).click();
  await expect(customer).toHaveURL(/\/hub\/billing\?done=1/);
  await customer.close();

  await staffLogin(page, STAFF.billing);
  await openBilling(page, c.email);
  await expect(page.getByTestId("billing-managed")).toHaveText("Stripe billing");
  await expect(page.getByTestId("billing-subscription")).toContainText("series_annual");
  await expect(page.getByTestId("billing-events")).toContainText("customer.subscription.created");
  await expect(page.getByTestId("billing-events")).toContainText("applied");

  await staffLogin(page, STAFF.support);
  await openBilling(page, c.email);
  await expect(page.getByText("Your role can view billing status only.")).toBeVisible();
});
