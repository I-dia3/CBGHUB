// Customer API client for the CBG Auth Gateway.
// Cookies (HttpOnly access/refresh + JS-readable CSRF) are set by the API on
// the parent domain; this SPA never sees the session tokens.
import type { components } from "../../shared/api/schema";

type S = components["schemas"];
export type Me = S["MeOut"];
export type AuthOut = S["AuthOut"];
export type Device = S["DeviceOut"];
export type Entitlement = S["EntitlementOut"];

/** API origin: `api.` + this page's host (createbegreat.com -> api.createbegreat.com). */
export const API_ORIGIN: string =
  (import.meta.env.VITE_API_ORIGIN as string | undefined) ?? `${location.protocol}//api.${location.host}`;

export interface ErrorBody {
  code: string;
  message: string;
  reason?: string | null;
  devices?: { device_name: string; platform: string; last_seen_at: string | null }[];
  retry_after?: number;
  [k: string]: unknown;
}

export class ApiError extends Error {
  constructor(
    readonly status: number,
    readonly body: ErrorBody,
  ) {
    super(body.message);
  }
  get code(): string {
    return this.body.code;
  }
}

function csrfToken(): string {
  const m = document.cookie.match(/(?:^|;\s*)cbg_csrf=([^;]+)/);
  return m?.[1] ? decodeURIComponent(m[1]) : "";
}

let refreshing: Promise<boolean> | null = null;

/** Single-flight refresh: concurrent 401s share one rotation (reuse = revoke). */
function refreshSession(): Promise<boolean> {
  refreshing ??= fetch(`${API_ORIGIN}/api/v1/auth/refresh`, {
    method: "POST",
    credentials: "include",
    headers: { "X-CBG-CSRF": csrfToken() },
  })
    .then((r) => r.ok)
    .catch(() => false)
    .finally(() => {
      refreshing = null;
    });
  return refreshing;
}

const NO_RETRY = ["/api/v1/auth/login", "/api/v1/auth/register", "/api/v1/auth/refresh", "/api/v1/auth/logout"];

export async function api<T>(path: string, init: { method?: string; body?: unknown } = {}, retry = true): Promise<T> {
  const method = init.method ?? "GET";
  const headers: Record<string, string> = {};
  if (init.body !== undefined) headers["Content-Type"] = "application/json";
  if (method !== "GET") headers["X-CBG-CSRF"] = csrfToken();
  const res = await fetch(`${API_ORIGIN}${path}`, {
    method,
    credentials: "include",
    headers,
    body: init.body === undefined ? undefined : JSON.stringify(init.body),
  });
  if (res.status === 401 && retry && !NO_RETRY.includes(path) && (await refreshSession())) {
    return api<T>(path, init, false);
  }
  const text = await res.text();
  const data: unknown = text ? JSON.parse(text) : undefined;
  if (!res.ok) {
    const body = (data as ErrorBody | undefined) ?? { code: "network_error", message: res.statusText };
    throw new ApiError(res.status, body);
  }
  return data as T;
}

export const getMe = () => api<Me>("/api/v1/me");

/** Returns null when signed out. */
export async function getMeOrNull(): Promise<Me | null> {
  try {
    return await getMe();
  } catch (e) {
    if (e instanceof ApiError && e.status === 401) return null;
    throw e;
  }
}
