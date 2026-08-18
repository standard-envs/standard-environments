"use client";

import Link from "next/link";
import { usePathname } from "next/navigation";
import type { ReactNode } from "react";

import { CommandPalette, openCommandPalette } from "@/components/command-palette";
import { ThemeToggle } from "@/components/theme-toggle";
import { Button } from "@/components/ui/button";
import type { Role } from "@/contracts";
import { useIdentity } from "@/lib/identity";
import { visibleNav } from "@/lib/nav";
import { cn } from "@/lib/utils";

const ROLES: readonly Role[] = ["contributor", "lab", "admin"];

export function AppShell({ children }: { children: ReactNode }) {
  const pathname = usePathname();
  const { identity, capabilities, setRole } = useIdentity();
  const nav = visibleNav(identity, capabilities);

  return (
    <div className="grid h-screen grid-rows-[auto_1fr] overflow-hidden">
      <header className="flex h-[46px] shrink-0 items-center gap-3.5 border-b border-border bg-panel px-3.5">
        <Link href="/tasks" className="flex items-center gap-2 font-semibold tracking-[-0.01em]">
          <span className="h-4 w-4 rounded-[4px] bg-gradient-to-br from-accent to-accent-dim" />
          ge
        </Link>

        <nav className="flex items-center gap-0.5">
          {nav.map((item) => {
            const active = pathname === item.href || pathname.startsWith(`${item.href}/`);
            return (
              <Link
                key={item.href}
                href={item.href}
                className={cn(
                  "rounded-md px-2.5 py-1 text-[13px] font-medium transition-colors duration-100",
                  active ? "bg-elev2 text-text" : "text-muted hover:bg-elev hover:text-text",
                )}
              >
                {item.label}
              </Link>
            );
          })}
        </nav>

        <div className="flex-1" />

        {/* Dev identity switcher (SPEC D2). Flips capabilities live so the
            host's write-stripping is observable without an auth provider. */}
        <div className="flex items-center gap-0.5 rounded-[var(--radius)] border border-border bg-elev p-0.5">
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
        </div>

        <Button variant="ghost" onClick={openCommandPalette}>
          ⌘K
        </Button>
        <ThemeToggle />
      </header>

      <main className="min-h-0 overflow-hidden">{children}</main>
      <CommandPalette />
    </div>
  );
}
