import {
  AUTH_URL,
  captureDeepLinks,
  createCustomer,
  customerSession,
  DesktopHarness,
  expect,
  hooks,
  PASSWORD,
  staffSetStatus,
  test,
  uniqueEmail,
} from "../../e2e-support/harness";
import type { Page } from "@playwright/test";

async function signIn(page: Page, email: string, password = PASSWORD) {
  await page.goto(`${AUTH_URL}/sign-in`);
  await page.getByLabel("Email").fill(email);
  await page.getByLabel("Password").fill(password);
  await page.getByRole("button", { name: "Sign in" }).click();
}

/** Sign in and wait until the session is established (cookies set) before navigating on. */
async function signInOk(page: Page, email: string) {
  await signIn(page, email);
  await expect(page).toHaveURL(/\/hub/);
}

test("sign up lands signed in with a Creator Stamp", async ({ page }) => {
  await page.goto(`${AUTH_URL}/sign-up`);
  await page.getByLabel("Name").fill("Ada Writer");
  await page.getByLabel("Email").fill(uniqueEmail("signup"));
  await page.getByLabel("Password").fill(PASSWORD);
  await page.getByRole("button", { name: "Create account" }).click();
  await expect(page).toHaveURL(/\/hub/);
  await expect(page.getByRole("heading", { name: "Welcome, Ada Writer" })).toBeVisible();
  await expect(page.getByTestId("creator-stamp-id")).toHaveText(/^CBG(-[0-9A-HJKMNP-TV-Z]{4}){4}$/);
  await expect(page.getByTestId("account-status")).toHaveAttribute("data-code", "ok");
});

test("session cookies are HttpOnly; only the CSRF token is readable from JS", async ({ page }) => {
  const { email } = await createCustomer();
  await signIn(page, email);
  await expect(page).toHaveURL(/\/hub/);
  const visible = await page.evaluate(() => document.cookie);
  expect(visible).toContain("cbg_csrf=");
  expect(visible).not.toContain("cbg_at=");
  expect(visible).not.toContain("cbg_rt=");
});

test("sign in and sign out", async ({ page }) => {
  const { email, stampId } = await createCustomer();
  await signIn(page, email);
  await expect(page.getByTestId("creator-stamp-id")).toHaveText(stampId);
  await page.getByRole("button", { name: "Sign out" }).click();
  await expect(page).toHaveURL(/\/auth\/sign-in/);
  await page.goto(`${AUTH_URL}/account`);
  await expect(page).toHaveURL(/\/auth\/sign-in/);
});

test("wrong password and throttle messaging", async ({ page }) => {
  const { email } = await createCustomer();
  await signIn(page, email, "definitely wrong");
  await expect(page.getByTestId("signin-error")).toHaveText("Email or password is incorrect.");
  for (let i = 0; i < 4; i++) {
    await page.getByRole("button", { name: "Sign in" }).click();
    await expect(page.getByRole("button", { name: "Sign in" })).toBeEnabled();
  }
  await page.getByLabel("Password").fill(PASSWORD); // even the right password is throttled now
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page.getByTestId("signin-error")).toContainText("Too many sign-in attempts");
});

test("a frozen user sees the status page with reason and support contact", async ({ page }) => {
  const { email, id } = await createCustomer();
  await staffSetStatus(id, "freeze");
  await signIn(page, email);
  const status = page.getByTestId("account-status");
  await expect(status).toHaveAttribute("data-code", "frozen");
  await expect(page.getByTestId("denial")).toContainText("Reference: frozen / staff_freeze");
  await expect(page.getByTestId("denial")).toContainText("support@createbegreat.com");
});

test("a locked-out user cannot sign in", async ({ page }) => {
  const { email, id } = await createCustomer();
  await staffSetStatus(id, "lockout");
  await signIn(page, email);
  await expect(page.getByTestId("signin-error")).toContainText("locked");
});

