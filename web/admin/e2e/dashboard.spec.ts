import type { Browser, Page } from "@playwright/test";

import {
  ADMIN_URL,
  AUTH_URL,
  createCustomer,
  customerSession,
  DesktopHarness,
  expect,
  freshTotp,
  hooks,
  PASSWORD,
  STAFF,
  STAFF_PASSWORD,
  test,
} from "../../e2e-support/harness";

const REASON = "Chargeback dispute, ticket #4242";

async function staffLogin(page: Page, email: string) {
  await page.goto(`${ADMIN_URL}/login`);
  await page.getByLabel("Email").fill(email);
  await page.getByLabel("Password").fill(STAFF_PASSWORD);
  await page.getByLabel("Authenticator code").fill(await freshTotp(email));
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page).toHaveURL(`${ADMIN_URL}/users`);
}

async function openUser(page: Page, query: string) {
  await page.goto(`${ADMIN_URL}/users`);
  await page.getByLabel("Search users").fill(query);
  await page.getByRole("button", { name: "Search" }).click();
  await page.getByTestId("users-table").getByRole("link").first().click();
  await expect(page.getByTestId("stamp-id")).toBeVisible();
}

/** Opens the confirm dialog via `button`, checks the reason gate, confirms. */
async function confirmWithReason(page: Page, button: string) {
  await page.getByRole("button", { name: button, exact: true }).click();
  const confirm = page.getByTestId("confirm-action");
  await expect(confirm).toBeDisabled();
  await page.getByLabel(/Reason/).fill("too short");
  await expect(confirm).toBeDisabled();
  await page.getByLabel(/Reason/).fill(REASON);
  await expect(confirm).toBeEnabled();
  await confirm.click();
  await expect(page.getByTestId("action-done")).toBeVisible();
  const result = page.getByTestId("audit-result").first();
  await expect(result).toContainText(REASON);
  return result;
}

async function signedInCustomer(browser: Browser, email: string) {
  const context = await browser.newContext();
  const page = await context.newPage();
  await page.goto(`${AUTH_URL}/sign-in`);
  await page.getByLabel("Email").fill(email);
  await page.getByLabel("Password").fill(PASSWORD);
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page.getByTestId("creator-stamp-id")).toBeVisible();
  return { context, page };
}

test("unauthenticated access redirects to login; bad TOTP is rejected", async ({ page }) => {
  await page.goto(`${ADMIN_URL}/users`);
  await expect(page).toHaveURL(`${ADMIN_URL}/login`);
  await page.getByLabel("Email").fill(STAFF.super);
  await page.getByLabel("Password").fill(STAFF_PASSWORD);
  await page.getByLabel("Authenticator code").fill("000000");
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page.getByTestId("login-error")).toHaveText("Invalid email, password, or authentication code.");
  await staffLogin(page, STAFF.super);
  await expect(page.getByTestId("whoami")).toContainText("super admin");
});

test("search by email and by Creator Stamp id; detail shows stamp, quota, devices", async ({ page }) => {
  const c = await createCustomer();
  const desktop = await new DesktopHarness(undefined, "Studio PC").init();
  expect((await desktop.linkVia(await customerSession(c.email))).status).toBe(200);

  await staffLogin(page, STAFF.support);
  await openUser(page, c.stampId);
  await expect(page.getByTestId("stamp-id")).toHaveText(c.stampId);
  await expect(page.getByTestId("quota")).toHaveText("3");
  await expect(page.getByTestId("seats")).toHaveText("branch: 1 of 2");
  await page.getByRole("tab", { name: "Devices" }).click();
  await expect(page.getByTestId("devices-table")).toContainText("Studio PC");

  await openUser(page, c.email.slice(0, 12));
  await expect(page.getByTestId("stamp-id")).toHaveText(c.stampId);
});

