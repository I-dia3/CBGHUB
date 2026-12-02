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

const SECRET_LINE = "The lighthouse keeper sang in the dark 5521.";
const SECRET_PROMPT = "A lighthouse in a storm, secret prompt 7734.";

async function staffLogin(page: Page, email: string) {
  await page.goto(`${ADMIN_URL}/login`);
  await page.getByLabel("Email").fill(email);
  await page.getByLabel("Password").fill(STAFF_PASSWORD);
  await page.getByLabel("Authenticator code").fill(await freshTotp(email));
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page).toHaveURL(`${ADMIN_URL}/users`);
}

test("AI tab shows speech, image and background-review counts only", async ({ page }) => {
  const c = await createCustomer();
  const { project_id } = await syncFixture(c.email, "story-schema11.branch");
  await hooks.runIndex();
  const s = await customerSession(c.email);
  const speech = await s.call("POST", "/api/v1/audio/speech", { model: "cbg-voice", input: SECRET_LINE, voice: "af_heart" });
  expect(speech.status).toBe(200);
  const image = await s.call("POST", "/api/v1/images/generations", { model: "cbg-image", prompt: SECRET_PROMPT });
  expect(image.status, JSON.stringify(image.json)).toBe(200);
  expect((await s.call("POST", "/api/v1/ai/audits", { project_id, lenses: ["gap"] })).status).toBe(202);
  await hooks.runAudits();

  for (const role of [STAFF.support, STAFF.billing]) {
    await staffLogin(page, role);
    await page.getByLabel("Search users").fill(c.email);
    await page.getByRole("button", { name: "Search" }).click();
    await page.getByTestId("users-table").getByRole("link").first().click();
    await page.getByRole("tab", { name: "AI" }).click();
    await expect(page.getByTestId("ai-characters").first()).toHaveText(String(SECRET_LINE.length));
    await expect(page.getByTestId("ai-images").first()).toHaveText("1");
    await expect(page.getByTestId("ai-background-jobs")).toHaveText("done 1");
    await expect(page.getByTestId("ai-background-results")).toHaveText("pending 1");
    const html = await page.content();
    expect(html).not.toContain(SECRET_LINE);
    expect(html).not.toContain(SECRET_PROMPT);
    expect(html).not.toContain("The bridge held");
  }
});
