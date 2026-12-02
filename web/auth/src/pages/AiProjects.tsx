import { useEffect, useState } from "react";

import { api, ApiError } from "../api";
import type { components } from "../../../shared/api/schema";
import { Alert } from "../ui";

type Project = components["schemas"]["ProjectOut"];
type ProjectList = components["schemas"]["ProjectListOut"];

const STATE_LABEL: Record<string, string> = {
  up_to_date: "Search index: up to date",
  updating: "Search index: updating",
  failed: "Search index: will retry",
  off: "Not included in AI",
  empty: "Nothing synced yet",
};

/** Phase 03 (D3-14): every cloud project is indexed for the Assistant unless the writer turns it off. */
export function AiProjects({ entitled }: { entitled: boolean }) {
  const [projects, setProjects] = useState<Project[] | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const load = () => {
    api<ProjectList>("/api/v1/sync/projects").then(
      (r) => setProjects(r.items),
      () => setProjects(null),
    );
  };
  useEffect(load, []);

  const toggle = async (p: Project, field: "ai_index" | "ai_background") => {
    setBusy(p.id);
    setError(null);
    try {
      const updated = await api<Project>(`/api/v1/sync/projects/${p.id}`, {
        method: "PATCH",
        body: { [field]: !p[field] },
      });
      setProjects((xs) => (xs ?? []).map((x) => (x.id === updated.id ? updated : x)));
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "Couldn't change that setting.");
    } finally {
      setBusy(null);
    }
  };

  if (!projects || projects.length === 0) return null;
  return (
    <section data-testid="ai-projects">
      <h2>Assistant & search</h2>
      <p className="muted small">
        Cloud projects are indexed so the Assistant can find passages across every book. Only vectors and positions are
        kept, never your text. Turning a project off deletes its index straight away. Background reviews are off until
        you turn them on: when you complete scenes, the Assistant reviews continuity while you're away.
      </p>
      {error ? <Alert kind="error">{error}</Alert> : null}
      <ul className="devices">
        {projects.map((p) => (
          <li key={p.id} data-testid="ai-project">
            <label className="toggle">
              <input
                type="checkbox"
                checked={p.ai_index}
                disabled={!entitled || busy === p.id}
                onChange={() => void toggle(p, "ai_index")}
                data-testid="ai-include"
              />{" "}
              <strong>{p.title}</strong> — Include in AI
            </label>
            <br />
            <small className="muted" data-testid="ai-state">
              {STATE_LABEL[p.ai_state ?? ""] ?? ""}
            </small>
            {p.ai_index ? (
              <>
                <br />
                <label className="toggle">
                  <input
                    type="checkbox"
                    checked={p.ai_background ?? false}
                    disabled={!entitled || busy === p.id}
                    onChange={() => void toggle(p, "ai_background")}
                    data-testid="ai-background"
                  />{" "}
                  Background reviews
                </label>{" "}
                <small className="muted" data-testid="ai-pending">
                  {p.ai_results_pending ? `${p.ai_results_pending} waiting for your next session` : ""}
                </small>
              </>
            ) : null}
          </li>
        ))}
      </ul>
    </section>
  );
}
