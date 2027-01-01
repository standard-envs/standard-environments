"use client";

import Link from "next/link";
import { useEffect, useRef, type ReactNode } from "react";

import { useIdentity } from "@/lib/identity";
import { cn } from "@/lib/utils";
import type { ModuleCapabilities } from "@/modules/types";

import { sectionVisibleTo } from "../settings/settings-sections";
import {
  type CoreTasksSection,
  isCoreTasksSection,
  TASKS_SECTIONS,
  tasksSectionHref,
  type TasksSection,
} from "./tasks-sections";

/** Docs follow targets for core Hub sidebar links. */
const SECTION_FOLLOW_TARGETS: Record<CoreTasksSection, string | undefined> = {
  benchmarks: "tasks-custom-benchmarks",
  tasks: "tasks-table",
  evals: "tasks-evals",
  "eval-library": "tasks-eval-library",
  edd: "tasks-edd",
  workflows: "tasks-agent-traces",
  refinements: "tasks-refinements",
};

/** Responsive Hub left rail (`220px` desktop) / mobile strip around a section body. */
export function TasksNavShell({
  section,
  counts,
  capabilities: providedCapabilities,
  scroll = true,
  children,
}: {
  section: TasksSection;
  counts?: Partial<Record<CoreTasksSection, number | undefined>>;
  capabilities?: ModuleCapabilities;
  scroll?: boolean;
  children: ReactNode;
}) {
  const { capabilities: identityCapabilities } = useIdentity();
  const capabilities = providedCapabilities ?? identityCapabilities;
  const activeRef = useRef<HTMLAnchorElement | null>(null);

  useEffect(() => {
    const media = window.matchMedia?.("(max-width: 767px)");
    if (!media) return;
    /** Scroll the active link into view whenever the mobile strip is active. */
    const align = () => {
      if (media.matches) activeRef.current?.scrollIntoView?.({ inline: "nearest", block: "nearest" });
    };
    align();
    media.addEventListener?.("change", align);
    return () => media.removeEventListener?.("change", align);
  }, [section]);

  return (
    <div className="grid h-full min-h-0 min-w-0 grid-cols-1 grid-rows-[auto_1fr] overflow-clip md:grid-cols-[220px_minmax(0,1fr)] md:grid-rows-1">
      <nav
        aria-label="Hub sections"
        className="flex gap-1 overflow-x-auto border-b border-border bg-panel/75 px-3 py-2 md:flex-col md:overflow-x-visible md:overflow-y-auto md:border-b-0 md:border-r md:px-2.5 md:py-3"
      >
        {TASKS_SECTIONS.filter(/** Hide sections the viewer cannot access. */ (each) =>
          sectionVisibleTo(each.audience ?? "all", capabilities),
        ).map(/** Render each visible section with its optional Follow target. */ (each) => {
          const active = section === each.id;
          const count = isCoreTasksSection(each.id) ? counts?.[each.id] : undefined;
          const followTarget = isCoreTasksSection(each.id) ? SECTION_FOLLOW_TARGETS[each.id] : each.docsFollowTarget;
          return (
            // Review finding shown invalid (PR #4253): Links omit `docs`/`docsBlock` like `settings-surface.tsx`;
            // `DocsProvider.restore()` re-attaches them when open on the same path and keeps a closed dock closed.
            <Link
              key={each.id}
              ref={active ? activeRef : undefined}
              href={tasksSectionHref(each.id)}
              data-docs-follow-target={followTarget}
              aria-current={active ? "page" : undefined}
              className={cn(
                "flex shrink-0 items-center justify-between gap-2 whitespace-nowrap rounded-lg px-2.5 py-2 text-[12px] font-medium transition-colors",
                active
                  ? "bg-accent-dim text-accent shadow-[inset_0_0_0_1px_color-mix(in_oklab,var(--accent)_22%,transparent)]"
                  : "text-muted hover:bg-elev hover:text-text",
              )}
            >
              <span className="uppercase tracking-[0.06em]">{each.label}</span>
              {count !== undefined ? (
                <>
                  {" "}
                  <span className="font-mono text-[10.5px] tabular-nums text-faint">{count}</span>
                </>
              ) : null}
            </Link>
          );
        })}
      </nav>

      <div className={cn("min-h-0 min-w-0", scroll ? "overflow-y-auto" : "overflow-clip")}>
        {children}
      </div>
    </div>
  );
}
