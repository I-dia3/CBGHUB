import { type ReactNode, useEffect, useId, useRef, useState } from "react";

import { ApiError, type AuditEntry } from "../api";

export const MIN_REASON = 10;

export function StatusBadge({ value }: { value: string }) {
  return (
    <span className={`badge s-${value}`} data-testid="status-badge">
      {value.replace("_", " ")}
    </span>
  );
}

export function when(iso: string | null | undefined): string {
  if (!iso) return "—";
  return new Date(iso).toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" });
}

/** Before/after diff for an audit entry. */
export function StateDiff({ entry }: { entry: AuditEntry }) {
  const before = entry.before_state ?? {};
  const after = entry.after_state ?? {};
  const keys = [...new Set([...Object.keys(before), ...Object.keys(after)])];
  if (keys.length === 0) return <p className="muted small">No state change recorded.</p>;
  return (
    <table className="diff">
      <thead>
        <tr>
          <th>Field</th>
          <th>Before</th>
          <th>After</th>
        </tr>
      </thead>
      <tbody>
        {keys.map((k) => (
          <tr key={k}>
            <td>{k}</td>
            <td className="before">{fmt(before[k])}</td>
            <td className="after">{fmt(after[k])}</td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}

const fmt = (v: unknown) => (v === undefined ? "" : v === null ? "null" : String(v));

export interface ConfirmSpec {
  title: string;
  description: ReactNode;
  confirmLabel: string;
  danger?: boolean;
  run: (reason: string) => Promise<AuditEntry[]>;
}

/** Every mutation goes through here: required reason (>= 10 chars), then the
 * resulting audit entry is shown back to the staff member. */
export function ConfirmDialog({ spec, onClose }: { spec: ConfirmSpec; onClose: (changed: boolean) => void }) {
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [result, setResult] = useState<AuditEntry[] | null>(null);
  const id = useId();
  const ref = useRef<HTMLTextAreaElement>(null);
  useEffect(() => ref.current?.focus(), []);
  const valid = reason.trim().length >= MIN_REASON;

  const submit = async () => {
    setBusy(true);
    setError(null);
    try {
      setResult(await spec.run(reason.trim()));
    } catch (e) {
      setError(e instanceof ApiError ? `${e.message} (${e.code})` : "Request failed.");
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="backdrop" role="presentation">
      <div className="dialog" role="dialog" aria-modal="true" aria-labelledby={`${id}-t`}>
        <h2 id={`${id}-t`}>{spec.title}</h2>
        {result ? (
          <>
            <p className="ok" data-testid="action-done">
              Done. Recorded in the audit log:
            </p>
            {result.map((e) => (
              <div key={e.id} className="audit-result" data-testid="audit-result">
                <p>
                  <strong>#{e.id}</strong> <code>{e.action}</code> by {e.actor_email} — “{e.reason}”
                </p>
                <StateDiff entry={e} />
              </div>
            ))}
            <div className="actions">
              <button type="button" onClick={() => onClose(true)}>
                Close
              </button>
            </div>
          </>
        ) : (
          <>
            <div className="desc">{spec.description}</div>
            <label className="field" htmlFor={`${id}-r`}>
              <span>Reason (required, recorded in the audit log)</span>
              <textarea
                id={`${id}-r`}
                ref={ref}
                name="reason"
                rows={3}
                value={reason}
                onChange={(e) => setReason(e.target.value)}
                placeholder="e.g. Chargeback dispute, ticket #1234"
              />
              <small className={valid ? "muted" : "warn"}>
                {valid ? "OK" : `At least ${MIN_REASON} characters (${reason.trim().length}/${MIN_REASON})`}
              </small>
            </label>
            {error ? (
              <p className="error" role="alert">
                {error}
              </p>
            ) : null}
            <div className="actions">
              <button type="button" className="secondary" onClick={() => onClose(false)} disabled={busy}>
                Cancel
              </button>
              <button
                type="button"
                className={spec.danger ? "danger" : undefined}
                disabled={!valid || busy}
                onClick={submit}
                data-testid="confirm-action"
              >
                {busy ? "Working…" : spec.confirmLabel}
              </button>
            </div>
          </>
        )}
      </div>
    </div>
  );
}
