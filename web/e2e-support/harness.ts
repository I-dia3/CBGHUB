// E2E harness: talks to the Compose test stack from Node.
//
// Node can't resolve *.localhost on every OS (Chromium resolves it
// internally), so Node-side calls go to 127.0.0.1:<port> with an explicit
// Host header. The browser always uses the real hostnames.
import { createHash, createHmac, randomBytes } from "node:crypto";
import http from "node:http";

import { expect, test as base } from "@playwright/test";

export const PORT = Number(process.env.CBG_E2E_PORT ?? 8088);
export const DOMAIN = "cbg.localhost";
export const AUTH_URL = `http://${DOMAIN}:${PORT}/auth`;
export const ADMIN_URL = `http://admin.${DOMAIN}:${PORT}`;
export const API_HOST = `api.${DOMAIN}`;
export const WEB_ORIGIN = `http://${DOMAIN}:${PORT}`;

export interface Res<T = any> {
  status: number;
  json: T;
  cookies: string[];
}

export function hub<T = any>(
  method: string,
  path: string,
  body?: unknown,
  headers: Record<string, string> = {},
  host = API_HOST,
): Promise<Res<T>> {
  const payload = body === undefined ? undefined : JSON.stringify(body);
  return new Promise((resolve, reject) => {
    const req = http.request(
      {
        host: "127.0.0.1",
        port: PORT,
        method,
        path,
        headers: {
          Host: `${host}:${PORT}`,
          ...(payload ? { "Content-Type": "application/json", "Content-Length": Buffer.byteLength(payload) } : {}),
          ...headers,
        },
      },
      (res) => {
        let data = "";
        res.on("data", (c) => (data += c));
        res.on("end", () =>
          resolve({
            status: res.statusCode ?? 0,
            json: parseBody(data),
            cookies: (res.headers["set-cookie"] as string[] | undefined) ?? [],
          }),
        );
      },
    );
    req.on("error", reject);
    if (payload) req.write(payload);
    req.end();
  });
}

function parseBody(data: string): any {
  if (!data) return undefined;
  try {
    return JSON.parse(data);
  } catch {
    return { code: "non_json", message: data.slice(0, 200) };
  }
}

// ---------------------------------------------------------------- test hooks

export const hooks = {
  reset: () => hub("POST", "/__test__/reset"),
  seed: () => hub<{ password: string; totp: Record<string, string> }>("POST", "/__test__/seed"),
  now: async () => new Date((await hub<{ now: string }>("GET", "/__test__/clock")).json.now),
  advance: (seconds: number) => hub("POST", "/__test__/clock", { advance_seconds: seconds }),
  outbox: async (to: string) =>
    (await hub<{ kind: string; token: string }[]>("GET", `/__test__/outbox?to=${encodeURIComponent(to)}`)).json,
  verifyLease: async (token: string, deviceIdHash: string) =>
    (await hub<{ status: string; claims: Record<string, string> | null }>("POST", "/__test__/verify-lease", {
      token,
      device_id_hash: deviceIdHash,
      expected_app_id: "branch",
    })).json,
  /** Phase 03: run due index jobs inline (the E2E stack uses the fake embedder, no worker). */
  runIndex: () => hub<{ ran: number }>("POST", "/__test__/ai/run-index"),
  /** Phase 04: run due background reviews inline. */
  runAudits: () => hub<{ ran: number }>("POST", "/__test__/ai/run-audits"),
  deviceIdHash: async (machineId: string) =>
    (await hub<{ device_id_hash: string }>("POST", "/__test__/device-id-hash", { app_id: "branch", machine_id: machineId }))
      .json.device_id_hash,
};

// ------------------------------------------------------------------- staff

export const STAFF = {
  super: "super@cbg.example.com",
  support: "support@cbg.example.com",
  billing: "billing@cbg.example.com",
} as const;
export const STAFF_PASSWORD = "staff-password-123";
export const TOTP_SECRETS: Record<string, string> = {
  "super@cbg.example.com": "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP",
  "support@cbg.example.com": "KRSXG5DSNFXGOIDBNZSCA4DSN5VWK3TB",
  "billing@cbg.example.com": "MFRGGZDFMZTWQ2LKNNWG23TPOBYXE43U",
};

function base32(secret: string): Buffer {
  const alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567";
  let bits = "";
  for (const c of secret.replace(/=+$/, "")) bits += alphabet.indexOf(c).toString(2).padStart(5, "0");
  const bytes = [];
  for (let i = 0; i + 8 <= bits.length; i += 8) bytes.push(parseInt(bits.slice(i, i + 8), 2));
  return Buffer.from(bytes);
}

