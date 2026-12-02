import { useQuery, useQueryClient } from "@tanstack/react-query";
import { type FormEvent, useState } from "react";
import { Link, useParams, useSearchParams } from "react-router";

import { type ActionOut, api, type Device, type UserDetail as Detail } from "../api";
import { ConfirmDialog, type ConfirmSpec, StateDiff, StatusBadge, when } from "../components/ui";
import { AiUsage } from "./AiUsage";
import { Billing } from "./Billing";
import { VaultAndStamp } from "./VaultAndStamp";

const ACTION_LABEL: Record<string, { label: string; danger?: boolean; help: string }> = {
  pause: { label: "Pause", help: "Non-punitive hold. The customer can sign in; apps and devices are denied (reason: staff_pause)." },
  freeze: {
    label: "Freeze",
    danger: true,
    help: "Investigation hold. Web sessions are revoked immediately; devices are denied on their next refresh.",
  },
  lockout: {
    label: "Lock out",
    danger: true,
    help: "Abuse / fraud / piracy. Sign-in is denied, sessions revoked, devices denied on next refresh.",
  },
  unlock: { label: "Unlock", help: "Return a paused or frozen account to active." },
  reactivate: { label: "Reactivate", help: "Return a locked-out account to active." },
};

const TABS = ["overview", "devices", "entitlements", "billing", "vault", "ai", "history"] as const;
const TAB_LABEL: Record<string, string> = { vault: "Vault & stamp", ai: "AI" };

