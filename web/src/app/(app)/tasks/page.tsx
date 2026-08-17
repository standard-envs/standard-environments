"use client";

import Link from "next/link";

import { StateChip } from "@/components/state-chip";
import { useTaskList } from "@/data/hooks";
import { useIdentity } from "@/lib/identity";
import { formatRelative } from "@/lib/utils";

export default function TasksPage() {
  const { data, isPending } = useTaskList();
  const { capabilities } = useIdentity();

  return (
    <div className="h-full overflow-y-auto">
      <header className="flex h-[37px] items-center gap-3 border-b border-border bg-panel px-3.5">
        <span className="section-label">Tasks</span>
        <div className="flex-1" />
        <span className="font-mono text-[11px] text-faint">
          {data ? `${data.length} bundles` : "—"}
        </span>
      </header>

      {isPending ? (
        <p className="p-4 font-mono text-[11.5px] text-faint">loading…</p>
      ) : (
        <table className="w-full border-collapse text-[12.5px]">
          <thead>
            <tr className="border-b border-border-soft text-left">
              {["Task", "Domain", "State", "Criteria", "Last score", "Updated"].map(
                (h) => (
                  <th
                    key={h}
                    className="section-label px-3.5 py-2 font-semibold"
                  >
                    {h}
                  </th>
                ),
              )}
            </tr>
          </thead>
          <tbody>
            {data?.map((task) => (
              <tr
                key={task.id}
                className="border-b border-border-soft hover:bg-elev"
              >
                <td className="px-3.5 py-2.5">
                  <Link href={`/tasks/${task.id}`} className="block">
                    <span className="font-mono text-[12px] text-faint">
                      {task.org}/
                    </span>
                    <span className="font-mono text-[12.5px] font-medium">
                      {task.name}
                    </span>
                    <span className="ml-2 font-mono text-[10.5px] text-faint">
                      v{task.version}
                    </span>
                    <div className="mt-0.5 text-[12px] text-muted">{task.title}</div>
                  </Link>
                </td>
                <td className="px-3.5 py-2.5 font-mono text-[11.5px] text-muted">
                  {task.domain}
                </td>
                <td className="px-3.5 py-2.5">
                  <StateChip state={task.state} />
                </td>
                <td className="px-3.5 py-2.5 font-mono text-[11.5px] text-muted">
                  {task.criteriaCount}
                </td>
                <td className="px-3.5 py-2.5 font-mono text-[11.5px]">
                  {task.lastScore === null ? (
                    <span className="text-faint">—</span>
                  ) : (
                    <span className={task.lastScore >= 0.8 ? "text-ok" : "text-warn"}>
                      {task.lastScore.toFixed(2)}
                    </span>
                  )}
                </td>
                <td className="px-3.5 py-2.5 font-mono text-[11px] text-faint">
                  {formatRelative(task.updatedAt)}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}

      {!capabilities.canWrite ? (
        <p className="px-3.5 py-3 font-mono text-[11px] text-faint">
          Read-only identity — authoring is disabled.
        </p>
      ) : null}
    </div>
  );
}
