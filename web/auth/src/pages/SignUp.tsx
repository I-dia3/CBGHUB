import { useState } from "react";
import { Link, useNavigate, useSearchParams } from "react-router";

import { api, type AuthOut } from "../api";
import { goToReturn, nextParam } from "../next";
import { Alert, Field, Shell, useSubmit } from "../ui";

export function SignUp() {
  const [params] = useSearchParams();
  const next = nextParam(params.get("next"));
  const navigate = useNavigate();
  const [name, setName] = useState("");
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const { busy, error, onSubmit } = useSubmit(async () => {
    const out = await api<AuthOut>("/api/v1/auth/register", {
      method: "POST",
      body: { email, password, display_name: name, return_to: next },
    });
    goToReturn(out.return_to, "/hub?welcome=1", navigate);
  });

  return (
    <Shell title="Create your CreateBeGreat account">
      <p className="lede">
        Your account works across every CreateBeGreat app and comes with a 14-day trial and your own Creator Stamp.
      </p>
      {error ? <Alert testId="signup-error">{error}</Alert> : null}
      <form onSubmit={onSubmit} className="form">
        <Field label="Name" name="display_name" autoComplete="name" value={name} onChange={setName} />
        <Field label="Email" name="email" type="email" autoComplete="email" value={email} onChange={setEmail} />
        <Field
          label="Password"
          name="password"
          type="password"
          autoComplete="new-password"
          minLength={10}
          value={password}
          onChange={setPassword}
          hint="At least 10 characters."
        />
        <button type="submit" disabled={busy}>
          {busy ? "Creating account…" : "Create account"}
        </button>
      </form>
      <p className="links">
        <Link to={`/auth/sign-in${next ? `?next=${encodeURIComponent(next)}` : ""}`}>Already have an account? Sign in</Link>
      </p>
    </Shell>
  );
}
