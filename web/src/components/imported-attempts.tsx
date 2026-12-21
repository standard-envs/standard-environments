import Link from "next/link";
import type { ImportedAttempt } from "@/data/runs-client";

/** Count a regrade against the execution that produced its evidence. */
export function historyGroups(items: readonly ImportedAttempt[]) {
  const groups = new Map<string, ImportedAttempt[]>();
  for (const item of items) {
    const key = item.comparison ?? item.source_trial_id ?? item.trial_id;
    const group = groups.get(key) ?? [];
    group.push(item);
    groups.set(key, group);
  }
  return [...groups.entries()];
}

/** Keep missing grades distinct from measured zeroes. */
function points(row: ImportedAttempt) {
  return row.earned === null ? "—" : `${Number(row.earned.toFixed(2))}/${row.available}`;
}

/** Expand a configuration into its individual attempts and original evidence. */
export function ImportedAttempts({ items }: { items: readonly ImportedAttempt[] }) {
  if (!items.length) return null;
  return <div className="grid gap-2">
    <h4 className="section-label">Imported history</h4>
    {historyGroups(items).map(([key, rows]) => {
      const best = rows.reduce((a, b) => (b.earned ?? -1) > (a.earned ?? -1) ? b : a);
      const rounds = new Set(rows.map((row) => row.source_trial_id ?? row.trial_id)).size;
      const label = best.version !== null ? `v${best.version}` : best.executed?.slice(7, 15) ?? "Version unknown";
      return <details key={key} className="border-b border-border py-2">
        <summary className="cursor-pointer text-text">
          <span className="inline-flex flex-wrap items-baseline gap-x-4 gap-y-1">
            <span title={best.executed ?? undefined}>{label}</span>
            <span>{best.models.join(", ") || best.agent}</span>
            <span>{best.comparison ? `${rounds} ${rounds === 1 ? "round" : "rounds"}` : best.status}</span>
            <strong>{points(best)}</strong>
            {Object.entries(best.pass_at_k).map(([k, rate]) =>
              <span key={k}>pass@{k} {(100 * rate).toFixed(2)}%</span>)}
          </span>
        </summary>
        {rows.map((row) => <div className="flex flex-wrap gap-x-4 py-1 pl-4 text-muted" key={row.trial_id}>
          <Link className="text-accent hover:underline" href={`/trials/${row.trial_id}`}>{row.status} · {points(row)}</Link>
          {row.source_trial_id && <Link className="text-accent hover:underline" href={`/trials/${row.source_trial_id}`}>Original trial</Link>}
          {row.started_at && <time dateTime={row.started_at}>{new Date(row.started_at).toLocaleString()}</time>}
          {row.revision && <span title={row.revision}>Imported from {row.revision.slice(0, 8)}</span>}
          {row.grader && row.grader !== row.executed && <span title={row.grader}>Grader {row.grader.slice(7, 15)}</span>}
          {row.cost_usd !== null && <span>${row.cost_usd.toFixed(4)}</span>}
          {!!row.unpriced && <span>{row.unpriced} unpriced requests</span>}
        </div>)}
      </details>;
    })}
  </div>;
}
