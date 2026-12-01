import { useQuery, useQueryClient } from "@tanstack/react-query";
import { createContext, type ReactNode, useContext } from "react";
import { Navigate, useLocation } from "react-router";

import { api, ApiError, type Staff } from "./api";

const StaffContext = createContext<Staff | null>(null);

export function useStaff(): Staff {
  const s = useContext(StaffContext);
  if (!s) throw new Error("useStaff outside RequireStaff");
  return s;
}

export const can = (staff: Staff, capability: string) => staff.capabilities.includes(capability);

export function useStaffQuery() {
  return useQuery({
    queryKey: ["staff-me"],
    queryFn: () => api<Staff>("/auth/me"),
    retry: false,
    staleTime: 60_000,
  });
}

/** Gate: unauthenticated -> /login (the server is the real gate; this is UX). */
export function RequireStaff({ children }: { children: ReactNode }) {
  const location = useLocation();
  const q = useStaffQuery();
  if (q.isPending) return <p className="muted pad">Loading…</p>;
  if (q.error) {
    if (q.error instanceof ApiError && q.error.status === 401) {
      return <Navigate to="/login" replace state={{ from: location.pathname + location.search }} />;
    }
    return <p className="error pad">Could not reach the admin API.</p>;
  }
  return <StaffContext.Provider value={q.data}>{children}</StaffContext.Provider>;
}

export function useSignOut() {
  const qc = useQueryClient();
  return async () => {
    await api("/auth/logout", { method: "POST" }).catch(() => undefined);
    qc.clear();
    location.assign("/login");
  };
}
