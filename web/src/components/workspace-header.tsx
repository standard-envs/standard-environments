import type { ReactNode } from "react";

import { cn } from "@/lib/utils";

interface WorkspaceHeaderProps {
  eyebrow?: ReactNode;
  title?: string;
  description?: string;
  actions?: ReactNode;
  meta?: ReactNode;
  sticky?: boolean;
  /** One slim line for full-height workspaces: no eyebrow, title beside its meta. */
  compact?: boolean;
}

/** A shared command-center masthead: expressive enough for index pages while
 * staying compact enough for data-heavy workbenches. */
export function WorkspaceHeader({
  eyebrow,
  title,
  description,
  actions,
  meta,
  sticky = true,
  compact = false,
}: WorkspaceHeaderProps) {
  return (
    <header
      className={cn(
        "workspace-header z-20 w-full min-w-0 max-w-full overflow-hidden px-4 sm:px-5",
        compact ? "py-1.5" : "py-3",
        sticky && "sticky top-0",
      )}
    >
      <div className="mx-auto flex w-full min-w-0 max-w-[1440px] flex-wrap items-center gap-x-4 gap-y-3">
        <span className={cn(
          "grid shrink-0 place-items-center rounded-xl border border-accent/35 bg-accent-dim font-mono text-sm font-bold text-accent shadow-[0_0_28px_var(--accent-dim)]",
          compact ? "h-7 w-7" : "h-9 w-9",
        )}>
          ◈
        </span>
        <div className={cn("min-w-0 basis-[230px] flex-1", compact && "flex flex-wrap items-center gap-x-3")}>
          <div className={cn("flex flex-wrap items-center gap-2", compact && "order-last")}>
            {eyebrow && !compact ? <span className="section-label">{eyebrow}</span> : null}
            {meta}
          </div>
          {title ? (
            <h1 className={cn(
              "break-words font-semibold tracking-[-0.025em] text-text",
              compact ? "text-base" : "mt-0.5 text-[20px]",
            )}>
              {title}
            </h1>
          ) : null}
          {description ? (
            <p className="mt-0.5 max-w-[72ch] text-sm leading-relaxed text-muted">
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