test("device-link: deep link carries code+state, harness activates, lease verifies", async ({ page }) => {
  const lastDeepLink = await captureDeepLinks(page);
  const { email } = await createCustomer();
  const desktop = await new DesktopHarness().init();

  // Desktop opens the system browser while signed out -> sign in -> back to the link page.
  await page.goto(desktop.linkUrl());
  await expect(page.getByRole("heading", { name: "Sign in to link this computer" })).toBeVisible();
  await page.getByRole("link", { name: "Sign in" }).click();
  await page.getByLabel("Email").fill(email);
  await page.getByLabel("Password").fill(PASSWORD);
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page.getByRole("heading", { name: "Link this computer" })).toBeVisible();

  await page.getByTestId("link-device").click();
  await expect(page.getByTestId("device-link-done")).toBeVisible();
  const deepLink = await lastDeepLink();
  expect(deepLink).toMatch(/^branch:\/\/auth-callback\?code=[A-Za-z0-9_-]+&state=/);

  const activated = await desktop.complete(deepLink!);
  expect(activated.status).toBe(200);
  expect(activated.json.lease_key_id).toBeTruthy();
  const verdict = await hooks.verifyLease(desktop.lease, desktop.deviceIdHash);
  expect(verdict.status).toBe("valid");

  // The same code can't be replayed.
  expect((await desktop.complete(deepLink!)).status).toBe(400);
  await page.goto(`${AUTH_URL}/account`);
  await expect(page.getByTestId("devices")).toContainText("Ada's laptop");
});

test("device-link: seat limit reached page", async ({ page }) => {
  const { email } = await createCustomer();
  const session = await customerSession(email);
  for (const name of ["Studio PC", "Travel laptop"]) {
    const d = await new DesktopHarness(undefined, name).init();
    expect((await d.linkVia(session)).status).toBe(200);
  }
  await signInOk(page, email);
  const third = await new DesktopHarness(undefined, "Third machine").init();
  await page.goto(third.linkUrl());
  await page.getByTestId("link-device").click();
  const alert = page.getByTestId("seat-limit");
  await expect(alert).toContainText("All of your device seats are in use");
  await expect(alert).toContainText("Studio PC");
  await expect(alert).toContainText("Travel laptop");
  await expect(alert).toContainText("support@createbegreat.com");
});

test("device-link: a non-allow-listed redirect_uri is refused", async ({ page }) => {
  const lastDeepLink = await captureDeepLinks(page);
  const { email } = await createCustomer();
  await signInOk(page, email);
  const desktop = await new DesktopHarness().init();
  await page.goto(desktop.linkUrl({ redirect_uri: "https://evil.example/callback" }));
  await page.getByTestId("link-device").click();
  await expect(page.getByTestId("device-link-refused")).toBeVisible();
  expect(await lastDeepLink()).toBeNull();
});

test("device-link: unverified email must be confirmed first", async ({ page }) => {
  const { email } = await createCustomer({ verified: false });
  await signInOk(page, email);
  const desktop = await new DesktopHarness().init();
  await page.goto(desktop.linkUrl());
  await page.getByTestId("link-device").click();
  await expect(page.getByTestId("email-unverified")).toBeVisible();
});

test("email verification and password reset links", async ({ page }) => {
  const { email } = await createCustomer({ verified: false });
  const verify = (await hooks.outbox(email)).find((m) => m.kind === "verify_email")!;
  await page.goto(`${AUTH_URL}/verify-email#token=${verify.token}`);
  await expect(page.getByTestId("email-verified")).toBeVisible();
  await expect(page).not.toHaveURL(/token=/); // token scrubbed from the address bar

  await page.goto(`${AUTH_URL}/forgot-password`);
  await page.getByLabel("Email").fill(email);
  await page.getByRole("button", { name: "Send reset link" }).click();
  await expect(page.getByText("we've emailed a reset link")).toBeVisible();
  const reset = (await hooks.outbox(email)).find((m) => m.kind === "reset_password")!;
  await page.goto(`${AUTH_URL}/reset-password#token=${reset.token}`);
  await page.getByLabel("New password").fill("a whole new password");
  await page.getByRole("button", { name: "Update password" }).click();
  await expect(page.getByText("Password updated")).toBeVisible();
  await signIn(page, email, "a whole new password");
  await expect(page).toHaveURL(/\/hub/);
});

