"use client";

import Link from "next/link";
import { usePathname, useSearchParams } from "next/navigation";
import { BookOpen, Boxes, Command, Sparkles } from "lucide-react";
import { useEffect, useLayoutEffect, type ReactNode } from "react";

import { CommandPalette, openCommandPalette } from "@/components/command-palette";
import { ThemeToggle } from "@/components/theme-toggle";
import { Button } from "@/components/ui/button";
import { ROLES } from "@/contracts";
import { DEFAULT_APP_PATH } from "@/lib/app-path";
import { useIdentity } from "@/lib/identity";
import { visibleNav } from "@/lib/nav";
import { cn } from "@/lib/utils";
import { clearBenchmarkSession, useBenchmarkSessionStatus } from "@/lib/benchmark-session";
import { useQueryClient } from "@tanstack/react-query";
import { signOutAccount } from "@/app/auth/actions";
import { DocsProvider, useDocs } from "@/lib/docs-context";
import { DocsDock, isDocsEditorRoute, useDocsNarrow } from "@/components/docs/docs-dock";
import { clearDocsRecovery, setDocsRecoveryIdentity } from "@/components/docs/docs-editor-recovery";
import { sendPageView } from "@/data/page-views-client";
import { startNavigation } from "@/lib/page-reads";
import { SITE_NAME } from "@/lib/site";

/** Share documentation state across the header, reader and app routes. */
export function AppShell({ children }: { children: ReactNode }) {
  const sessionStatus = useBenchmarkSessionStatus();
  if (sessionStatus === "identity-changed") return <AccountRecoveryShell notice="Your account changed in another tab." />;
  return <DocsProvider><ShellContent>{children}</ShellContent></DocsProvider>;
}

/** Keep role-neutral navigation available until the account is reverified. */
export function AccountRecoveryShell({ notice }: { notice: string }) {
  return (
    <div data-app-shell className="app-atmosphere grid h-screen grid-rows-[auto_1fr]">
      <header className="flex h-[62px] items-center gap-4 border-b border-border px-4">
        <Link href={DEFAULT_APP_PATH} prefetch={false}>{SITE_NAME.toLowerCase()}</Link>
        <nav className="flex gap-4"><Link href="/tasks" prefetch={false}>Evaluations</Link><Link href="/benchmarks" prefetch={false}>Benchmarks</Link></nav>
      </header>
      <main className="p-4">
        <p role="status" className="text-warn">{notice}</p>
        <Button type="button" className="mt-3" onClick={/** Reverify the account through the normal page load. */ () => window.location.reload()}>Reload</Button>
      </main>
    </div>
  );
}

