import { type FormEvent, useEffect, useState } from "react";

import { api, ApiError } from "../api";
import type { components } from "../../../shared/api/schema";
import { Alert, formatDate } from "../ui";

type Quota = components["schemas"]["QuotaOut"];
type Stamp = components["schemas"]["PublicStampOut"];
type Rotated = components["schemas"]["RotateOut"];

/** Phase 02: cloud story usage and Creator Stamp signing keys (with self-service rotation). */
export function SigningAndCloud({ entitled }: { entitled: boolean }) {
  const [quota, setQuota] = useState<Quota | null>(null);
  const [stamp, setStamp] = useState<Stamp | null>(null);
  const [rotating, setRotating] = useState(false);
  const [password, setPassword] = useState("");
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState<{ kind: "ok" | "error"; text: string } | null>(null);

  const load = () => {
    api<Quota>("/api/v1/sync/quota").then(setQuota, () => setQuota(null));
    api<Stamp>("/api/v1/me/stamp").then(setStamp, () => setStamp(null));
  };
  useEffect(load, []);

  const rotate = async (e: FormEvent) => {
    e.preventDefault();
    setBusy(true);
    setMessage(null);
    try {
      const r = await api<Rotated>("/api/v1/me/stamp/rotate", { method: "POST", body: { password } });
      setMessage({
        kind: "ok",
        text: `You now sign with key ${r.active_key}. Files you signed with key ${r.retired_key} stay valid.`,
      });
      setRotating(false);
      setPassword("");
      load();
    } catch (err) {
      setMessage({ kind: "error", text: err instanceof ApiError ? err.message : "Couldn't rotate the key." });
    } finally {
      setBusy(false);
    }
  };

  return (
    <section data-testid="cloud-and-signing">
      <h2>Cloud & signing</h2>
      {quota ? (
        <p data-testid="cloud-quota">
          Cloud stories: <strong>{quota.stories_used}</strong> of {quota.story_cloud_quota}
          <span className="muted small"> · local-only projects are unlimited</span>
        </p>
      ) : null}
      {stamp ? (
        <>
          <p className="muted small">
            Your Creator Stamp <code>{stamp.creator_stamp_id}</code> never changes. Signing keys can be rotated; files
            signed with older keys stay verifiable.
          </p>
          <ul className="devices" data-testid="stamp-keys">
            {stamp.keys.map((k) => (
              <li key={k.key_number} className={k.status === "active" ? "" : "revoked"}>
                <strong>Key {k.key_number}</strong>{" "}
                <span className={`badge ${k.status === "active" ? "ok" : "warn"}`}>{k.status}</span>
                <br />
                <small className="muted">
                  since {formatDate(k.valid_from)}
                  {k.retired_at ? ` · retired ${formatDate(k.retired_at)}` : ""}
                  {k.compromised_at ? ` · compromised from ${formatDate(k.compromised_at)}` : ""}
                </small>
              </li>
            ))}
          </ul>
        </>
      ) : null}
      {message ? (
        <Alert kind={message.kind} testId="rotate-result">
          {message.text}
        </Alert>
      ) : null}
      {entitled && !rotating ? (
        <button type="button" className="secondary" onClick={() => setRotating(true)} data-testid="rotate-start">
          Rotate signing key
        </button>
      ) : null}
      {rotating ? (
        <form className="form" onSubmit={rotate}>
          <label className="field">
            <span>Confirm your password to rotate your signing key</span>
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
            {busy ? "Rotating…" : "Rotate key"}
          </button>
        </form>
      ) : null}
    </section>
  );
}
