import type { ReactNode } from "react";

import { Chip } from "@/components/ui/chip";
import { cn } from "@/lib/utils";

interface WorkspaceHeaderProps {
  eyebrow: ReactNode;
  title?: string;
  description?: string;
  spec?: string;
  actions?: ReactNode;
  meta?: ReactNode;
  sticky?: boolean;
}

/** A shared command-center masthead: expressive enough for index pages while
 * staying compact enough for data-heavy workbenches. */
export function WorkspaceHeader({
  eyebrow,
  title,
  description,
  spec,
  actions,
  meta,
  sticky = true,
}: WorkspaceHeaderProps) {
  return (
    <header
      className={cn(
        "workspace-header z-20 w-full min-w-0 max-w-full overflow-hidden px-4 py-3 sm:px-5",
        sticky && "sticky top-0",
      )}
    >
      <div className="mx-auto flex w-full min-w-0 max-w-[1440px] flex-wrap items-center gap-x-4 gap-y-3">
        <span className="grid h-9 w-9 shrink-0 place-items-center rounded-xl border border-accent/35 bg-accent-dim font-mono text-sm font-bold text-accent shadow-[0_0_28px_var(--accent-dim)]">
          ◈
        </span>
        <div className="min-w-0 basis-[230px] flex-1">
          <div className="flex flex-wrap items-center gap-2">
            <span className="section-label">{eyebrow}</span>
            {spec ? <Chip>{spec}</Chip> : null}
            {meta}
          </div>
          {title ? (
            <h1 className="mt-0.5 truncate text-[18px] font-semibold tracking-[-0.025em] text-text">
              {title}
            </h1>
          ) : null}
          {description ? (
            <p className="mt-0.5 max-w-3xl text-[12px] leading-relaxed text-muted">
              {description}
            </p>
          ) : null}
        </div>
        {actions ? (
          <div className="ml-auto flex max-w-full shrink-0 flex-wrap items-center justify-end gap-2">
            {actions}
          </div>
        ) : null}
      </div>
    </header>
  );
}