/** Render the persistent app navigation and its documentation dock. */
function ShellContent({ children }: { children: ReactNode }) {
  const queryClient = useQueryClient();
  const docs = useDocs();
  const pathname = usePathname();
  const narrow = useDocsNarrow();
  const docsModal = docs.open && narrow && !isDocsEditorRoute(pathname);
  const { identity, capabilities, setRole, isDevelopment } = useIdentity();
  useEffect(/** Scope recovery to the current operator. */ () => {
    setDocsRecoveryIdentity(capabilities.isAdmin ? identity.userId : null);
    return clearDocsRecovery;
  }, [identity.userId, capabilities.isAdmin]);
  const nav = visibleNav(identity, capabilities);
  const nextRole = ROLES[(ROLES.indexOf(identity.role) + 1) % ROLES.length]!;
  // One page view per signed-in page, on first load and on each client navigation.
  useEffect(() => sendPageView(pathname), [pathname]);
  // The page's clock starts in a layout effect, which runs before every page effect, so content already cached is timed.
  const search = useSearchParams().toString();
  useLayoutEffect(() => startNavigation(), [pathname, search]);

  return (
    <div data-app-shell className="app-atmosphere grid h-screen w-full grid-cols-1 min-w-0 max-w-full grid-rows-[auto_1fr] min-h-0 overflow-clip">
      <header inert={docsModal ? true : undefined} className={cn("relative z-30 flex h-[62px] w-full min-w-0 max-w-full shrink-0 items-center gap-2 overflow-hidden border-b border-border bg-panel/80 px-2 backdrop-blur-xl sm:gap-4 sm:px-4", !docs.open && "shadow-[0_12px_36px_color-mix(in_oklab,var(--bg)_62%,transparent)]")}>
        <Link href={DEFAULT_APP_PATH} className="group flex items-center gap-2.5 font-semibold tracking-[-0.02em]">
          <span className="grid h-8 w-8 place-items-center rounded-xl border border-accent/45 bg-accent-dim text-accent shadow-[0_0_26px_var(--accent-dim)] transition-transform group-hover:-rotate-3 group-hover:scale-105">
            <Boxes size={16} strokeWidth={2.2} />
          </span>
          <span className="hidden text-[15px] sm:block">{SITE_NAME.toLowerCase()}</span>
        </Link>

        <nav className="flex h-full min-w-0 flex-1 items-center gap-1 overflow-x-auto overflow-y-hidden">
          {nav.map((item) => {
            const active = pathname === item.href || pathname.startsWith(`${item.href}/`);
            return (
              <Link
                key={item.href}
                href={item.href}
                className={cn(
                  "relative shrink-0 whitespace-nowrap rounded-lg px-2.5 py-1.5 text-[12px] font-medium transition-all duration-150",
                  active
                    ? "bg-accent-dim text-accent shadow-[inset_0_0_0_1px_color-mix(in_oklab,var(--accent)_22%,transparent)]"
                    : "text-muted hover:bg-elev hover:text-text",
                )}
              >
                {item.label}
                {active ? (
                  <span className="absolute inset-x-2 -bottom-[11px] h-px bg-accent shadow-[0_0_10px_var(--accent)]" />
                ) : null}
              </Link>
            );
          })}
        </nav>

        {/* Dev identity switcher (SPEC D2). Flips capabilities live so the
            host's write-stripping is observable without an auth provider. */}
        {isDevelopment !== false && <div className="hidden items-center gap-0.5 rounded-[var(--radius)] border border-border bg-elev/80 p-0.5 lg:flex">
          <Sparkles size={12} className="ml-1.5 text-accent" />
          {ROLES.map((role) => (
            <button
              key={role}
              type="button"
              onClick={() => setRole(role)}
              aria-pressed={identity.role === role}
              className={cn(
                "rounded-[5px] px-2 py-[3px] font-mono text-[11px] transition-colors",
                identity.role === role
                  ? "bg-accent-dim text-accent"
                  : "text-faint hover:text-muted",
              )}
            >
              {role}
            </button>
          ))}
        </div>}

        {isDevelopment !== false && <Button
          variant="ghost"
          size="icon"
          onClick={() => setRole(nextRole)}
          aria-label={`Switch identity role; current role ${identity.role}`}
          title={`Current: ${identity.role}. Switch to ${nextRole}.`}
          className="shrink-0 lg:hidden"
        >
          <Sparkles size={13} />
        </Button>}

        {/* No name here: a person's name shows on the runs and tasks they own. */}
        {isDevelopment === false && <form action={/** Clear private caches and sign out the current account. */ async () => { clearDocsRecovery(); clearBenchmarkSession(queryClient); await signOutAccount(); }} className="shrink-0 text-sm"><button type="submit" className="text-muted">Sign out</button></form>}

        <Button type="button" variant="ghost" size="icon" data-docs-trigger aria-label={docs.open ? "Close documentation" : "Open documentation"} aria-expanded={docs.open} onClick={/** Toggle documentation visibility. */ () => docs.setOpen(!docs.open)} className="shrink-0"><BookOpen size={15} /></Button>
        <Button
          variant="ghost"
          size="icon"
          onClick={openCommandPalette}
          aria-label="Open command palette"
          className="shrink-0"
        >
          <Command size={13} />
        </Button>
        <div className="shrink-0">
          <ThemeToggle />
        </div>
      </header>

      <main className="min-h-0 min-w-0 max-w-full overflow-clip"><DocsDock>{children}</DocsDock></main>
      {!docsModal && <CommandPalette />}
    </div>
  );
}
