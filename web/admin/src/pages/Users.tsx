import { useInfiniteQuery } from "@tanstack/react-query";
import { type FormEvent, useState } from "react";
import { Link, useSearchParams } from "react-router";

import { api, qs, type UserList } from "../api";
import { StatusBadge, when } from "../components/ui";

export function Users() {
  const [params, setParams] = useSearchParams();
  const q = params.get("q") ?? "";
  const status = params.get("status") ?? "";
  const subscription = params.get("subscription") ?? "";
  const [draft, setDraft] = useState(q);

  const query = useInfiniteQuery({
    queryKey: ["users", q, status, subscription],
    queryFn: ({ pageParam }) =>
      api<UserList>(`/users${qs({ q, status, subscription, cursor: pageParam, limit: "25" })}`),
    initialPageParam: "" as string,
    getNextPageParam: (last) => last.next_cursor ?? undefined,
  });

  const update = (key: string, value: string) => {
    const next = new URLSearchParams(params);
    if (value) next.set(key, value);
    else next.delete(key);
    setParams(next);
  };
  const search = (e: FormEvent) => {
    e.preventDefault();
    update("q", draft.trim());
  };
  const items = query.data?.pages.flatMap((p) => p.items) ?? [];

  return (
    <section>
      <h1>Users</h1>
      <form className="filters" onSubmit={search} role="search">
        <input
          name="q"
          placeholder="Email, user id, CBG-XXXX stamp id, device name or id-hash prefix"
          value={draft}
          onChange={(e) => setDraft(e.target.value)}
          aria-label="Search users"
        />
        <select aria-label="Account status" value={status} onChange={(e) => update("status", e.target.value)}>
          <option value="">Any status</option>
          {["active", "paused", "frozen", "locked_out"].map((s) => (
            <option key={s} value={s}>
              {s}
            </option>
          ))}
        </select>
        <select aria-label="Subscription" value={subscription} onChange={(e) => update("subscription", e.target.value)}>
          <option value="">Any subscription</option>
          {["trial", "active", "past_due", "canceled", "comped"].map((s) => (
            <option key={s} value={s}>
              {s}
            </option>
          ))}
        </select>
        <button type="submit">Search</button>
      </form>

      {query.isPending ? <p className="muted">Loading…</p> : null}
      {query.error ? <p className="error">{query.error.message}</p> : null}
      {query.isSuccess && items.length === 0 ? <p className="muted">No users match.</p> : null}
      {items.length > 0 ? (
        <table className="grid" data-testid="users-table">
          <thead>
            <tr>
              <th>Email</th>
              <th>Name</th>
              <th>Status</th>
              <th>Subscription</th>
              <th>Creator Stamp</th>
              <th>Joined</th>
            </tr>
          </thead>
          <tbody>
            {items.map((u) => (
              <tr key={u.id}>
                <td>
                  <Link to={`/users/${u.id}`}>{u.email}</Link>
                </td>
                <td>{u.display_name}</td>
                <td>
                  <StatusBadge value={u.account_status} />
                </td>
                <td>{u.subscription_status}</td>
                <td>
                  <code>{u.creator_stamp_id ?? "—"}</code>
                </td>
                <td>{when(u.created_at)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      ) : null}
      {query.hasNextPage ? (
        <button type="button" className="secondary" onClick={() => query.fetchNextPage()} disabled={query.isFetchingNextPage}>
          Load more
        </button>
      ) : null}
    </section>
  );
}
