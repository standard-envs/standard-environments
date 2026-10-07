"use client";

import Link from "next/link";
import { usePathname } from "next/navigation";
import { Boxes, Command, Sparkles } from "lucide-react";
import type { ReactNode } from "react";

import { CommandPalette, openCommandPalette } from "@/components/command-palette";
import { ThemeToggle } from "@/components/theme-toggle";
import { Button } from "@/components/ui/button";
import { ROLES } from "@/contracts";
import { ownName } from "@/data/profile-client";
import { useProfile } from "@/data/profile-hooks";
import { settingsSectionHref } from "@/app/(app)/settings/settings-sections";
import { DEFAULT_APP_PATH } from "@/lib/app-path";
import { useIdentity } from "@/lib/identity";
import { visibleNav } from "@/lib/nav";
import { cn } from "@/lib/utils";
import { signOutAccount } from "@/app/auth/actions";

export function AppShell({ children }: { children: ReactNode }) {
  const pathname = usePathname();
  const { identity, capabilities, setRole, isDevelopment } = useIdentity();
  const nav = visibleNav(identity, capabilities);
  const own = ownName(useProfile(identity.userId), identity.displayName);
  const nextRole = ROLES[(ROLES.indexOf(identity.role) + 1) % ROLES.length]!;

  return (
    <div className="app-atmosphere grid h-screen w-full min-w-0 max-w-full grid-rows-[auto_1fr] overflow-hidden">
      <header className="relative z-30 flex h-[62px] w-full min-w-0 max-w-full shrink-0 items-center gap-2 overflow-hidden border-b border-border bg-panel/80 px-2 shadow-[0_12px_36px_color-mix(in_oklab,var(--bg)_62%,transparent)] backdrop-blur-xl sm:gap-4 sm:px-4">
        <Link href={DEFAULT_APP_PATH} className="group flex items-center gap-2.5 font-semibold tracking-[-0.02em]">
          <span className="grid h-8 w-8 place-items-center rounded-xl border border-accent/45 bg-accent-dim text-accent shadow-[0_0_26px_var(--accent-dim)] transition-transform group-hover:-rotate-3 group-hover:scale-105">
            <Boxes size={16} strokeWidth={2.2} />
          </span>
          <span className="hidden text-[15px] sm:block">general environments</span>
        </Link>

        <nav className="flex min-w-0 flex-1 items-center gap-1 overflow-x-auto">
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

        {/* The signed-in person, by name. "Add your name" waits for a profile read that
            found none, so it never flashes while the read is pending or has failed. */}
        <div className="flex shrink-0 items-center gap-3 text-sm">
          {own.name || own.known ? (
            <Link href={settingsSectionHref("profile")} className={own.name ? undefined : "text-accent"}>
              {own.name ?? "Add your name"}
            </Link>
          ) : null}
          {isDevelopment === false && <form action={signOutAccount}><button type="submit" className="text-muted">Sign out</button></form>}
        </div>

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

      <main className="min-h-0 min-w-0 max-w-full overflow-hidden">{children}</main>
      <CommandPalette />
    </div>
  );
}