test("freeze with a reason: badge updates, audit entry shown, customer session kicked", async ({ page, browser }) => {
  const c = await createCustomer();
  const customer = await signedInCustomer(browser, c.email);

  await staffLogin(page, STAFF.support);
  await openUser(page, c.email);
  const result = await confirmWithReason(page, "Freeze");
  await expect(result).toContainText("user.freeze");
  await page.getByRole("button", { name: "Close" }).click();
  await expect(page.getByTestId("status-badge").first()).toHaveText("frozen");
  await expect(page.getByTestId("entitlement")).toContainText("frozen / staff_freeze");

  // The simultaneous customer web session ends on its very next request.
  await customer.page.reload();
  await expect(customer.page).toHaveURL(/\/auth\/sign-in/);
  await customer.context.close();

  await page.getByRole("tab", { name: "History" }).click();
  await expect(page.getByText(`user.freeze`)).toBeVisible();
});

test("lock out / reactivate are super_admin only", async ({ page }) => {
  const c = await createCustomer();
  await staffLogin(page, STAFF.support);
  await openUser(page, c.email);
  const actions = page.getByTestId("status-actions");
  await expect(actions.getByRole("button", { name: "Freeze" })).toBeVisible();
  await expect(actions.getByRole("button", { name: "Lock out" })).toHaveCount(0);

  await staffLogin(page, STAFF.super);
  await openUser(page, c.email);
  await confirmWithReason(page, "Lock out");
  await page.getByRole("button", { name: "Close" }).click();
  await expect(page.getByTestId("status-badge").first()).toHaveText("locked out");
  await confirmWithReason(page, "Reactivate");
  await page.getByRole("button", { name: "Close" }).click();
  await expect(page.getByTestId("status-badge").first()).toHaveText("active");
});

test("revoke device frees the seat and a replacement machine activates", async ({ page }) => {
  const c = await createCustomer();
  const session = await customerSession(c.email);
  const lost = await new DesktopHarness(undefined, "Lost laptop").init();
  const other = await new DesktopHarness(undefined, "Desk PC").init();
  expect((await lost.linkVia(session)).status).toBe(200);
  expect((await other.linkVia(session)).status).toBe(200);
  const replacement = await new DesktopHarness(undefined, "New laptop").init();
  expect((await session.call("POST", "/api/v1/device/authorize", {
    app_id: "branch", redirect_uri: "branch://auth-callback", code_challenge: replacement.challenge,
    code_challenge_method: "S256", device_id_hash: replacement.deviceIdHash, device_name: "New laptop",
    platform: "windows", state: replacement.state,
  })).status).toBe(409);

  await staffLogin(page, STAFF.support);
  await openUser(page, c.email);
  await page.getByRole("tab", { name: "Devices" }).click();
  await page.getByRole("row", { name: /Lost laptop/ }).getByRole("button", { name: "Revoke" }).click();
  await page.getByLabel(/Reason/).fill(REASON);
  await page.getByTestId("confirm-action").click();
  await expect(page.getByTestId("audit-result")).toContainText("device.revoke");
  await page.getByRole("button", { name: "Close" }).click();
  await expect(page.getByRole("row", { name: /Lost laptop/ }).getByTestId("status-badge")).toHaveText("revoked");

  // The revoked machine is denied on its next refresh (signed notice)...
  const denied = await lost.refresh();
  expect(denied.status).toBe(403);
  expect(denied.json.code).toBe("device_revoked");
  expect((await hooks.verifyLease(denied.json.notice, lost.deviceIdHash)).status).toBe("expired");
  // ...and the freed seat goes to the replacement.
  expect((await replacement.linkVia(session)).status).toBe(200);
  expect((await hooks.verifyLease(replacement.lease, replacement.deviceIdHash)).status).toBe("valid");
});

