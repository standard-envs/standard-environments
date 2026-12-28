"use client";

import { usePathname, useSearchParams } from "next/navigation";
import { Suspense, type ReactNode } from "react";

import { TasksNavShell } from "../tasks-nav-shell";
import type { TasksSection } from "../tasks-sections";
import { REFINEMENTS_PLAN_SOURCE } from "./workflow-addresses";

const ROUND_PLAN_PATH = /^\/tasks\/workflows\/[^/]+\/rounds\/[^/]+\/?$/;

/** Select Refinements only for a round plan opened with the single Refinements marker. */
export function activeWorkflowsSection(pathname: string, fromValues: readonly string[]): TasksSection {
  return ROUND_PLAN_PATH.test(pathname) && fromValues.length === 1 && fromValues[0] === REFINEMENTS_PLAN_SOURCE
    ? "refinements"
    : "workflows";
}

/** Read route path and query to highlight Workflows or Refinements inside the shared rail. */
function WorkflowsNavBody({ children }: { children: ReactNode }) {
  const pathname = usePathname();
  const searchParams = useSearchParams();
  const section = activeWorkflowsSection(pathname, searchParams.getAll("from"));
  return (
    <TasksNavShell section={section} scroll={false}>
      {children}
    </TasksNavShell>
  );
}

/** Evaluations rail wrapper for all routes under `/tasks/workflows`. */
export function WorkflowsNavShell({ children }: { children: ReactNode }) {
  return (
    <Suspense fallback={<TasksNavShell section="workflows" scroll={false}>{children}</TasksNavShell>}>
      <WorkflowsNavBody>{children}</WorkflowsNavBody>
    </Suspense>
  );
}
