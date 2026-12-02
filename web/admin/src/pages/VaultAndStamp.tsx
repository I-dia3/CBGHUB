import { type ActionOut, api, type UserDetail } from "../api";
import { type ConfirmSpec, StatusBadge, when } from "../components/ui";

function bytes(n: number): string {
  if (n < 1024) return `${n} B`;
  const units = ["KB", "MB", "GB", "TB"];
  let v = n / 1024;
  let i = 0;
  while (v >= 1024 && i < units.length - 1) {
    v /= 1024;
    i++;
  }
  return `${v.toFixed(1)} ${units[i]}`;
}

/** Phase 02: counts/sizes only (staff never see titles, paths or content) + stamp key history. */
export function VaultAndStamp({
  d,
  open,
  setDetail,
}: {
  d: UserDetail;
  open: (spec: ConfirmSpec) => void;
  setDetail: (detail: UserDetail) => void;
}) {
  const v = d.vault;
  const run = (path: string, body: Record<string, unknown>) => async (reason: string) => {
    const out = await api<ActionOut>(path, { method: "POST", body: { ...body, reason, expected_version: d.version } });
    setDetail(out.user);
    return out.audit;
  };

  return (
    <div className="panel">
      <h2>Cloud vault</h2>
      {v ? (
        <dl className="facts" data-testid="vault-summary">
          <dt>Cloud projects</dt>
          <dd data-testid="vault-projects">{v.projects}</dd>
          <dt>Stories used</dt>
          <dd data-testid="vault-stories">
            {v.stories_used} of {v.story_cloud_quota}
          </dd>
          <dt>Storage</dt>
          <dd>{bytes(v.bytes_used)}</dd>
          <dt>Revisions kept</dt>
          <dd>{v.revisions}</dd>
          <dt>Last sync</dt>
          <dd>{when(v.last_sync_at)}</dd>
        </dl>
      ) : null}
      <p className="muted small">Staff never see project titles, file names or content.</p>

      <h2>Creator Stamp signing keys</h2>
      <table className="grid" data-testid="stamp-keys">
        <thead>
          <tr>
            <th>Key</th>
            <th>Status</th>
            <th>Valid from</th>
            <th>Retired</th>
            <th>Compromised from</th>
            <th>Fingerprint</th>
            <th />
          </tr>
        </thead>
        <tbody>
          {d.stamp_keys.map((k) => (
            <tr key={k.key_number}>
              <td>#{k.key_number}</td>
              <td>
                <StatusBadge value={k.status} />
              </td>
              <td>{when(k.valid_from)}</td>
              <td>{when(k.retired_at)}</td>
              <td>{when(k.compromised_at)}</td>
              <td>
                <code>{k.public_key_fingerprint}</code>
              </td>
              <td>
                {d.can_mark_compromised && k.status !== "compromised" ? (
                  <button
                    type="button"
                    className="danger small"
                    onClick={() =>
                      open({
                        title: `Mark key #${k.key_number} compromised?`,
                        description: (
                          <p>
                            Signatures made with this key from now on are flagged in the public registry. If it is the
                            active key, a new key is issued immediately. Files signed earlier stay valid.
                          </p>
                        ),
                        confirmLabel: "Mark compromised",
                        danger: true,
                        run: run(`/users/${d.user.id}/stamp/compromise`, { key_number: k.key_number }),
                      })
                    }
                  >
                    Mark compromised
                  </button>
                ) : null}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
      <div className="toolbar">
        {d.can_rotate_stamp ? (
          <button
            type="button"
            onClick={() =>
              open({
                title: "Rotate this customer's signing key?",
                description: <p>The active key is retired and a new one issued. Previously signed files stay valid.</p>,
                confirmLabel: "Rotate key",
                run: run(`/users/${d.user.id}/stamp/rotate`, {}),
              })
            }
          >
            Rotate signing key
          </button>
        ) : (
          <span className="muted small">Your role can't change signing keys.</span>
        )}
      </div>
    </div>
  );
}
