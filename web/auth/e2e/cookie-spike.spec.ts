// Spike (approved): Chromium cookie behaviour on *.cbg.localhost over plain
// http, offline. Proves the dev/test domain works without hosts-file entries:
//  - customer cookies: Secure + Domain=.cbg.localhost + SameSite=Lax are stored
//    from api.* and sent from the gateway origin and to admin.* (same site);
//  - staff cookie: __Host- prefixed, host-only to admin.*.
import { ADMIN_URL, AUTH_URL, DOMAIN, expect, freshTotp, PASSWORD, STAFF, STAFF_PASSWORD, test, uniqueEmail } from "../../e2e-support/harness";

test("customer domain cookies and host-only staff cookie work on *.cbg.localhost", async ({ page, context }) => {
  await page.goto(`${AUTH_URL}/sign-up`);
  const email = uniqueEmail("spike");
  const status = await page.evaluate(
    async ([api, email, password]) => {
      const r = await fetch(`${api}/api/v1/auth/register`, {
        method: "POST",
        credentials: "include",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ email, password, display_name: "Spike" }),
      });
      const me = await fetch(`${api}/api/v1/me`, { credentials: "include" });
      return [r.status, me.status];
    },
    [`http://api.${DOMAIN}:8088`, email, PASSWORD] as const,
  );
  expect(status).toEqual([201, 200]);

  const cookies = await context.cookies();
  const at = cookies.find((c) => c.name === "cbg_at")!;
  expect(at.domain).toBe(`.${DOMAIN}`);
  expect(at.secure).toBe(true);
  expect(at.httpOnly).toBe(true);
  expect(at.sameSite).toBe("Lax");

  // Staff: __Host- cookie must be stored host-only for admin.*
  await page.goto(`${ADMIN_URL}/login`);
  const code = await freshTotp(STAFF.super);
  const login = await page.evaluate(
    async ([email, password, totp_code]) =>
      (
        await fetch("/admin/v1/auth/login", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ email, password, totp_code }),
        })
      ).status,
    [STAFF.super, STAFF_PASSWORD, code] as const,
  );
  expect(login).toBe(200);
  const staff = (await context.cookies()).find((c) => c.name === "__Host-cbg_staff")!;
  expect(staff.domain).toBe(`admin.${DOMAIN}`);
  expect(staff.secure && staff.httpOnly).toBe(true);
  expect(staff.sameSite).toBe("Strict");
  // Not sent to the customer API host.
  const sentToApi = (await context.cookies(`http://api.${DOMAIN}:8088/api/v1/me`)).map((c) => c.name);
  expect(sentToApi).not.toContain("__Host-cbg_staff");
  expect(sentToApi).toContain("cbg_at");
});
