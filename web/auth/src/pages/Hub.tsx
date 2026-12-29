import { type FormEvent, useEffect, useState } from "react";
import { Navigate, useNavigate, useParams, useSearchParams } from "react-router";

import { api, ApiError, getMeOrNull, type Me } from "../api";
import type { components } from "../../../shared/api/schema";
import { Alert, formatDate, Shell } from "../ui";
import { AiProjects } from "./AiProjects";
import { SigningAndCloud } from "./SigningAndCloud";

type App = components["schemas"]["AppOut"];
type Subscription = components["schemas"]["SubscriptionOut"];
type Device = Me["devices"][number];

const STATUS_LABEL: Record<string, string> = { active: "Active", paused: "Paused", frozen: "Frozen", locked_out: "Locked" };
const SUBSCRIPTION_LABEL: Record<string, string> = {
  trial: "Free trial",
  active: "Active subscription",
  past_due: "Payment issue",
  canceled: "No active plan",
  comped: "Complimentary",
};
const SECTIONS = ["apps", "account", "cloud", "devices", "billing"] as const;

/** Phase 05 Creators' Hub (spec §2.2): apps, account, cloud & AI, devices, billing — one page. */
export function Hub() {
  const [me, setMe] = useState<Me | null | undefined>(undefined);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [params] = useSearchParams();
  const { section } = useParams();
  const navigate = useNavigate();

  const load = () =>
    getMeOrNull()
      .then(setMe)
      .catch(() => setError("We couldn't load your account. Try again shortly."));
  useEffect(() => {
    void load();
  }, []);
  useEffect(() => {
    if (me && section && (SECTIONS as readonly string[]).includes(section)) {
      document.getElementById(section)?.scrollIntoView();
    }
  }, [me, section]);

  if (me === null) return <Navigate to="/auth/sign-in?next=%2Fhub" replace />;
  if (me === undefined)
    return (
      <Shell title="Creators' Hub" wide>
        {error ? <Alert>{error}</Alert> : <p className="muted">Loading…</p>}
      </Shell>
    );

  const { user, creator_stamp: stamp, entitlement: ent } = me;
  const signOut = async () => {
    await api("/api/v1/auth/logout", { method: "POST" }).catch(() => undefined);
    navigate("/auth/sign-in");
  };
  const resend = async () => {
    try {
      await api("/api/v1/auth/email/resend", { method: "POST" });
      setNotice("Verification email sent. Check your inbox.");
    } catch (e) {
      setNotice(e instanceof ApiError ? e.message : "Couldn't send the email.");
    }
  };

  return (
    <Shell title={params.get("welcome") ? `Welcome, ${user.display_name}` : "Creators' Hub"} wide>
      <nav className="hub-nav" aria-label="Hub sections">
        <a href="#apps">Apps</a>
        <a href="#account">Account</a>
        <a href="#cloud">Cloud &amp; AI</a>
        <a href="#devices">Devices</a>
        <a href="#billing">Billing</a>
      </nav>

      <Apps entitled={ent.entitled} />

      <section id="account">
        <h2>Account</h2>
        <div className="status" data-testid="account-status" data-code={ent.code ?? "ok"}>
          {ent.entitled ? (
            <Alert kind="ok">
              Your account is in good standing.
              {ent.entitlement_ends_at ? ` Access continues until ${formatDate(ent.entitlement_ends_at)}.` : null}
            </Alert>
          ) : (
            <Alert testId="denial">
              <strong>{STATUS_LABEL[user.account_status] ?? user.account_status}.</strong> {ent.message}
              <br />
              <span className="code">
                Reference: {ent.code}
                {ent.reason ? ` / ${ent.reason}` : ""}
              </span>
              <br />
              Need help? Email <a href={`mailto:${me.support_email}`}>{me.support_email}</a>.
            </Alert>
          )}
        </div>
        <dl className="facts">
          <dt>Name</dt>
          <dd>{user.display_name}</dd>
          <dt>Email</dt>
          <dd>
            {user.email}{" "}
            {user.email_verified ? (
              <span className="badge ok">verified</span>
            ) : (
              <>
                <span className="badge warn">unverified</span>{" "}
                <button type="button" className="link" onClick={resend}>
                  Resend verification email
                </button>
              </>
            )}
          </dd>
          <dt>Plan</dt>
          <dd data-testid="plan-state">
            {SUBSCRIPTION_LABEL[user.subscription_status] ?? user.subscription_status}
            {user.subscription_status === "trial" ? ` — ends ${formatDate(user.trial_ends_at)}` : null}
            {user.subscription_status === "past_due" && ent.entitlement_ends_at
              ? ` — access until ${formatDate(ent.entitlement_ends_at)}`
              : null}
          </dd>
          <dt>Creator Stamp</dt>
          <dd>
            <code data-testid="creator-stamp-id">{stamp?.creator_stamp_id ?? "—"}</code>
            {stamp ? <span className="muted"> · signs as “{stamp.pen_name}”</span> : null}
          </dd>
        </dl>
        {notice ? <Alert kind="info">{notice}</Alert> : null}
      </section>

      <section id="cloud">
        <SigningAndCloud entitled={ent.entitled} />
        <AiProjects entitled={ent.entitled} />
      </section>

      <Devices devices={me.devices} supportEmail={me.support_email} onChange={load} />

      <Billing emailVerified={user.email_verified} />

      <button type="button" className="secondary" onClick={signOut}>
        Sign out
      </button>
    </Shell>
  );
}

