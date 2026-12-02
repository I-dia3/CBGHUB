import type { UserDetail } from "../api";

const STATE_LABEL: Record<string, string> = {
  up_to_date: "Up to date",
  updating: "Updating",
  failed: "Failed",
  off: "Excluded by writer",
  empty: "Nothing synced yet",
};

function counts(m: Record<string, number> | undefined): string {
  const entries = Object.entries(m ?? {}).sort(([a], [b]) => a.localeCompare(b));
  return entries.length ? entries.map(([k, v]) => `${k} ${v}`).join(" · ") : "none";
}

/** Phase 03: AI usage counts and search-index status only (D3-15). Never prompts, queries or content. */
export function AiUsage({ d }: { d: UserDetail }) {
  const ai = d.ai;
  if (!ai) return <p className="muted">No AI data.</p>;
  return (
    <div className="panel">
      <h2>AI usage (last 14 days)</h2>
      {ai.usage.length ? (
        <table className="grid" data-testid="ai-usage">
          <thead>
            <tr>
              <th>Day</th>
              <th>Requests</th>
              <th>Input tokens</th>
              <th>Output tokens</th>
              <th>Dropped by guard</th>
              <th>Upstream errors</th>
              <th>Speech characters</th>
              <th>Speech cache hits</th>
              <th>Images</th>
            </tr>
          </thead>
          <tbody>
            {ai.usage.map((u) => (
              <tr key={u.day}>
                <td>{u.day}</td>
                <td data-testid="ai-requests">{u.requests}</td>
                <td>{u.input_tokens}</td>
                <td>{u.output_tokens}</td>
                <td>{u.dropped}</td>
                <td>{u.errors}</td>
                <td data-testid="ai-characters">{u.characters ?? 0}</td>
                <td>{u.cache_hits ?? 0}</td>
                <td data-testid="ai-images">{u.images ?? 0}</td>
              </tr>
            ))}
          </tbody>
        </table>
      ) : (
        <p className="muted" data-testid="ai-usage-empty">
          No AI requests in the last 14 days.
        </p>
      )}

      <h2>Search index</h2>
      {ai.index.length ? (
        <table className="grid" data-testid="ai-index">
          <thead>
            <tr>
              <th>Project</th>
              <th>Kind</th>
              <th>State</th>
              <th>Sources</th>
              <th>Chunks</th>
              <th>Revisions behind</th>
            </tr>
          </thead>
          <tbody>
            {ai.index.map((p, i) => (
              <tr key={i}>
                <td>#{i + 1}</td>
                <td>{p.kind}</td>
                <td data-testid="ai-index-state">{STATE_LABEL[p.state] ?? p.state}</td>
                <td>{p.sources}</td>
                <td data-testid="ai-index-chunks">{p.chunks}</td>
                <td>{p.lag}</td>
              </tr>
            ))}
          </tbody>
        </table>
      ) : (
        <p className="muted">No cloud projects.</p>
      )}
      <h2>Background reviews</h2>
      <dl className="facts" data-testid="ai-background">
        <dt>Jobs</dt>
        <dd data-testid="ai-background-jobs">{counts(ai.background_jobs)}</dd>
        <dt>Results</dt>
        <dd data-testid="ai-background-results">{counts(ai.background_results)}</dd>
        <dt>Speech cache</dt>
        <dd>{Math.round((ai.speech_cache_bytes ?? 0) / 1024)} KB</dd>
      </dl>
      <p className="muted small">
        Staff see counts only: never prompts, questions, excerpts, titles, voices per character, images or content.
      </p>
    </div>
  );
}
