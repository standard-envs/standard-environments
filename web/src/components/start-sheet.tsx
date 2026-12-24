"use client";

import { useTaskStartSheet } from "@/data/hooks";

/** A task's start sheet: what will start on the site and what is missing, each with its fix. */
export function StartSheet({ taskId, devUserId }: { taskId: string; devUserId: string }) {
  const sheet = useTaskStartSheet(taskId, devUserId);
  if (sheet.error) return <p role="alert" className="text-xs text-fail">The start sheet could not be read: {sheet.error.message}</p>;
  if (!sheet.data) return <p className="text-xs text-muted">Reading the task’s files…</p>;
  return (
    <dl className="divide-y divide-border-soft">
      {sheet.data.map((line, index) => (
        <div key={index} className="grid grid-cols-[minmax(0,9rem)_minmax(0,1fr)] gap-2 py-1.5">
          <dt className="font-mono text-[11px] text-muted">{line.heading}</dt>
          <dd className="whitespace-pre-wrap break-words text-xs">
            {line.text}
            {line.fix ? <p className="mt-0.5 text-warn">Fix: {line.fix}</p> : null}
          </dd>
        </div>
      ))}
    </dl>
  );
}