function Apps({ entitled }: { entitled: boolean }) {
  const [apps, setApps] = useState<App[] | null>(null);
  useEffect(() => {
    api<{ apps: App[] }>("/api/v1/apps").then(
      (r) => setApps(r.apps),
      () => setApps([]),
    );
  }, []);
  return (
    <section id="apps">
      <h2>Apps</h2>
      {apps === null ? <p className="muted">Loading…</p> : null}
      <ul className="apps" data-testid="apps">
        {(apps ?? []).map((a) => (
          <li key={a.app_id} className={a.available ? "app live" : "app soon"} data-testid={`app-${a.app_id}`}>
            <strong>{a.name}</strong>
            <p className="muted small">{a.tagline}</p>
            {a.available && a.launch_url ? (
              <>
                <a className="button" href={a.launch_url} data-testid="app-open">
                  Open {a.name}
                </a>
                {!entitled ? <p className="muted small">Your plan needs attention before you can sync or use AI.</p> : null}
              </>
            ) : (
              <span className="badge warn">Coming soon</span>
            )}
          </li>
        ))}
      </ul>
    </section>
  );
}

function Devices({ devices, supportEmail, onChange }: { devices: Device[]; supportEmail: string; onChange: () => void }) {
  const [target, setTarget] = useState<string | null>(null);
  const [password, setPassword] = useState("");
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState<{ kind: "ok" | "error"; text: string } | null>(null);

  const unlink = async (e: FormEvent) => {
    e.preventDefault();
    if (!target) return;
    setBusy(true);
    setMessage(null);
    try {
      const r = await api<{ unlinks_left: number }>(`/api/v1/me/devices/${target}/unlink`, {
        method: "POST",
        body: { password },
      });
      setMessage({
        kind: "ok",
        text: `Device removed. You can remove ${r.unlinks_left} more this month.`,
      });
      setTarget(null);
      setPassword("");
      onChange();
    } catch (err) {
      setMessage({ kind: "error", text: err instanceof ApiError ? err.message : "Couldn't remove the device." });
    } finally {
      setBusy(false);
    }
  };

  return (
    <section id="devices">
      <h2>Devices</h2>
      {devices.length === 0 ? (
        <p className="muted">No desktop apps linked yet. Open the Branch desktop app to link this computer.</p>
      ) : (
        <ul className="devices" data-testid="devices">
          {devices.map((d) => (
            <li key={d.id} className={d.status}>
              <strong>{d.device_name}</strong> <span className="muted">{d.platform}</span>{" "}
              <span className={`badge ${d.status === "active" ? "ok" : "warn"}`}>{d.status}</span>
              <br />
              <small className="muted">Last seen {formatDate(d.last_seen_at)}</small>{" "}
              {d.status === "active" && target !== d.id ? (
                <button type="button" className="link" onClick={() => setTarget(d.id)} data-testid="unlink-start">
                  Unlink
                </button>
              ) : null}
              {target === d.id ? (
                <form className="form inline" onSubmit={unlink}>
                  <label className="field">
                    <span>Confirm your password to unlink “{d.device_name}”</span>
                    <input
                      name="password"
                      type="password"
                      autoComplete="current-password"
                      value={password}
                      onChange={(e) => setPassword(e.target.value)}
                      required
                    />
                  </label>
                  <button type="submit" disabled={busy}>
                    {busy ? "Removing…" : "Unlink device"}
                  </button>
                </form>
              ) : null}
            </li>
          ))}
        </ul>
      )}
      {message ? (
        <Alert kind={message.kind} testId="unlink-result">
          {message.text}
        </Alert>
      ) : null}
      {/* Branch's updates are installed by hand (Branch docs/releases.md). branch://update brings the installed Branch
          forward, which saves the work and starts the download; the page has the download for a new computer. */}
      <h3>Branch for Windows</h3>
      <p>Update Branch on the computer you're using now. It saves your work first.</p>
      <p>
        <a className="button" href="branch://update" data-testid="branch-update">
          Update Branch
        </a>
      </p>
      <p className="muted small">
        Not installed here, or nothing opened?{" "}
        <a href="https://branch.createbegreat.com/desktop/" data-testid="branch-download">
          Download Branch for Windows
        </a>
        .
      </p>
      <p className="muted small" data-testid="offline-note">
        You can remove up to two devices every 30 days. A removed computer that stays offline keeps working until its
        current license expires (at most 14 days). Need more? Email <a href={`mailto:${supportEmail}`}>{supportEmail}</a>.
      </p>
    </section>
  );
}

