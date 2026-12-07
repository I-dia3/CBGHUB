import { useState } from "react";
import { Link, useNavigate, useSearchParams } from "react-router";

import { api, type AuthOut } from "../api";
import { Alert, Field, Shell, useSubmit } from "../ui";
import { goToReturn, nextParam } from "../next";

export function SignIn() {
  const [params] = useSearchParams();
  const next = nextParam(params.get("next"));
  const navigate = useNavigate();
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const { busy, error, apiError, onSubmit } = useSubmit(async () => {
    const out = await api<AuthOut>("/api/v1/auth/login", { method: "POST", body: { email, password, return_to: next } });
    goToReturn(out.return_to, "/hub", navigate);
  });
  const nextQuery = next ? `?next=${encodeURIComponent(next)}` : "";

  return (
    <Shell title="Sign in">
      {error ? (
        <Alert testId="signin-error">
          {error}
          {apiError?.code === "locked_out" ? <> Contact support@createbegreat.com.</> : null}
        </Alert>
      ) : null}
      <form onSubmit={onSubmit} className="form">
        <Field label="Email" name="email" type="email" autoComplete="email" value={email} onChange={setEmail} />
        <Field
          label="Password"
          name="password"
          type="password"
          autoComplete="current-password"
          value={password}
          onChange={setPassword}
        />
        <button type="submit" disabled={busy}>
          {busy ? "Signing in…" : "Sign in"}
        </button>
      </form>
      <p className="links">
        <Link to={`/auth/sign-up${nextQuery}`}>Create an account</Link>
        <Link to="/auth/forgot-password">Forgot password?</Link>
      </p>
    </Shell>
  );
}
