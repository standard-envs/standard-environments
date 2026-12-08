import Link from "next/link";
import { ArrowLeft } from "lucide-react";
import { useId, type ReactNode } from "react";

import { cn } from "@/lib/utils";

interface WorkspaceHeaderProps {
  title: string;
  /** A page's fixed blurb: the title's tooltip, also read to assistive tech; text read from the page's own data goes under the header. */
  description?: string;
  actions?: ReactNode;
  meta?: ReactNode;
  sticky?: boolean;
  /** The return destination and the breadcrumb shown beside it. */
  back?: { href: string; breadcrumb: string };
}

/** A shared compact masthead that wraps on a narrow screen: the title with its meta, any back link before them, the actions at the end. */
export function WorkspaceHeader({
  title,
  description,
  actions,
  meta,
  sticky = true,
  back,
}: WorkspaceHeaderProps) {
  const descriptionId = useId();
  return (
    <header
      className={cn(
        "workspace-header z-20 w-full min-w-0 max-w-full overflow-hidden px-4 py-1.5 sm:px-5",
        sticky && "sticky top-0",
      )}
    >
      <div className="mx-auto flex w-full min-w-0 max-w-[1440px] flex-wrap items-center gap-x-4 gap-y-1.5">
        {back ? (
          <>
            <Link href={back.href} aria-label="Back" className="grid h-7 w-7 shrink-0 place-items-center rounded-xl border border-accent/35 bg-accent-dim text-accent shadow-[0_0_28px_var(--accent-dim)] transition-colors hover:bg-accent/20 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-focus">
              <ArrowLeft aria-hidden="true" size={16} />
            </Link>
            <span className="text-sm text-text-muted">{back.breadcrumb}</span>
          </>
        ) : (
          <span className="grid h-7 w-7 shrink-0 place-items-center rounded-xl border border-accent/35 bg-accent-dim font-mono text-sm font-bold text-accent shadow-[0_0_28px_var(--accent-dim)]">
            ◈
          </span>
        )}
        <div className="flex min-w-0 flex-[1_1_230px] flex-wrap items-center gap-x-3">
          {title ? (
            <>
              <h1
                title={description}
                aria-describedby={description ? descriptionId : undefined}
                className="min-w-0 break-words text-base font-semibold tracking-[-0.025em] text-text"
              >
                {title}
              </h1>
              {description ? <span id={descriptionId} className="sr-only">{description}</span> : null}
            </>
          ) : null}
          {meta ? <div className="flex flex-wrap items-center gap-2">{meta}</div> : null}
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