// --- Branch Phase 12 (D2): allow-listed sign-in return URLs ------------------------------------
// The test stack allows http://branch.cbg.localhost:8088 (CBG_ALLOWED_ORIGINS). nginx has no Branch
// site, so the browser's request for it is answered by a stub page; the URL proves where we landed.

const BRANCH_URL = `http://branch.cbg.localhost:8088`;

async function stubBranch(page: Page) {
  await page.route(`${BRANCH_URL}/**`, (route) =>
    route.fulfill({ status: 200, contentType: "text/html", body: "<h1>Branch</h1>" }),
  );
}

/** Count (and answer) any request to an origin that must never be visited. */
async function trapOrigin(page: Page, origin: string): Promise<() => number> {
  let hits = 0;
  await page.route(`${origin}/**`, (route) => {
    hits += 1;
    return route.fulfill({ status: 200, contentType: "text/html", body: "<h1>Trap</h1>" });
  });
  return () => hits;
}

test("sign in returns to an allow-listed app origin (Branch)", async ({ page }) => {
  await stubBranch(page);
  const { email } = await createCustomer();
  const next = encodeURIComponent(`${BRANCH_URL}/?from=gateway#shelf`);
  await page.goto(`${AUTH_URL}/sign-in?next=${next}`);
  await page.getByLabel("Email").fill(email);
  await page.getByLabel("Password").fill(PASSWORD);
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page).toHaveURL(`${BRANCH_URL}/?from=gateway#shelf`);
  await expect(page.getByRole("heading", { name: "Branch" })).toBeVisible();
});

test("sign up returns to Branch, and the sign-in link keeps the return URL", async ({ page }) => {
  await stubBranch(page);
  const next = encodeURIComponent(`${BRANCH_URL}/`);
  await page.goto(`${AUTH_URL}/sign-up?next=${next}`);
  await expect(page.getByRole("link", { name: "Already have an account? Sign in" })).toHaveAttribute(
    "href",
    `/auth/sign-in?next=${next}`,
  );
  await page.getByLabel("Name").fill("Branch Writer");
  await page.getByLabel("Email").fill(uniqueEmail("signup-branch"));
  await page.getByLabel("Password").fill(PASSWORD);
  await page.getByRole("button", { name: "Create account" }).click();
  await expect(page).toHaveURL(`${BRANCH_URL}/`);
});

for (const [label, target] of [
  ["an unlisted origin", "https://evil.example/steal"],
  ["a look-alike host", `${BRANCH_URL.replace(":8088", "")}.evil.example/`],
  ["user-info in the URL", "http://branch.cbg.localhost:8088@evil.example/"],
  ["a scheme-relative URL", "//evil.example/"],
  ["a backslash path", "/\evil.example"],
] as const) {
  test(`sign in refuses ${label} and lands on the Hub`, async ({ page }) => {
    const visits = await trapOrigin(page, "https://evil.example");
    const visitsHttp = await trapOrigin(page, "http://evil.example");
    const visitsLookalike = await trapOrigin(page, "http://branch.cbg.localhost.evil.example");
    const { email } = await createCustomer();
    await page.goto(`${AUTH_URL}/sign-in?next=${encodeURIComponent(target)}`);
    await page.getByLabel("Email").fill(email);
    await page.getByLabel("Password").fill(PASSWORD);
    await page.getByRole("button", { name: "Sign in" }).click();
    await expect(page).toHaveURL(/cbg\.localhost:8088\/hub/);
    expect(visits() + visitsHttp() + visitsLookalike()).toBe(0);
  });
}