function Billing({ emailVerified }: { emailVerified: boolean }) {
  const [sub, setSub] = useState<Subscription | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [params] = useSearchParams();

  useEffect(() => {
    api<Subscription>("/api/v1/billing/subscription").then(setSub, () => setSub(null));
  }, []);

  const go = async (path: string, body?: unknown) => {
    setBusy(true);
    setError(null);
    try {
      const r = await api<{ url: string }>(path, { method: "POST", body });
      window.location.assign(r.url);
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "Billing isn't available right now.");
      setBusy(false);
    }
  };

  if (!sub) return <section id="billing" />;
  const live = ["active", "past_due"].includes(sub.subscription_status) && sub.plan_key;
  const tiers = new Map<string, Subscription["plans"]>();
  for (const p of sub.plans) {
    const tier = p.label.split("·")[0]!.trim();
    tiers.set(tier, [...(tiers.get(tier) ?? []), p]);
  }

  return (
    <section id="billing" data-testid="billing">
      <h2>Billing</h2>
      {params.get("done") ? <Alert kind="ok">Thank you! Your plan is being activated.</Alert> : null}
      {error ? <Alert>{error}</Alert> : null}
      {sub.managed_by === "staff" ? (
        <p data-testid="billing-state">Your plan is complimentary and managed by CreateBeGreat.</p>
      ) : !sub.enabled ? (
        <p className="muted" data-testid="billing-state">
          Paid plans open soon. Your trial continues meanwhile.
        </p>
      ) : (
        <>
          <p data-testid="billing-state">
            {live ? (
              <>
                <strong>{sub.plan_label}</strong>
                {sub.cancel_at_period_end && sub.current_period_end
                  ? ` — ends on ${formatDate(sub.current_period_end)}`
                  : sub.current_period_end
                    ? ` — renews on ${formatDate(sub.current_period_end)}`
                    : null}
              </>
            ) : (
              "Choose a plan to keep syncing and using the Assistant after your trial."
            )}
          </p>
          {!live ? (
            <div className="plans">
              {[...tiers.entries()].map(([tier, plans]) => (
                <div key={tier} className="plan">
                  <strong>{tier}</strong>
                  <p className="muted small">
                    {plans[0]!.story_cloud_quota} cloud stories · {plans[0]!.device_seat_limit} computers
                  </p>
                  {plans.map((p) => (
                    <button
                      key={p.key}
                      type="button"
                      disabled={busy || !emailVerified}
                      onClick={() => void go("/api/v1/billing/checkout", { plan: p.key })}
                      data-testid={`choose-${p.key}`}
                    >
                      {p.label.split("·")[1]?.trim() ?? p.label}
                    </button>
                  ))}
                </div>
              ))}
              {!emailVerified ? <p className="muted small">Confirm your email address to choose a plan.</p> : null}
            </div>
          ) : null}
          {sub.has_billing_account ? (
            <button
              type="button"
              className="secondary"
              disabled={busy}
              onClick={() => void go("/api/v1/billing/portal")}
              data-testid="manage-billing"
            >
              Manage billing
            </button>
          ) : null}
        </>
      )}
    </section>
  );
}
