"use client";

import Link from "next/link";
import { usePathname, useSearchParams } from "next/navigation";
import { useEffect, useLayoutEffect, type ReactNode } from "react";

import { AppSidebar } from "@/components/app-sidebar";
import { CommandPalette } from "@/components/command-palette";
import { DocsDock, isDocsEditorRoute, useDocsNarrow } from "@/components/docs/docs-dock";
import { clearDocsRecovery, setDocsRecoveryIdentity } from "@/components/docs/docs-editor-recovery";
import { Button } from "@/components/ui/button";
import { sendPageView } from "@/data/page-views-client";
import { DEFAULT_APP_PATH } from "@/lib/app-path";
import { useBenchmarkSessionStatus } from "@/lib/benchmark-session";
import { DocsProvider, useDocs } from "@/lib/docs-context";
import { useIdentity } from "@/lib/identity";
import { startNavigation } from "@/lib/page-reads";
import { SITE_NAME } from "@/lib/site";

/** Share documentation state across the persistent sidebar, reader, and app routes. */
export function AppShell({ children }: { children: ReactNode }) {
  const sessionStatus = useBenchmarkSessionStatus();
  if (sessionStatus === "identity-changed") return <AccountRecoveryShell notice="Your account changed in another tab." />;
  return <DocsProvider><ShellContent>{children}</ShellContent></DocsProvider>;
}

/** Keep role-neutral navigation available until the account is reverified. */
export function AccountRecoveryShell({ notice }: { notice: string }) {
  return (
    <div data-app-shell className="app-atmosphere grid h-screen grid-cols-1 grid-rows-[auto_1fr] min-h-0 min-w-0 overflow-clip">
      <header className="flex h-12 items-center gap-4 border-b border-border px-4">
        <Link href={DEFAULT_APP_PATH} prefetch={false}>{SITE_NAME.toLowerCase()}</Link>
        <nav className="flex gap-4">
          <Link href="/tasks" prefetch={false}>My benchmarks</Link>
          <Link href="/benchmarks" prefetch={false}>Benchmarks</Link>
        </nav>
      </header>
      <main className="min-h-0 min-w-0 overflow-y-auto p-4">
        <p role="status" className="text-warn">{notice}</p>
        <Button type="button" className="mt-3" onClick={/** Reverify the account through the normal page load. */ () => window.location.reload()}>Reload</Button>
      </main>
    </div>
  );
}

/** Render the persistent left sidebar shell and its documentation dock. */
function ShellContent({ children }: { children: ReactNode }) {
  const docs = useDocs();
  const pathname = usePathname();
  const narrow = useDocsNarrow();
  const docsModal = docs.open && narrow && !isDocsEditorRoute(pathname);
  const { identity, capabilities } = useIdentity();

  useEffect(/** Scope recovery to the current operator. */ () => {
    setDocsRecoveryIdentity(capabilities.isAdmin ? identity.userId : null);
    return clearDocsRecovery;
  }, [identity.userId, capabilities.isAdmin]);

  // One page view per signed-in page, on first load and on each client navigation.
  useEffect(() => sendPageView(pathname), [pathname]);

  // The page's clock starts in a layout effect, which runs before every page effect, so content already cached is timed.
  const search = useSearchParams().toString();
  useLayoutEffect(() => startNavigation(), [pathname, search]);

  return (
    <div
      data-app-shell
      className="app-atmosphere grid h-screen w-full min-h-0 min-w-0 max-w-full grid-cols-1 grid-rows-[auto_1fr] overflow-clip md:grid-cols-[240px_minmax(0,1fr)] md:grid-rows-1"
    >
      <AppSidebar inert={docsModal} />
      <main className="min-h-0 min-w-0 max-w-full overflow-clip"><DocsDock>{children}</DocsDock></main>
      {!docsModal && <CommandPalette />}
    </div>
  );
}
