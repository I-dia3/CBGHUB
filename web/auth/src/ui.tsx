import { type FormEvent, type ReactNode, useState } from "react";

import { ApiError } from "./api";
import lockup from "./img/lockup-on-dark.svg";

export function Shell({ title, children, wide }: { title: string; children: ReactNode; wide?: boolean }) {
  return (
    <div className="shell">
      <header className="brand">
        <a href="/" className="logo">
          <img src={lockup} alt="CreateBeGreat" width={176} height={72} />
        </a>
      </header>
      <main className={wide ? "card wide" : "card"}>
        <h1>{title}</h1>
        {children}
      </main>
      <footer className="foot">One account for every CreateBeGreat app.</footer>
    </div>
  );
}

export function Alert({ kind = "error", children, testId }: { kind?: "error" | "info" | "ok"; children: ReactNode; testId?: string }) {
  return (
    <div className={`alert alert-${kind}`} role={kind === "error" ? "alert" : "status"} data-testid={testId}>
      {children}
    </div>
  );
}

export function Field(props: {
  label: string;
  name: string;
  type?: string;
  autoComplete?: string;
  value: string;
  onChange: (v: string) => void;
  minLength?: number;
  required?: boolean;
  hint?: string;
}) {
  return (
    <label className="field">
      <span>{props.label}</span>
      <input
        name={props.name}
        type={props.type ?? "text"}
        autoComplete={props.autoComplete}
        value={props.value}
        minLength={props.minLength}
        required={props.required ?? true}
        onChange={(e) => props.onChange(e.target.value)}
      />
      {props.hint ? <small>{props.hint}</small> : null}
    </label>
  );
}

/** Submit handler wrapper: busy state + friendly error text. */
export function useSubmit(fn: () => Promise<void>) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [apiError, setApiError] = useState<ApiError | null>(null);
  const onSubmit = async (e: FormEvent) => {
    e.preventDefault();
    setBusy(true);
    setError(null);
    setApiError(null);
    try {
      await fn();
    } catch (err) {
      if (err instanceof ApiError) {
        setApiError(err);
        setError(friendly(err));
      } else {
        setError("Something went wrong. Check your connection and try again.");
      }
    } finally {
      setBusy(false);
    }
  };
  return { busy, error, apiError, onSubmit };
}

export function friendly(e: ApiError): string {
  if (e.code === "validation_error") return "Please check the highlighted fields and try again.";
  if (e.code === "throttled") {
    const mins = Math.max(1, Math.ceil((e.body.retry_after ?? 60) / 60));
    return `Too many sign-in attempts. Try again in about ${mins} minute${mins === 1 ? "" : "s"}.`;
  }
  return e.message;
}

export function hashParam(name: string): string | null {
  return new URLSearchParams(location.hash.replace(/^#/, "")).get(name);
}

export function formatDate(iso: string | null | undefined): string {
  if (!iso) return "—";
  return new Date(iso).toLocaleDateString(undefined, { year: "numeric", month: "short", day: "numeric" });
}
