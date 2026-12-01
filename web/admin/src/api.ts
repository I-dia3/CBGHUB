// Staff API client. Same-origin (/admin/v1/*) with the host-only
// __Host-cbg_staff session cookie; never touches customer cookies/endpoints.
import type { components } from "../../shared/api/schema";

type S = components["schemas"];
export type Staff = S["StaffOut"];
export type UserList = S["AdminUserList"];
export type UserSummary = S["AdminUserSummary"];
export type UserDetail = S["AdminUserDetail"];
export type ActionOut = S["AdminActionOut"];
export type AuditEntry = S["AuditEntryOut"];
export type AuditList = S["AuditListOut"];
export type ChainReport = S["ChainReportOut"];
export type Device = S["DeviceOut"];

export class ApiError extends Error {
  constructor(
    readonly status: number,
    readonly code: string,
    message: string,
    readonly body: Record<string, unknown> = {},
  ) {
    super(message);
  }
}

function csrfToken(): string {
  const m = document.cookie.match(/(?:^|;\s*)__Host-cbg_staff_csrf=([^;]+)/);
  return m?.[1] ? decodeURIComponent(m[1]) : "";
}

export async function api<T>(path: string, init: { method?: string; body?: unknown } = {}): Promise<T> {
  const method = init.method ?? "GET";
  const headers: Record<string, string> = {};
  if (init.body !== undefined) headers["Content-Type"] = "application/json";
  if (method !== "GET") headers["X-CBG-CSRF"] = csrfToken();
  const res = await fetch(`/admin/v1${path}`, {
    method,
    credentials: "same-origin",
    headers,
    body: init.body === undefined ? undefined : JSON.stringify(init.body),
  });
  const text = await res.text();
  const data = (text ? JSON.parse(text) : undefined) as Record<string, unknown> | undefined;
  if (!res.ok) {
    const code = typeof data?.code === "string" ? data.code : "error";
    const message = typeof data?.message === "string" ? data.message : res.statusText;
    throw new ApiError(res.status, code, message, data ?? {});
  }
  return data as T;
}

export const qs = (params: Record<string, string | undefined | null>) => {
  const p = new URLSearchParams();
  for (const [k, v] of Object.entries(params)) if (v) p.set(k, v);
  const s = p.toString();
  return s ? `?${s}` : "";
};
