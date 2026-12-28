import type { ReactNode } from "react";

import { WorkflowsNavShell } from "./workflows-nav-shell";

/** Keep the Evaluations navigation visible across all Workflows detail routes. */
export default function WorkflowsLayout({ children }: { children: ReactNode }) {
  return <WorkflowsNavShell>{children}</WorkflowsNavShell>;
}
