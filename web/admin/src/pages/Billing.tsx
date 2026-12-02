import { type ActionOut, api, type UserDetail } from "../api";
import { type ConfirmSpec, StatusBadge, when } from "../components/ui";

/** Phase 05: plan facts and Stripe ids only (no payloads, no card data). */
export function Billing({
  d,
  open,
  setDetail,
}: {
  d: UserDetail;
  open: (spec: ConfirmSpec) => void;
  setDetail: (detail: UserDetail) => void;
}) {
  const b = d.billing;
  if (!b) return <p className="muted">No billing data.</p>;
  const run = (path: string) => async (reason: string) => {
    const out = await api<ActionOut>(path, { method: "POST", body: { reason, expected_version: d.version } });
    setDetail(out.user);
    return out.audit;
  };
  const s = b.subscription;
  return (
    <div className="panel">
      <h2>Billing</h2>
      <dl className="facts" data-testid="billing-summary">
        <dt>Managed by</dt>
        <dd data-testid="billing-managed">{b.managed_by === "staff" ? "Staff (complimentary)" : "Stripe billing"}</dd>
        <dt>Status</dt>
        <dd>
          <StatusBadge value={d.user.subscription_status} />
        </dd>
        <dt>Stripe customer</dt>
        <dd>
          {b.stripe_customer_id ? (
            <a href={`https://dashboard.stripe.com/customers/${b.stripe_customer_id}`} target="_blank" rel="noreferrer">
              <code>{b.stripe_customer_id}</code>
            </a>
          ) : (
            "—"
          )}
        </dd>
        <dt>Subscription</dt>
        <dd data-testid="billing-subscription">
          {s ? (
            <>
              <code>{s.id}</code> · {s.plan_key ?? "unknown plan"} · {s.status}
              {s.cancel_at_period_end ? ` · ends ${when(s.current_period_end)}` : ` · renews ${when(s.current_period_end)}`}
            </>
          ) : (
            "none"
          )}
        </dd>
        <dt>Overrides</dt>
        <dd data-testid="billing-overrides">
          {b.story_cloud_quota_override ?? b.device_seat_limit_override
            ? `quota ${b.story_cloud_quota_override ?? "plan"} · seats ${b.device_seat_limit_override ?? "plan"}`
            : "none (plan limits apply)"}
        </dd>
      </dl>

      <h2>Recent billing events</h2>
      <table className="grid" data-testid="billing-events">
        <thead>
          <tr>
            <th>Event</th>
            <th>Type</th>
            <th>Status</th>
            <th>Created</th>
          </tr>
        </thead>
        <tbody>
          {b.events.map((e) => (
            <tr key={e.stripe_event_id}>
              <td>
                <code>{e.stripe_event_id}</code>
              </td>
              <td>{e.type}</td>
              <td>{e.status}</td>
              <td>{when(e.created)}</td>
            </tr>
          ))}
        </tbody>
      </table>

      <div className="toolbar">
        {b.can_manage ? (
          <>
            {b.managed_by === "staff" ? (
              <button
                type="button"
                onClick={() =>
                  open({
                    title: "Switch to billing-managed?",
                    description: <p>The complimentary status ends and the Stripe subscription (if any) applies now.</p>,
                    confirmLabel: "Switch to billing",
                    run: run(`/users/${d.user.id}/billing/resync`),
                  })
                }
              >
                Make billing-managed
              </button>
            ) : null}
            {b.story_cloud_quota_override !== null || b.device_seat_limit_override !== null ? (
              <button
                type="button"
                onClick={() =>
                  open({
                    title: "Clear limit overrides?",
                    description: <p>The plan's cloud-story and device limits apply again.</p>,
                    confirmLabel: "Clear overrides",
                    run: run(`/users/${d.user.id}/billing/clear-overrides`),
                  })
                }
              >
                Clear overrides
              </button>
            ) : null}
          </>
        ) : (
          <span className="muted small">Your role can view billing status only.</span>
        )}
      </div>
      <p className="muted small">Card data never reaches CreateBeGreat; payment details live in Stripe.</p>
    </div>
  );
}