test("entitlement edits by permitted roles only", async ({ page }) => {
  const c = await createCustomer();

  await staffLogin(page, STAFF.billing);
  await openUser(page, c.email);
  await page.getByRole("tab", { name: "Entitlements" }).click();
  const form = page.getByTestId("entitlements-form");
  await expect(form.getByLabel("Device seat limit (per app)")).toBeDisabled();
  await form.getByLabel("Subscription status").selectOption("comped");
  await form.getByLabel("Cloud story quota (stories)").fill("10");
  const result = await confirmWithReason(page, "Review & save");
  await expect(page.getByTestId("audit-result")).toHaveCount(2); // one row per category
  await expect(result).toBeVisible();
  await page.getByRole("button", { name: "Close" }).click();
  await page.getByRole("tab", { name: "Overview" }).click();
  await expect(page.getByTestId("quota")).toHaveText("10");

  await staffLogin(page, STAFF.support);
  await openUser(page, c.email);
  await page.getByRole("tab", { name: "Entitlements" }).click();
  await expect(form.getByLabel("Subscription status")).toBeDisabled();
  await expect(form.getByLabel("Cloud story quota (stories)")).toBeDisabled();
  await form.getByLabel("Device seat limit (per app)").fill("4");
  await confirmWithReason(page, "Review & save");
  await page.getByRole("button", { name: "Close" }).click();
  await page.getByRole("tab", { name: "Overview" }).click();
  await expect(page.getByTestId("seats")).toHaveText("0 of 4 in use");
});

test("role-based UI visibility for billing and support", async ({ page }) => {
  const c = await createCustomer();
  const d = await new DesktopHarness().init();
  expect((await d.linkVia(await customerSession(c.email))).status).toBe(200);

  await staffLogin(page, STAFF.billing);
  await openUser(page, c.email);
  await expect(page.getByTestId("status-actions").getByRole("button")).toHaveCount(0);
  await page.getByRole("tab", { name: "Devices" }).click();
  await expect(page.getByRole("button", { name: "Revoke" })).toHaveCount(0);
  await page.getByRole("link", { name: "Audit log" }).click();
  await expect(page.getByTestId("verify-chain")).toHaveCount(0);
  await expect(page.getByText("Your role shows only entries you created.")).toBeVisible();

  await staffLogin(page, STAFF.support);
  await openUser(page, c.email);
  await page.getByRole("tab", { name: "Devices" }).click();
  await expect(page.getByRole("button", { name: "Revoke" })).toBeVisible();
});

test("audit log filters and chain verification", async ({ page }) => {
  const c = await createCustomer();
  await staffLogin(page, STAFF.super);
  await openUser(page, c.email);
  await confirmWithReason(page, "Pause");
  await page.getByRole("button", { name: "Close" }).click();
  await confirmWithReason(page, "Unlock");
  await page.getByRole("button", { name: "Close" }).click();

  await page.getByRole("link", { name: "Audit log" }).click();
  await page.getByLabel("Action").fill("user.pause");
  await page.getByRole("button", { name: "Filter" }).click();
  const list = page.getByTestId("audit-list");
  await expect(list.locator("details")).toHaveCount(1);
  await expect(list).toContainText("user.pause");
  await list.locator("summary").first().click();
  await expect(list.locator("table.diff")).toContainText("paused");

  await page.getByLabel("Action").fill("");
  await page.getByLabel("Category").selectOption("auth");
  await page.getByRole("button", { name: "Filter" }).click();
  await expect(list.locator("details[data-action='staff.login']").first()).toBeVisible();
  await expect(list.locator("details[data-action='user.pause']")).toHaveCount(0);

  await page.getByTestId("verify-chain").click();
  await expect(page.getByTestId("chain-result")).toContainText("Chain intact");
});

test("a customer session cookie cannot open the admin app", async ({ browser }) => {
  const c = await createCustomer();
  const customer = await signedInCustomer(browser, c.email);
  const cookies = await customer.context.cookies(`${ADMIN_URL}/`);
  expect(cookies.map((x) => x.name)).toContain("cbg_at"); // the browser does send them...
  await customer.page.goto(`${ADMIN_URL}/users`);
  await expect(customer.page).toHaveURL(`${ADMIN_URL}/login`); // ...and the admin realm ignores them
  const api = await customer.page.evaluate(async () => (await fetch("/admin/v1/users")).status);
  expect(api).toBe(401);
  await customer.context.close();
});
