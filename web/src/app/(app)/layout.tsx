import type { ReactNode } from "react";

import { AppShell } from "@/components/app-shell";

/**
 * One route group for the whole authenticated surface. There is deliberately
 * no `(contributor)` / `(lab)` / `(admin)` sibling — capability flags gate
 * rendering, and there is never a second copy of a page for a second role
 * (SPEC §6.2).
 */
export default function AppLayout({ children }: { children: ReactNode }) {
  return <AppShell>{children}</AppShell>;
}
