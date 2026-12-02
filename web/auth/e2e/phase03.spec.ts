import type { Page } from "@playwright/test";

import { AUTH_URL, createCustomer, expect, hooks, PASSWORD, syncFixture, test } from "../../e2e-support/harness";

async function signIn(page: Page, email: string) {
  await page.goto(`${AUTH_URL}/sign-in`);
  await page.getByLabel("Email").fill(email);
  await page.getByLabel("Password").fill(PASSWORD);
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page.getByTestId("creator-stamp-id")).toBeVisible();
}

test("account shows the search index state and the per-project Include in AI toggle", async ({ page }) => {
  const c = await createCustomer();
  await syncFixture(c.email, "story-schema11.branch", "My Bridge Novel");
  await signIn(page, c.email);
  const project = page.getByTestId("ai-project");
  await expect(project).toContainText("My Bridge Novel");
  await expect(project.getByTestId("ai-state")).toHaveText("Search index: updating");

  await hooks.runIndex();
  await page.reload();
  await expect(project.getByTestId("ai-state")).toHaveText("Search index: up to date");
  await expect(project.getByTestId("ai-include")).toBeChecked();

  // Turning it off deletes the index at once.
  await project.getByTestId("ai-include").click();
  await expect(project.getByTestId("ai-state")).toHaveText("Not included in AI");
  await page.reload();
  await expect(project.getByTestId("ai-include")).not.toBeChecked();

  // Back on: re-indexed in the background.
  await project.getByTestId("ai-include").click();
  await expect(project.getByTestId("ai-state")).toHaveText("Search index: updating");
  await hooks.runIndex();
  await page.reload();
  await expect(project.getByTestId("ai-state")).toHaveText("Search index: up to date");
});

test("no AI section without cloud projects", async ({ page }) => {
  const c = await createCustomer();
  await signIn(page, c.email);
  await expect(page.getByTestId("cloud-quota")).toBeVisible();
  await expect(page.getByTestId("ai-projects")).toHaveCount(0);
});
