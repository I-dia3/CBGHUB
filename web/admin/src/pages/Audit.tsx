import { useInfiniteQuery, useMutation } from "@tanstack/react-query";
import { type FormEvent, useState } from "react";
import { Link, useSearchParams } from "react-router";

import { api, type AuditList, type ChainReport, qs } from "../api";
import { can, useStaff } from "../auth";
import { StateDiff, when } from "../components/ui";

const FILTERS = ["actor", "action", "category", "target_user", "from", "to"] as const;

export function Audit() {
  const staff = useStaff();
  const [params, setParams] = useSearchParams();
  const current = Object.fromEntries(FILTERS.map((f) => [f, params.get(f) ?? ""])) as Record<(typeof FILTERS)[number], string>;
  const [draft, setDraft] = useState(current);

  const query = useInfiniteQuery({
    queryKey: ["audit", current],
    queryFn: ({ pageParam }) =>
      api<AuditList>(
        `/audit-logs${qs({
          ...current,
          from: current.from ? new Date(current.from).toISOString() : "",
          to: current.to ? new Date(current.to).toISOString() : "",
          cursor: pageParam,
          limit: "50",
        })}`,
      ),
    initialPageParam: "" as string,
    getNextPageParam: (last) => last.next_cursor ?? undefined,
  });
  const verify = useMutation({ mutationFn: () => api<ChainReport>("/audit-logs/verify-chain") });

  const apply = (e: FormEvent) => {
    e.preventDefault();
    const next = new URLSearchParams();
    for (const f of FILTERS) if (draft[f].trim()) next.set(f, draft[f].trim());
    setParams(next);
  };
  const items = query.data?.pages.flatMap((p) => p.items) ?? [];

  return (
    <section>
      <header className="user-head">
        <h1>Audit log</h1>
        {can(staff, "audit.verify_chain") ? (
          <div className="toolbar">
            <button type="button" onClick={() => verify.mutate()} disabled={verify.isPending} data-testid="verify-chain">
              Verify chain
            </button>
          </div>
        ) : null}
      </header>
      {!can(staff, "audit.read_all") ? <p className="muted small">Your role shows only entries you created.</p> : null}
      {verify.data ? (
        <p className={verify.data.ok ? "ok" : "error"} data-testid="chain-result">
          {verify.data.ok
            ? `Chain intact: ${verify.data.checked} entries verified. Head ${verify.data.head_hash?.slice(0, 16) ?? "—"}…`
            : `Chain BROKEN at entry #${verify.data.first_broken_id}: ${verify.data.problem}`}
        </p>
      ) : null}

      <form className="filters" onSubmit={apply}>
        <input aria-label="Actor" placeholder="Actor email or staff id" value={draft.actor} onChange={(e) => setDraft({ ...draft, actor: e.target.value })} />
        <input aria-label="Action" placeholder="Action, e.g. user.freeze" value={draft.action} onChange={(e) => setDraft({ ...draft, action: e.target.value })} />
        <select aria-label="Category" value={draft.category} onChange={(e) => setDraft({ ...draft, category: e.target.value })}>
          <option value="">Any category</option>
          {["auth", "account", "device", "entitlement", "staff", "system"].map((c) => (
            <option key={c} value={c}>
              {c}
            </option>
          ))}
        </select>
        <input aria-label="Target user id" placeholder="Target user id" value={draft.target_user} onChange={(e) => setDraft({ ...draft, target_user: e.target.value })} />
        <input aria-label="From" type="datetime-local" value={draft.from} onChange={(e) => setDraft({ ...draft, from: e.target.value })} />
        <input aria-label="To" type="datetime-local" value={draft.to} onChange={(e) => setDraft({ ...draft, to: e.target.value })} />
        <button type="submit">Filter</button>
      </form>

      {query.isPending ? <p className="muted">Loading…</p> : null}
      {query.error ? <p className="error">{query.error.message}</p> : null}
      <div data-testid="audit-list">
        {items.map((e) => (
          <details key={e.id} className="audit-item" data-action={e.action}>
            <summary>
              <span className="muted">#{e.id}</span> <code>{e.action}</code> · {when(e.occurred_at)} · {e.actor_email}
              {e.actor_role ? ` (${e.actor_role})` : ""}
              {e.target_user_id ? (
                <>
                  {" "}
                  → <Link to={`/users/${e.target_user_id}`}>user</Link>
                </>
              ) : null}
              {e.reason ? <> — “{e.reason}”</> : null}
            </summary>
            <StateDiff entry={e} />
            <p className="muted small">
              request {e.request_id ?? "—"} · ip {e.ip ?? "—"} · hash <code>{e.entry_hash.slice(0, 16)}…</code>
            </p>
          </details>
        ))}
      </div>
      {query.isSuccess && items.length === 0 ? <p className="muted">No entries.</p> : null}
      {query.hasNextPage ? (
        <button type="button" className="secondary" onClick={() => query.fetchNextPage()}>
          Load more
        </button>
      ) : null}
    </section>
  );
}
