import { useEffect, useState } from "react";
import { Navigate, useNavigate, useSearchParams } from "react-router";

import { api, ApiError, getMeOrNull, type Me } from "../api";
import { Alert, formatDate, Shell } from "../ui";
import { AiProjects } from "./AiProjects";
import { SigningAndCloud } from "./SigningAndCloud";

const STATUS_LABEL: Record<string, string> = {
  active: "Active",
  paused: "Paused",
  frozen: "Frozen",
  locked_out: "Locked",
};

const SUBSCRIPTION_LABEL: Record<string, string> = {
  trial: "Free trial",
  active: "Active subscription",
  past_due: "Payment overdue",
  canceled: "Canceled",
  comped: "Complimentary",
};

/** Account + status page (spec §4.1): profile, Creator Stamp, access state with
 * reason code and support contact, linked devices. */
export function Account() {
  const [me, setMe] = useState<Me | null | undefined>(undefined);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [params] = useSearchParams();
  const navigate = useNavigate();

  useEffect(() => {
    getMeOrNull()
      .then(setMe)
      .catch(() => setError("We couldn't load your account. Try again shortly."));
  }, []);

  if (me === null) return <Navigate to="/sign-in" replace />;
  if (me === undefined)
    return <Shell title="Your account">{error ? <Alert>{error}</Alert> : <p className="muted">Loading…</p>}</Shell>;

  const { user, creator_stamp: stamp, entitlement: ent, devices } = me;
  const signOut = async () => {
    await api("/api/v1/auth/logout", { method: "POST" }).catch(() => undefined);
    navigate("/sign-in");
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
    <Shell title={params.get("welcome") ? `Welcome, ${user.display_name}` : "Your account"}>
      <section className="status" data-testid="account-status" data-code={ent.code ?? "ok"}>
        <h2>Account status</h2>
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
      </section>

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
        <dd>
          {SUBSCRIPTION_LABEL[user.subscription_status] ?? user.subscription_status}
          {user.subscription_status === "trial" ? ` — ends ${formatDate(user.trial_ends_at)}` : null}
        </dd>
        <dt>Creator Stamp</dt>
        <dd>
          <code data-testid="creator-stamp-id">{stamp?.creator_stamp_id ?? "—"}</code>
          {stamp ? <span className="muted"> · signs as “{stamp.pen_name}”</span> : null}
        </dd>
      </dl>
      {notice ? <Alert kind="info">{notice}</Alert> : null}

      <SigningAndCloud entitled={ent.entitled} />

      <AiProjects entitled={ent.entitled} />

      <section>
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
                <small className="muted">Last seen {formatDate(d.last_seen_at)}</small>
              </li>
            ))}
          </ul>
        )}
        <p className="muted small">
          To remove a lost or replaced computer, contact <a href={`mailto:${me.support_email}`}>{me.support_email}</a>.
        </p>
      </section>

      <button type="button" className="secondary" onClick={signOut}>
        Sign out
      </button>
    </Shell>
  );
}