export function UserDetail() {
  const { id = "" } = useParams();
  const [params, setParams] = useSearchParams();
  const tab = (TABS as readonly string[]).includes(params.get("tab") ?? "") ? params.get("tab")! : "overview";
  const qc = useQueryClient();
  const [dialog, setDialog] = useState<ConfirmSpec | null>(null);
  const query = useQuery({ queryKey: ["user", id], queryFn: () => api<Detail>(`/users/${id}`) });

  if (query.isPending) return <p className="muted">Loading…</p>;
  if (query.error) return <p className="error">{query.error.message}</p>;
  const d = query.data;

  /** Runs a mutation with the current expected_version, then refreshes. */
  const mutate = (path: string, method: string, body: Record<string, unknown>) => async (reason: string) => {
    const out = await api<ActionOut>(path, { method, body: { ...body, reason, expected_version: d.version } });
    qc.setQueryData(["user", id], out.user);
    return out.audit;
  };

  const statusAction = (action: string) => {
    const meta = ACTION_LABEL[action]!;
    setDialog({
      title: `${meta.label} ${d.user.email}?`,
      description: <p>{meta.help}</p>,
      confirmLabel: meta.label,
      danger: meta.danger,
      run: mutate(`/users/${id}/status`, "POST", { action }),
    });
  };

  const deviceAction = (dev: Device, action: "revoke" | "reinstate") =>
    setDialog({
      title: `${action === "revoke" ? "Revoke" : "Reinstate"} “${dev.device_name}”?`,
      description:
        action === "revoke" ? (
          <p>The device is denied on its next refresh and its seat is freed. It cannot re-link itself.</p>
        ) : (
          <p>The device becomes active again if a seat is free.</p>
        ),
      confirmLabel: action === "revoke" ? "Revoke device" : "Reinstate device",
      danger: action === "revoke",
      run: mutate(`/users/${id}/devices/${dev.id}/${action}`, "POST", {}),
    });

  return (
    <section>
      <p className="crumbs">
        <Link to="/users">Users</Link> / {d.user.email}
      </p>
      <header className="user-head">
        <div>
          <h1>{d.user.display_name}</h1>
          <p className="muted">
            {d.user.email} · <code>{d.user.id}</code>
          </p>
        </div>
        <StatusBadge value={d.user.account_status} />
      </header>

      <nav className="tabs" role="tablist">
        {TABS.map((t) => (
          <button
            key={t}
            role="tab"
            type="button"
            aria-selected={tab === t}
            className={tab === t ? "tab active" : "tab"}
            onClick={() => setParams({ tab: t })}
          >
            {TAB_LABEL[t] ?? t[0]!.toUpperCase() + t.slice(1)}
          </button>
        ))}
      </nav>

      {tab === "overview" ? (
        <div className="panel">
          <dl className="facts">
            <dt>Account status</dt>
            <dd>
              <StatusBadge value={d.user.account_status} />
            </dd>
            <dt>Effective entitlement</dt>
            <dd data-testid="entitlement">
              {d.entitlement.entitled ? (
                <span className="ok">Entitled{d.entitlement.entitlement_ends_at ? ` until ${when(d.entitlement.entitlement_ends_at)}` : ""}</span>
              ) : (
                <span className="warn">
                  Denied: {d.entitlement.code} / {d.entitlement.reason}
                </span>
              )}
            </dd>
            <dt>Subscription</dt>
            <dd>
              {d.user.subscription_status}
              {d.user.trial_ends_at ? ` · trial ends ${when(d.user.trial_ends_at)}` : ""}
              {d.user.past_due_since ? ` · past due since ${when(d.user.past_due_since)}` : ""}
            </dd>
            <dt>Creator Stamp</dt>
            <dd>
              <code data-testid="stamp-id">{d.creator_stamp?.creator_stamp_id ?? "—"}</code>
              {d.creator_stamp ? <span className="muted"> · pen name “{d.creator_stamp.pen_name}”</span> : null}
            </dd>
            <dt>Seats</dt>
            <dd data-testid="seats">
              {Object.entries(d.active_seats).length === 0
                ? `0 of ${d.user.device_seat_limit} in use`
                : Object.entries(d.active_seats).map(([app, n]) => `${app}: ${n} of ${d.user.device_seat_limit}`).join(", ")}
            </dd>
            <dt>Cloud story quota</dt>
            <dd data-testid="quota">{d.user.story_cloud_quota}</dd>
            <dt>Email</dt>
            <dd>{d.user.email_verified ? "verified" : "unverified"}</dd>
            <dt>Joined / last sign-in</dt>
            <dd>
              {when(d.user.created_at)} / {when(d.last_login_at)}
            </dd>
            <dt>Record version</dt>
            <dd>{d.version}</dd>
          </dl>
          <div className="toolbar" data-testid="status-actions">
            {d.allowed_status_actions.map((a) => (
              <button key={a} type="button" className={ACTION_LABEL[a]?.danger ? "danger" : undefined} onClick={() => statusAction(a)}>
                {ACTION_LABEL[a]?.label ?? a}
              </button>
            ))}
            {d.allowed_status_actions.length === 0 ? <span className="muted small">No status actions available for your role.</span> : null}
          </div>
        </div>
      ) : null}

      {tab === "devices" ? (
        <div className="panel">
          {d.devices.length === 0 ? (
            <p className="muted">No devices.</p>
          ) : (
            <table className="grid" data-testid="devices-table">
              <thead>
                <tr>
                  <th>Device</th>
                  <th>App</th>
                  <th>Status</th>
                  <th>Activated</th>
                  <th>Last seen</th>
                  <th>Lease expires</th>
                  <th />
                </tr>
              </thead>
              <tbody>
                {d.devices.map((dev) => (
                  <tr key={dev.id}>
                    <td>
                      {dev.device_name} <span className="muted">({dev.platform})</span>
                    </td>
                    <td>{dev.app_id}</td>
                    <td>
                      <StatusBadge value={dev.status} />
                    </td>
                    <td>{when(dev.activated_at)}</td>
                    <td>{when(dev.last_seen_at)}</td>
                    <td>{when(dev.lease_expires_at)}</td>
                    <td>
                      {d.can_manage_devices ? (
                        dev.status === "active" ? (
                          <button type="button" className="danger small" onClick={() => deviceAction(dev, "revoke")}>
                            Revoke
                          </button>
                        ) : (
                          <button type="button" className="small" onClick={() => deviceAction(dev, "reinstate")}>
                            Reinstate
                          </button>
                        )
                      ) : null}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </div>
      ) : null}

      {tab === "entitlements" ? <Entitlements d={d} onSubmit={(spec) => setDialog(spec)} mutate={mutate} /> : null}

      {tab === "vault" ? (
        <VaultAndStamp d={d} open={(spec) => setDialog(spec)} setDetail={(detail) => qc.setQueryData(["user", id], detail)} />
      ) : null}

      {tab === "billing" ? (
        <Billing d={d} open={(spec) => setDialog(spec)} setDetail={(detail) => qc.setQueryData(["user", id], detail)} />
      ) : null}

      {tab === "ai" ? <AiUsage d={d} /> : null}

      {tab === "history" ? (
        <div className="panel">
          {d.recent_audit.length === 0 ? <p className="muted">No audit entries visible to you.</p> : null}
          {d.recent_audit.map((e) => (
            <details key={e.id} className="audit-item">
              <summary>
                <code>{e.action}</code> · {when(e.occurred_at)} · {e.actor_email} — “{e.reason ?? ""}”
              </summary>
              <StateDiff entry={e} />
            </details>
          ))}
        </div>
      ) : null}

      {dialog ? (
        <ConfirmDialog
          spec={dialog}
          onClose={(changed) => {
            setDialog(null);
            if (changed) void qc.invalidateQueries({ queryKey: ["user", id] });
          }}
        />
      ) : null}
    </section>
  );
}

function toLocalInput(iso: string | null | undefined): string {
  if (!iso) return "";
  const dt = new Date(iso);
  const off = dt.getTimezoneOffset();
  return new Date(dt.getTime() - off * 60_000).toISOString().slice(0, 16);
}

function Entitlements({
  d,
  onSubmit,
  mutate,
}: {
  d: Detail;
  onSubmit: (spec: ConfirmSpec) => void;
  mutate: (path: string, method: string, body: Record<string, unknown>) => ConfirmSpec["run"];
}) {
  const editable = new Set(d.editable_entitlement_fields);
  const [sub, setSub] = useState(d.user.subscription_status);
  const [trial, setTrial] = useState(toLocalInput(d.user.trial_ends_at));
  const [pastDue, setPastDue] = useState(toLocalInput(d.user.past_due_since));
  const [seats, setSeats] = useState(String(d.user.device_seat_limit));
  const [quota, setQuota] = useState(String(d.user.story_cloud_quota));

  const changes: Record<string, unknown> = {};
  if (editable.has("subscription_status") && sub !== d.user.subscription_status) changes.subscription_status = sub;
  if (editable.has("trial_ends_at") && trial !== toLocalInput(d.user.trial_ends_at) && trial)
    changes.trial_ends_at = new Date(trial).toISOString();
  if (editable.has("past_due_since") && pastDue !== toLocalInput(d.user.past_due_since) && pastDue)
    changes.past_due_since = new Date(pastDue).toISOString();
  if (editable.has("device_seat_limit") && Number(seats) !== d.user.device_seat_limit) changes.device_seat_limit = Number(seats);
  if (editable.has("story_cloud_quota") && Number(quota) !== d.user.story_cloud_quota) changes.story_cloud_quota = Number(quota);
  const dirty = Object.keys(changes).length > 0;

  const submit = (e: FormEvent) => {
    e.preventDefault();
    onSubmit({
      title: "Save entitlement changes?",
      description: (
        <ul>
          {Object.entries(changes).map(([k, v]) => (
            <li key={k}>
              <code>{k}</code> → <strong>{String(v)}</strong>
            </li>
          ))}
        </ul>
      ),
      confirmLabel: "Save changes",
      run: mutate(`/users/${d.user.id}/entitlements`, "PATCH", changes),
    });
  };

  const ro = (f: string) => !editable.has(f);
  return (
    <form className="panel form-grid" onSubmit={submit} data-testid="entitlements-form">
      <label className="field">
        <span>Subscription status</span>
        <select name="subscription_status" value={sub} disabled={ro("subscription_status")} onChange={(e) => setSub(e.target.value)}>
          {["trial", "active", "past_due", "canceled", "comped"].map((s) => (
            <option key={s} value={s}>
              {s}
            </option>
          ))}
        </select>
      </label>
      <label className="field">
        <span>Trial ends</span>
        <input name="trial_ends_at" type="datetime-local" value={trial} disabled={ro("trial_ends_at")} onChange={(e) => setTrial(e.target.value)} />
      </label>
      <label className="field">
        <span>Past due since</span>
        <input name="past_due_since" type="datetime-local" value={pastDue} disabled={ro("past_due_since")} onChange={(e) => setPastDue(e.target.value)} />
      </label>
      <label className="field">
        <span>Device seat limit (per app)</span>
        <input name="device_seat_limit" type="number" min={0} max={100} value={seats} disabled={ro("device_seat_limit")} onChange={(e) => setSeats(e.target.value)} />
      </label>
      <label className="field">
        <span>Cloud story quota (stories)</span>
        <input name="story_cloud_quota" type="number" min={0} value={quota} disabled={ro("story_cloud_quota")} onChange={(e) => setQuota(e.target.value)} />
      </label>
      <div className="actions">
        <span className="muted small">Fields your role can’t change are read-only.</span>
        <button type="submit" disabled={!dirty} data-testid="save-entitlements">
          Review & save
        </button>
      </div>
    </form>
  );
}
