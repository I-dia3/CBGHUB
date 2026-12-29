import type { Page } from "@playwright/test";

import {
  AUTH_URL,
  createCustomer,
  customerSession,
  DesktopHarness,
  expect,
  PASSWORD,
  PORT,
  test,
} from "../../e2e-support/harness";

const SITE = `http://cbg.localhost:${PORT}`;

async function signIn(page: Page, email: string) {
  await page.goto(`${AUTH_URL}/sign-in`);
  await page.getByLabel("Email").fill(email);
  await page.getByLabel("Password").fill(PASSWORD);
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page).toHaveURL(/\/hub/);
  await expect(page.getByTestId("creator-stamp-id")).toBeVisible();
}

test.describe("landing page without JavaScript", () => {
  test.use({ javaScriptEnabled: false });

  test("renders, has a strict CSP, links to sign-up and legal pages, and loads nothing third-party", async ({ page }) => {
    const hosts = new Set<string>();
    page.on("request", (r) => hosts.add(new URL(r.url()).host));
    const res = await page.goto(`${SITE}/`);
    expect(res?.status()).toBe(200);
    const csp = res?.headers()["content-security-policy"] ?? "";
    expect(csp).toContain("default-src 'none'");
    expect(csp).not.toContain("unsafe-inline");
    await expect(page.getByRole("heading", { level: 1 })).toHaveText("Write your story. Keep it yours.");
    await expect(page.getByRole("heading", { name: "Never used to train AI" })).toBeVisible();
    await expect(page.locator("#plans")).toContainText("Writer");
    await expect(page.locator("#plans")).toContainText("Series");
    await expect(page.locator("main").getByRole("link", { name: /Start free/ })).toHaveAttribute("href", "/auth/sign-up");
    expect(await page.locator("script").count()).toBe(0);
    for (const [link, heading] of [
      ["IP Charter", "The CreateBeGreat IP Charter"],
      ["Privacy", "Privacy"],
      ["Terms", "Terms of service"],
      ["Data processors", "Data processors"],
    ] as const) {
      await page.goto(`${SITE}/`);
      await page.locator("footer").getByRole("link", { name: link }).click();
      await expect(page.getByRole("heading", { level: 1 })).toHaveText(heading);
    }
    expect([...hosts].every((h) => h === `cbg.localhost:${PORT}`)).toBe(true);
    expect((await page.goto(`${SITE}/robots.txt`))?.status()).toBe(200);
  });
});

test("the Hub shows the app launcher and the account, and /auth/account redirects there", async ({ page }) => {
  const c = await createCustomer();
  await signIn(page, c.email);
  const branch = page.getByTestId("app-branch");
  await expect(branch).toContainText("Branch");
  await expect(branch.getByTestId("app-open")).toHaveAttribute("href", "https://branch.createbegreat.com");
  await expect(page.getByTestId("plan-state")).toContainText("Free trial");
  await page.goto(`${AUTH_URL}/account`);
  await expect(page).toHaveURL(/\/hub$/);
});

test("device unlink needs the password and explains the offline lease", async ({ page }) => {
  const c = await createCustomer();
  const s = await customerSession(c.email);
  const laptop = await new DesktopHarness(undefined, "Old laptop").init();
  expect((await laptop.linkVia(s)).status).toBe(200);
  await signIn(page, c.email);
  await page.goto(`http://cbg.localhost:${PORT}/hub/devices`);
  await expect(page.getByTestId("offline-note")).toContainText("at most 14 days");
  await expect(page.getByTestId("branch-update")).toHaveAttribute("href", "branch://update");
  await expect(page.getByTestId("branch-download")).toHaveAttribute("href", "https://branch.createbegreat.com/desktop/");
  await page.getByTestId("unlink-start").click();
  await page.getByLabel(/Confirm your password/).fill("not my password");
  await page.getByRole("button", { name: "Unlink device" }).click();
  await expect(page.getByTestId("unlink-result")).toContainText("That password is not correct.");
  await page.getByLabel(/Confirm your password/).fill(PASSWORD);
  await page.getByRole("button", { name: "Unlink device" }).click();
  await expect(page.getByTestId("unlink-result")).toContainText("You can remove 1 more this month.");
  await expect(page.getByTestId("devices")).toContainText("revoked");
  const refreshed = await laptop.refresh();
  expect(refreshed.status).toBe(403);
  expect(refreshed.json.code).toBe("device_revoked");
});

test("billing: choose a plan, pay in (fake) Checkout, then cancel in the Portal", async ({ page }) => {
  const c = await createCustomer();
  await signIn(page, c.email);
  const billing = page.getByTestId("billing");
  await expect(billing.getByTestId("billing-state")).toContainText("Choose a plan");
  await billing.getByTestId("choose-writer_monthly").click();
  await expect(page.getByRole("heading", { name: "Fake Stripe Checkout" })).toBeVisible();
  await page.getByRole("button", { name: "Pay (test)" }).click();
  await expect(page).toHaveURL(/\/hub\/billing\?done=1/);
  await expect(page.getByText("Thank you! Your plan is being activated.")).toBeVisible();
  await expect(billing.getByTestId("billing-state")).toContainText("Writer · monthly — renews on");
  await expect(page.getByTestId("plan-state")).toContainText("Active subscription");
  await billing.getByTestId("manage-billing").click();
  await expect(page.getByRole("heading", { name: "Fake Stripe Customer Portal" })).toBeVisible();
  await page.getByRole("button", { name: "Cancel plan (test)" }).click();
  await expect(page).toHaveURL(/\/hub\/billing/);
  await expect(billing.getByTestId("billing-state")).toContainText("ends on");
  await expect(page.getByTestId("plan-state")).toContainText("Active subscription"); // until the period ends
});
