import type { Page } from "@playwright/test";

import {
  AUTH_URL,
  createCustomer,
  customerSession,
  expect,
  hooks,
  PASSWORD,
  syncFixture,
  test,
} from "../../e2e-support/harness";

async function signIn(page: Page, email: string) {
  await page.goto(`${AUTH_URL}/sign-in`);
  await page.getByLabel("Email").fill(email);
  await page.getByLabel("Password").fill(PASSWORD);
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page.getByTestId("creator-stamp-id")).toBeVisible();
}

test("Background reviews toggle (only with Include in AI) and the waiting count", async ({ page }) => {
  const c = await createCustomer();
  const { project_id } = await syncFixture(c.email, "story-schema11.branch", "My Bridge Novel");
  await hooks.runIndex();
  await signIn(page, c.email);
  const project = page.getByTestId("ai-project");
  const background = project.getByTestId("ai-background");
  await expect(background).not.toBeChecked(); // opt-in: off by default (D4-1)
  await background.click();
  await expect(background).toBeChecked();
  await page.reload();
  await expect(project.getByTestId("ai-background")).toBeChecked();

  // A background review leaves results waiting for the next session.
  const s = await customerSession(c.email);
  const r = await s.call("POST", "/api/v1/ai/audits", { project_id, lenses: ["gap"] });
  expect(r.status, JSON.stringify(r.json)).toBe(202);
  await hooks.runAudits();
  await page.reload();
  await expect(project.getByTestId("ai-pending")).toHaveText("1 waiting for your next session");

  // Without Include in AI there is no background option.
  await project.getByTestId("ai-include").click();
  await expect(project.getByTestId("ai-state")).toHaveText("Not included in AI");
  await expect(project.getByTestId("ai-background")).toHaveCount(0);
});
