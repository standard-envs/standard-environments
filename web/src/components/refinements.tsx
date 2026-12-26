"use client";

import { useMarkContent } from "@/lib/page-reads";

/** Evaluations Refinements section; lists broken-down sessions and their plans and builds. */
export function Refinements() {
  useMarkContent(true);
  return (
    <section aria-label="Refinements" className="surface-card mb-4 overflow-hidden">
      <div className="flex flex-wrap items-center gap-2 border-b border-border-soft bg-elev/65 px-4 py-2.5">
        <span className="section-label">Refinements</span>
      </div>
      <div className="space-y-3 p-4">
        <p className="text-[12.5px] text-muted">
          One entry per broken-down session: what you typed and every plan and build made from it.
        </p>
        <p role="status" className="font-mono text-[11px] text-faint">
          No runs yet.
        </p>
      </div>
    </section>
  );
}