/** RFC 6238 TOTP (SHA-1, 30 s, 6 digits) at the SERVER's frozen time. */
export function totp(secret: string, at: Date): string {
  const counter = Buffer.alloc(8);
  counter.writeBigUInt64BE(BigInt(Math.floor(at.getTime() / 1000 / 30)));
  const h = createHmac("sha1", base32(secret)).update(counter).digest();
  const o = h[h.length - 1]! & 0xf;
  const n = ((h.readUInt32BE(o) & 0x7fffffff) % 1_000_000).toString();
  return n.padStart(6, "0");
}

/** A fresh TOTP code: advances the frozen clock one step so codes never replay. */
export async function freshTotp(email: string): Promise<string> {
  await hooks.advance(31);
  return totp(TOTP_SECRETS[email]!, await hooks.now());
}

// --------------------------------------------------------------- customers

let n = 0;
export function uniqueEmail(tag = "user"): string {
  return `${tag}-${Date.now().toString(36)}-${n++}@example.com`;
}
export const PASSWORD = "correct horse battery";

/** Create (and optionally verify) a customer directly through the API. */
export async function createCustomer(opts: { verified?: boolean; email?: string; name?: string } = {}) {
  const email = opts.email ?? uniqueEmail();
  const r = await hub("POST", "/api/v1/auth/register", { email, password: PASSWORD, display_name: opts.name ?? "Ada Writer" }, {
    Origin: WEB_ORIGIN,
  });
  expect(r.status).toBe(201);
  if (opts.verified ?? true) {
    const mail = (await hooks.outbox(email)).find((m) => m.kind === "verify_email")!;
    expect((await hub("POST", "/api/v1/auth/email/verify", { token: mail.token }, { Origin: WEB_ORIGIN })).status).toBe(204);
  }
  return { email, id: r.json.user.id as string, stampId: r.json.creator_stamp.creator_stamp_id as string };
}

/** A cookie-carrying Node session (for setup steps that aren't under test). */
export class NodeSession {
  private jar = new Map<string, string>();
  constructor(
    readonly host: string,
    readonly origin: string,
    readonly csrfCookie: string,
  ) {}

  absorb(setCookies: string[]) {
    for (const c of setCookies) {
      const [pair] = c.split(";");
      const [k, ...v] = pair!.split("=");
      this.jar.set(k!.trim(), v.join("="));
    }
  }

  async call<T = any>(method: string, path: string, body?: unknown): Promise<Res<T>> {
    const cookie = [...this.jar].map(([k, v]) => `${k}=${v}`).join("; ");
    const r = await hub<T>(
      method,
      path,
      body,
      { Origin: this.origin, Cookie: cookie, "X-CBG-CSRF": this.jar.get(this.csrfCookie) ?? "" },
      this.host,
    );
    this.absorb(r.cookies);
    return r;
  }
}

export async function customerSession(email: string): Promise<NodeSession> {
  const s = new NodeSession(API_HOST, WEB_ORIGIN, "cbg_csrf");
  const r = await s.call("POST", "/api/v1/auth/login", { email, password: PASSWORD });
  expect(r.status).toBe(200);
  return s;
}

export async function staffSession(email: string): Promise<NodeSession> {
  const s = new NodeSession(`admin.${DOMAIN}`, ADMIN_URL, "__Host-cbg_staff_csrf");
  const r = await s.call("POST", "/admin/v1/auth/login", {
    email,
    password: STAFF_PASSWORD,
    totp_code: await freshTotp(email),
  });
  expect(r.status).toBe(200);
  return s;
}

/** Staff action via the real admin API (setup helper). */
export async function staffSetStatus(userId: string, action: string) {
  const s = await staffSession(STAFF.super);
  const v = (await s.call("GET", `/admin/v1/users/${userId}`)).json.version;
  const r = await s.call("POST", `/admin/v1/users/${userId}/status`, {
    action,
    reason: "E2E setup staff action",
    expected_version: v,
  });
  expect(r.status).toBe(200);
}

/** Phase 02: push one of the shared `.branch` fixtures into a user's cloud vault. */
export async function syncFixture(email: string, file: string, title = "Fixture project") {
  const { readFileSync } = await import("node:fs");
  const { fileURLToPath } = await import("node:url");
  const path = fileURLToPath(new URL(`../../crates/branch_core/test-vectors/fixtures/${file}`, import.meta.url));
  const r = await hub("POST", "/__test__/sync-fixture", {
    email,
    title,
    file_b64: readFileSync(path).toString("base64"),
  });
  expect(r.status, JSON.stringify(r.json)).toBe(200);
  return r.json as { project_id: string; revision: number };
}

