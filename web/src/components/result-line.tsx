import type { ReactNode } from "react";

/** The line above a result list: its count when it has one, then other row content, such as the update time. */
export function ResultLine({ count, children }: { count?: string; children?: ReactNode }) {
  return <div className="my-2 flex flex-wrap items-center gap-3 text-xs text-muted">
    {count ? <span>{count}</span> : null}
    {children}
  </div>;
}
