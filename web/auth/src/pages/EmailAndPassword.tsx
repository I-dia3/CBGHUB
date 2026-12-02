import { useEffect, useState } from "react";
import { Link } from "react-router";

import { api, ApiError } from "../api";
import { Alert, Field, hashParam, Shell, useSubmit } from "../ui";

export function VerifyEmail() {
  const [state, setState] = useState<"working" | "ok" | "error">("working");
  useEffect(() => {
    const token = hashParam("token");
    if (!token) {
      setState("error");
      return;
    }
    history.replaceState(null, "", location.pathname); // drop the token from the address bar
    api("/api/v1/auth/email/verify", { method: "POST", body: { token } }).then(
      () => setState("ok"),
      () => setState("error"),
    );
  }, []);
  return (
    <Shell title="Confirm your email">
      {state === "working" ? <p className="muted">Confirming…</p> : null}
      {state === "ok" ? (
        <Alert kind="ok" testId="email-verified">
          Thanks — your email address is confirmed. <Link to="/hub">Go to your account</Link>.
        </Alert>
      ) : null}
      {state === "error" ? <Alert>This link is invalid or has expired. Sign in to request a new one.</Alert> : null}
    </Shell>
  );
}

export function ForgotPassword() {
  const [email, setEmail] = useState("");
  const [sent, setSent] = useState(false);
  const { busy, error, onSubmit } = useSubmit(async () => {
    await api("/api/v1/auth/password/forgot", { method: "POST", body: { email } });
    setSent(true);
  });
  return (
    <Shell title="Reset your password">
      {sent ? (
        <Alert kind="ok">If an account exists for {email}, we've emailed a reset link. It expires in 1 hour.</Alert>
      ) : (
        <form onSubmit={onSubmit} className="form">
          {error ? <Alert>{error}</Alert> : null}
          <Field label="Email" name="email" type="email" autoComplete="email" value={email} onChange={setEmail} />
          <button type="submit" disabled={busy}>
            Send reset link
          </button>
        </form>
      )}
      <p className="links">
        <Link to="/auth/sign-in">Back to sign in</Link>
      </p>
    </Shell>
  );
}

export function ResetPassword() {
  const [token] = useState(() => hashParam("token"));
  const [password, setPassword] = useState("");
  const [done, setDone] = useState(false);
  useEffect(() => {
    if (token) history.replaceState(null, "", location.pathname);
  }, [token]);
  const { busy, error, onSubmit } = useSubmit(async () => {
    if (!token) throw new ApiError(400, { code: "invalid_token", message: "This link is invalid or has expired." });
    await api("/api/v1/auth/password/reset", { method: "POST", body: { token, password } });
    setDone(true);
  });
  return (
    <Shell title="Choose a new password">
      {done ? (
        <Alert kind="ok">
          Password updated and all sessions signed out. <Link to="/auth/sign-in">Sign in</Link>.
        </Alert>
      ) : (
        <form onSubmit={onSubmit} className="form">
          {error ? <Alert>{error}</Alert> : null}
          <Field
            label="New password"
            name="password"
            type="password"
            autoComplete="new-password"
            minLength={10}
            value={password}
            onChange={setPassword}
            hint="At least 10 characters."
          />
          <button type="submit" disabled={busy}>
            Update password
          </button>
        </form>
      )}
    </Shell>
  );
}