// ------------------------------------------------------- desktop (PKCE) ----

/** A fake Branch desktop install: PKCE + device id hash + activation/refresh. */
export class DesktopHarness {
  readonly verifier = randomBytes(32).toString("base64url");
  readonly state = randomBytes(16).toString("base64url");
  readonly challenge = createHash("sha256").update(this.verifier).digest("base64url");
  deviceIdHash = "";
  deviceToken = "";
  lease = "";

  constructor(
    readonly machineId = `E2E-${randomBytes(4).toString("hex")}`,
    readonly name = "Ada's laptop",
    readonly platform = "windows",
  ) {}

  async init(): Promise<this> {
    this.deviceIdHash = await hooks.deviceIdHash(this.machineId);
    return this;
  }

  linkUrl(overrides: Record<string, string> = {}): string {
    const p = new URLSearchParams({
      app: "branch",
      code_challenge: this.challenge,
      state: this.state,
      device_id_hash: this.deviceIdHash,
      device_name: this.name,
      platform: this.platform,
      redirect_uri: "branch://auth-callback",
      ...overrides,
    });
    return `${AUTH_URL}/device-link?${p}`;
  }

  /** Parse the deep link the gateway produced, check state, activate. */
  async complete(deepLink: string): Promise<Res> {
    const url = new URL(deepLink);
    expect(`${url.protocol}//${url.host}${url.pathname}`).toBe("branch://auth-callback");
    expect(url.searchParams.get("state")).toBe(this.state);
    const r = await hub("POST", "/api/v1/device/activate", {
      code: url.searchParams.get("code"),
      code_verifier: this.verifier,
      device_id_hash: this.deviceIdHash,
    });
    if (r.status === 200) {
      this.deviceToken = r.json.device_token;
      this.lease = r.json.lease;
    }
    return r;
  }

  /** Link this machine headlessly through the API (setup helper, not the UI). */
  async linkVia(session: NodeSession): Promise<Res> {
    const r = await session.call("POST", "/api/v1/device/authorize", {
      app_id: "branch",
      redirect_uri: "branch://auth-callback",
      code_challenge: this.challenge,
      code_challenge_method: "S256",
      device_id_hash: this.deviceIdHash,
      device_name: this.name,
      platform: this.platform,
      state: this.state,
    });
    expect(r.status).toBe(200);
    return this.complete(r.json.redirect_to);
  }

  async refresh(): Promise<Res> {
    const r = await hub("POST", "/api/v1/device/refresh", {
      device_token: this.deviceToken,
      device_id_hash: this.deviceIdHash,
      app_id: "branch",
    });
    if (r.status === 200) {
      this.deviceToken = r.json.device_token;
      this.lease = r.json.lease;
    }
    return r;
  }
}

// ----------------------------------------------------------------- fixtures

/** Every test starts from a clean DB, seeded staff, and the frozen clock at
 * 2027-01-01. All browser traffic outside the test stack is blocked. */
export const test = base.extend<{ fresh: void }>({
  fresh: [
    async ({ context }, use) => {
      expect((await hooks.reset()).status).toBe(200);
      expect((await hooks.seed()).status).toBe(200);
      await context.route(/.*/, (route) => {
        const u = new URL(route.request().url());
        const ok = (u.hostname === DOMAIN || u.hostname.endsWith(`.${DOMAIN}`)) && u.port === String(PORT);
        return ok ? route.continue() : route.abort("blockedbyclient");
      });
      await use();
    },
    { auto: true },
  ],
});
export { expect };

/** Install the deep-link interceptor before any page script runs. */
export async function captureDeepLinks(page: import("@playwright/test").Page): Promise<() => Promise<string | null>> {
  await page.addInitScript(() => {
    (window as unknown as { __CBG_DEEPLINK_HOOK__: (u: string) => void }).__CBG_DEEPLINK_HOOK__ = (u) => {
      (window as unknown as { __deeplinks: string[] }).__deeplinks = [
        ...((window as unknown as { __deeplinks?: string[] }).__deeplinks ?? []),
        u,
      ];
    };
  });
  return async () =>
    page.evaluate(() => (window as unknown as { __deeplinks?: string[] }).__deeplinks?.at(-1) ?? null);
}
