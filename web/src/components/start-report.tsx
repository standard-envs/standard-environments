import type { ReactNode } from "react";

import type { GateStart } from "@/contracts";

const NOT_KEPT = "Last lines only; the rest is not kept.";

/** What a run's start did: its containers, the step before the agents and the files for
 * the grader. */
export function StartReport({ start }: { start: GateStart }) {
  const { containers, startup, collectors, missingFiles } = start;
  return (
    <div className="space-y-3 text-left font-mono text-[11px]">
      <Part title="Containers" empty={containers.length === 0}>
        {containers.map((row) => (
          <Item
            key={`${row.grader}-${row.service}`}
            name={row.grader ? `${row.service} (grader)` : row.service}
            ok={row.up}
            status={containerStatus(row)}
            log={row.log}
            note={NOT_KEPT}
          />
        ))}
      </Part>
      <Part title="Before the agents" empty={!startup}>
        {startup ? (
          <Item
            name="start-up step"
            ok={startup.passed}
            status={startup.passed ? "passed" : (startup.error ?? "failed")}
            log={startup.log}
            note={NOT_KEPT}
          />
        ) : null}
      </Part>
      <Part title="Files for the grader" empty={!collectors.length && !missingFiles.length}>
        {collectors.map((row, index) => (
          <Item
            key={index}
            name={`${row.service}: ${row.command}`}
            ok={!row.error && row.exitCode === 0}
            status={row.error ?? `exit ${row.exitCode}`}
            log={row.log}
            note={row.error ? NOT_KEPT : "Last lines only; the whole output is in the trial's trial.log."}
          />
        ))}
        {missingFiles.map((path) => (
          <Item key={path} name={path} ok={false} status="missing" log={[]} note="" />
        ))}
      </Part>
    </div>
  );
}

/** A container's state in words. */
function containerStatus(row: GateStart["containers"][number]) {
  if (row.up) return row.health === "healthy" ? "healthy" : row.state === "exited" ? "finished" : "started";
  const exit = row.state === "exited" ? `exit ${row.exitCode}` : "";
  return [row.state, row.health, exit].filter(Boolean).join(", ");
}

/** One named part of the start, saying so when nothing was recorded for it. */
function Part({ title, empty, children }: { title: string; empty: boolean; children: ReactNode }) {
  return (
    <section aria-label={title} className="space-y-1">
      <h4 className="section-label">{title}</h4>
      {empty ? <p className="text-faint">Nothing recorded</p> : children}
    </section>
  );
}

/** One line of a part, with the last output lines under a failed one. */
function Item({
  name,
  ok,
  status,
  log,
  note,
}: {
  name: string;
  ok: boolean;
  status: string;
  log: readonly string[];
  note: string;
}) {
  return (
    <div>
      <div className="flex justify-between gap-3">
        <span className="min-w-0 break-all text-text">{name}</span>
        <span className={ok ? "text-ok" : "text-err"}>{status}</span>
      </div>
      {!ok && log.length ? (
        <>
          <p className="mt-1 text-faint">{note}</p>
          <pre className="max-h-48 overflow-auto whitespace-pre-wrap break-words rounded border border-border bg-bg p-2 text-muted">
            {log.join("\n")}
          </pre>
        </>
      ) : null}
    </div>
  );
}
