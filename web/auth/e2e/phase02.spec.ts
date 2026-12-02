import type { Page } from "@playwright/test";

import { AUTH_URL, createCustomer, expect, PASSWORD, syncFixture, test } from "../../e2e-support/harness";

async function signIn(page: Page, email: string) {
  await page.goto(`${AUTH_URL}/sign-in`);
  await page.getByLabel("Email").fill(email);
  await page.getByLabel("Password").fill(PASSWORD);
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page.getByTestId("creator-stamp-id")).toBeVisible();
}

test("account shows cloud story usage and the signing-key history", async ({ page }) => {
  const c = await createCustomer();
  await syncFixture(c.email, "universe-v2.branch"); // a universe counts its 2 stories
  await signIn(page, c.email);
  await expect(page.getByTestId("cloud-quota")).toContainText("Cloud stories: 2 of 3");
  const keys = page.getByTestId("stamp-keys");
  await expect(keys.locator("li")).toHaveCount(1);
  await expect(keys).toContainText("Key 1");
  await expect(keys).toContainText("active");
});

test("rotating the signing key requires the password and keeps history", async ({ page }) => {
  const c = await createCustomer();
  await signIn(page, c.email);
  await page.getByTestId("rotate-start").click();
  await page.getByLabel("Confirm your password").fill("not my password");
  await page.getByRole("button", { name: "Rotate key" }).click();
  await expect(page.getByTestId("rotate-result")).toContainText("That password is not correct.");
  await page.getByLabel("Confirm your password").fill(PASSWORD);
  await page.getByRole("button", { name: "Rotate key" }).click();
  await expect(page.getByTestId("rotate-result")).toContainText("You now sign with key 2");
  const items = page.getByTestId("stamp-keys").locator("li");
  await expect(items).toHaveCount(2);
  await expect(items.nth(0)).toContainText("retired");
  await expect(items.nth(1)).toContainText("active");
  // The permanent stamp id is unchanged.
  await expect(page.getByTestId("creator-stamp-id")).toHaveText(c.stampId);
});
