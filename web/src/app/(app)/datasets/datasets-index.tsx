"use client";

import Link from "next/link";

import { UnavailablePanel } from "@/components/unavailable-panel";
import { Chip } from "@/components/ui/chip";
import { useDatasets } from "@/data/hooks";
import { useIdentity } from "@/lib/identity";

/**
 * Every dataset the caller may browse (SPEC §7.1 canonical publications).
 *
 * While `GET /datasets` is absent the list carries one *derived* row for the
 * benchmark corpus, whose task count is the real total from the task index. It
 * is marked as derived on screen and named as a gap below the table, so nobody
 * reads the fallback as provenance.
 */
export function DatasetsIndex() {
  const { identity } = useIdentity();
  const { data, error, isPending } = useDatasets(identity.userId);
  const derived = data?.some((dataset) => dataset.derived) ?? false;

  return (
    <div className="h-full overflow-y-auto">
      <header className="flex h-[37px] items-center gap-3 border-b border-border bg-panel px-3.5">
        <span className="section-label">Datasets</span>
        <div className="flex-1" />
        <span className="font-mono text-[11px] text-faint">
          {data ? `${data.length} datasets` : "—"}
        </span>
      </header>

      {isPending ? (
        <p className="p-4 font-mono text-[11.5px] text-faint">loading…</p>
      ) : error ? (
        <p role="alert" className="p-4 font-mono text-[11.5px] text-err">
          {error.message}
        </p>
      ) : data.length === 0 ? (
        <p className="p-4 font-mono text-[11.5px] text-faint">
          No published datasets are visible.
        </p>
      ) : (
        <table className="w-full border-collapse text-[12.5px]">
          <thead>
            <tr className="border-b border-border-soft text-left">
              {["Dataset", "Version", "Tasks", "Licence", "Source revision"].map(
                (heading) => (
                  <th
                    key={heading}
                    className="section-label px-3.5 py-2 font-semibold"
                  >
                    {heading}
                  </th>
                ),
              )}
            </tr>
          </thead>
          <tbody>
            {data.map((dataset) => (
              <tr
                key={dataset.id}
                className="border-b border-border-soft hover:bg-elev"
              >
                <td className="px-3.5 py-2.5">
                  <Link
                    href={`/datasets/${encodeURIComponent(dataset.id)}`}
                    className="flex items-center gap-2"
                  >
                    <span className="font-mono text-[12px] text-faint">
                      {dataset.org}/
                    </span>
                    <span className="font-mono text-[12.5px] font-medium">
                      {dataset.name}
                    </span>
                    {dataset.derived ? <Chip tone="warn">derived</Chip> : null}
                  </Link>
                </td>
                <td className="px-3.5 py-2.5 font-mono text-[11.5px] text-muted">
                  {dataset.version ?? <span className="text-faint">—</span>}
                </td>
                <td className="px-3.5 py-2.5 font-mono text-[11.5px]">
                  {dataset.taskCount}
                </td>
                <td className="px-3.5 py-2.5 font-mono text-[11.5px] text-muted">
                  {dataset.licenseExpression ?? (
                    <span className="text-faint">—</span>
                  )}
                </td>
                <td className="px-3.5 py-2.5 font-mono text-[11px] text-faint">
                  {dataset.sourceRevision ?? "—"}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}

      {derived ? (
        <UnavailablePanel endpoint="GET /datasets">
          The corpus above is derived from the task index, so its name, version,
          licence, and source revision are blank. This endpoint would list the
          canonical publications themselves, provenance included.
        </UnavailablePanel>
      ) : null}
    </div>
  );
}
