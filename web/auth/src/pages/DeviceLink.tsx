import { useEffect, useMemo, useState } from "react";
import { Link, useLocation, useSearchParams } from "react-router";

import { api, ApiError, getMeOrNull, type Me } from "../api";
import { Alert, formatDate, Shell } from "../ui";

declare global {
  interface Window {
    /** E2E seam: when set (via Playwright addInitScript) the deep link is handed
     * to it instead of navigating. Harmless in production (never set). */
    __CBG_DEEPLINK_HOOK__?: (url: string) => void;
  }
}

const REQUIRED = ["app", "code_challenge", "state", "device_id_hash", "device_name", "platform", "redirect_uri"] as const;

function launch(url: string) {
  if (typeof window.__CBG_DEEPLINK_HOOK__ === "function") window.__CBG_DEEPLINK_HOOK__(url);
  else window.location.assign(url);
}

/** Desktop install & device-lock flow, browser half (spec §4.2 steps 2–6). */
export function DeviceLink() {
  const [params] = useSearchParams();
  const location = useLocation();
  const [me, setMe] = useState<Me | null | undefined>(undefined);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<ApiError | null>(null);
  const [launched, setLaunched] = useState<string | null>(null);

  const missing = useMemo(() => REQUIRED.filter((k) => !params.get(k)), [params]);
  const here = `${location.pathname}${location.search}`;

  useEffect(() => {
    getMeOrNull().then(setMe, () => setMe(null));
  }, []);

  if (missing.length > 0) {
    return (
      <Shell title="Link a device">
        <Alert testId="device-link-invalid">
          This link is incomplete. Start again from the CreateBeGreat desktop app.
        </Alert>
      </Shell>
    );
  }
  const deviceName = params.get("device_name") ?? "";
  const platform = params.get("platform") ?? "";

  if (me === undefined) return <Shell title="Link a device">{<p className="muted">Loading…</p>}</Shell>;
  if (me === null) {
    const next = encodeURIComponent(here);
    return (
      <Shell title="Sign in to link this computer">
        <p className="lede">
          <strong>{deviceName}</strong> ({platform}) wants to use your CreateBeGreat account.
        </p>
        <p className="links stacked">
          <Link className="button" to={`/auth/sign-in?next=${next}`}>
            Sign in
          </Link>
          <Link to={`/auth/sign-up?next=${next}`}>New here? Create an account</Link>
        </p>
      </Shell>
    );
  }

  const authorize = async () => {
    setBusy(true);
    setError(null);
    try {
      const out = await api<{ redirect_to: string }>("/api/v1/device/authorize", {
        method: "POST",
        body: {
          app_id: params.get("app"),
          redirect_uri: params.get("redirect_uri"),
          code_challenge: params.get("code_challenge"),
          code_challenge_method: "S256",
          device_id_hash: params.get("device_id_hash"),
          device_name: deviceName,
          platform,
          state: params.get("state"),
        },
      });
      setLaunched(out.redirect_to);
      launch(out.redirect_to);
    } catch (e) {
      setError(e instanceof ApiError ? e : new ApiError(0, { code: "network_error", message: "Network error." }));
    } finally {
      setBusy(false);
    }
  };

  if (launched) {
    return (
      <Shell title="Return to the app">
        <Alert kind="ok" testId="device-link-done">
          {deviceName} is being linked. You can close this tab and return to the app.
        </Alert>
        <p className="muted small">
          Nothing happened? <a href={launched}>Open the app again</a>.
        </p>
      </Shell>
    );
  }

  return (
    <Shell title="Link this computer">
      <p className="lede">
        Signed in as <strong>{me.user.email}</strong>. Link <strong>{deviceName}</strong> ({platform}) to your account?
      </p>
      {error ? <DeviceLinkError error={error} supportEmail={me.support_email} /> : null}
      <button type="button" onClick={authorize} disabled={busy} data-testid="link-device">
        {busy ? "Linking…" : "Link device"}
      </button>
    </Shell>
  );
}

function DeviceLinkError({ error, supportEmail }: { error: ApiError; supportEmail: string }) {
  if (error.code === "seat_limit_reached") {
    return (
      <Alert testId="seat-limit">
        <strong>All of your device seats are in use.</strong> Contact{" "}
        <a href={`mailto:${supportEmail}`}>{supportEmail}</a> to free a seat.
        <ul>
          {(error.body.devices ?? []).map((d, i) => (
            <li key={i}>
              {d.device_name} ({d.platform}) — last seen {formatDate(d.last_seen_at)}
            </li>
          ))}
        </ul>
      </Alert>
    );
  }
  if (error.code === "invalid_redirect_uri" || error.code === "invalid_app") {
    return <Alert testId="device-link-refused">This link isn't valid for any CreateBeGreat app, so it was refused.</Alert>;
  }
  if (error.code === "email_unverified") {
    return (
      <Alert testId="email-unverified">
        Confirm your email address first — check your inbox, or resend it from <Link to="/hub">your account</Link>.
      </Alert>
    );
  }
  return (
    <Alert testId="device-link-denied">
      {error.message} <span className="code">({error.code})</span>
    </Alert>
  );
}
