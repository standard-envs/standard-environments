"use client";

import { Avatar, Button as HeroButton, Popover, Separator } from "@heroui/react";
import { useQueryClient } from "@tanstack/react-query";
import { BookOpen, ChevronsUpDown, Command, LogOut, Moon, Settings, Sparkles, Sun } from "lucide-react";
import Link from "next/link";
import { useState, type ReactNode } from "react";

import { sectionVisibleTo, type SettingsAudience } from "@/app/(app)/settings/settings-sections";
import { signOutAccount } from "@/app/auth/actions";
import { openCommandPalette } from "@/components/command-palette";
import { clearDocsRecovery } from "@/components/docs/docs-editor-recovery";
import { useProfileDisplayName } from "@/components/profile-gate";
import { EXTRA_USER_MENU_HEADER_SLOTS, EXTRA_USER_MENU_ITEMS } from "@/components/shell-footer-extensions";
import { ROLES } from "@/contracts";
import { clearBenchmarkSession } from "@/lib/benchmark-session";
import { useDocs } from "@/lib/docs-context";
import { roleLabel, useIdentity } from "@/lib/identity";
import { cn } from "@/lib/utils";

const THEME_STORAGE_KEY = "ge.theme";
const MENU_ITEM_CLASS = "flex w-full items-center justify-between gap-2 rounded-lg px-2.5 py-2 text-left text-[13px] font-medium text-muted transition-colors hover:bg-elev hover:text-text";

/** Header actions can close the account menu and mobile drawer on navigation. */
export interface UserMenuHeaderSlotProps {
  readonly onNavigate?: () => void;
}

/** Optional navigation link appended inside the bottom-left user profile popover. */
export interface UserMenuExtensionItem {
  readonly id: string;
  readonly label: string;
  readonly href: string;
  readonly audience?: SettingsAudience;
  readonly icon?: ReactNode;
  readonly detail?: ReactNode;
}

/** Derive 1-2 uppercase initials for the account avatar fallback. */
function initialsFor(name: string): string {
  const parts = name.trim().split(/[\s@._-]+/).filter(Boolean);
  if (parts.length === 0) return "?";
  if (parts.length === 1) return parts[0]!.slice(0, 2).toUpperCase();
  return `${parts[0]![0] ?? ""}${parts[parts.length - 1]![0] ?? ""}`.toUpperCase();
}

/** Read the active theme directly from the document root attribute. */
function readTheme(): "light" | "dark" {
  return typeof document !== "undefined" && document.documentElement.dataset.theme === "light" ? "light" : "dark";
}

/** Apply *next* theme to the document root and persist it when storage allows. */
function applyTheme(next: "light" | "dark"): void {
  document.documentElement.dataset.theme = next;
  try { window.localStorage.setItem(THEME_STORAGE_KEY, next); } catch { /* private mode */ }
}

/** Bottom-left user account row and HeroUI v3 popover with settings, theme, docs, and sign-out. */
export function UserProfileMenu({ onNavigate }: { onNavigate?: () => void }) {
  const queryClient = useQueryClient();
  const docs = useDocs();
  const { identity, capabilities, setRole, isDevelopment } = useIdentity();
  const profileName = useProfileDisplayName();
  const [open, setOpen] = useState(false);
  const [theme, setTheme] = useState<"light" | "dark">("dark");

  const displayName = profileName || identity.displayName || identity.email || "Account";
  const subtitle = identity.email || (isDevelopment !== false ? roleLabel(identity.role) : undefined);
  const visibleExtraItems = EXTRA_USER_MENU_ITEMS.filter(/** Hide items outside the viewer's audience. */ (item) => sectionVisibleTo(item.audience ?? "all", capabilities));

  /** Sync theme state from DOM whenever the popover opens. */
  function handleOpenChange(next: boolean): void { if (next) setTheme(readTheme()); setOpen(next); }
  /** Close the popover and optional enclosing mobile drawer after selecting an action. */
  function closeAll(): void { setOpen(false); onNavigate?.(); }
  /** Switch between light and dark themes and persist the selection. */
  function selectTheme(next: "light" | "dark"): void { setTheme(next); applyTheme(next); }
  /** Clear private caches and invoke signOutAccount (production overlay replaces the dev no-op stub). */
  async function handleSignOut(): Promise<void> { clearDocsRecovery(); clearBenchmarkSession(queryClient); await signOutAccount(); closeAll(); }

  return (
    <Popover isOpen={open} onOpenChange={handleOpenChange}>
      {/* HeroUI v3 Popover wraps React Aria DialogTrigger, wiring a direct HeroButton child without Popover.Trigger (which nests role="button"). */}
      <HeroButton variant="ghost" data-user-menu-trigger className="flex h-auto w-full items-center justify-between gap-2.5 rounded-xl px-2 py-2 text-left transition-colors hover:bg-elev data-[pressed=true]:scale-100">
        <span className="flex min-w-0 flex-1 items-center gap-2.5">
          <Avatar size="sm" aria-hidden="true" className="shrink-0">
            <Avatar.Fallback className="bg-accent-dim text-[11px] font-semibold text-accent">{initialsFor(displayName)}</Avatar.Fallback>
          </Avatar>
          <span className="flex min-w-0 flex-1 flex-col leading-tight">
            <span className="truncate text-[13px] font-medium text-text">{displayName}</span>
            {subtitle ? <span className="truncate text-[11px] text-faint">{subtitle}</span> : null}
          </span>
        </span>
        <ChevronsUpDown size={14} aria-hidden="true" className="shrink-0 text-faint" />
      </HeroButton>

      <Popover.Content placement="top start" offset={8} className="w-[224px] rounded-xl border border-border bg-panel p-1.5 text-text shadow-xl">
        <Popover.Dialog aria-label="Account menu" className="flex flex-col gap-0.5 outline-none">
          {EXTRA_USER_MENU_HEADER_SLOTS.length > 0 && (
            <>
              <div className="peer flex flex-col gap-1 px-1 py-1 empty:hidden">
                {EXTRA_USER_MENU_HEADER_SLOTS.map(/** Render each deployment header slot. */ (Slot, i) => <Slot key={i} onNavigate={closeAll} />)}
              </div>
              <Separator className="my-1 bg-border-soft peer-empty:hidden" />
            </>
          )}
          <Link href="/settings" onClick={closeAll} className={MENU_ITEM_CLASS}>
            <span className="flex items-center gap-2.5"><Settings size={15} aria-hidden="true" className="shrink-0" /><span>Settings</span></span>
          </Link>
          {visibleExtraItems.map(/** Render each optional deployment menu link after Settings. */ (item) => (
            <Link key={item.id} href={item.href} onClick={closeAll} className={MENU_ITEM_CLASS}>
              <span className="flex shrink-0 items-center gap-2.5">{item.icon}<span className="truncate">{item.label}</span></span>
              {item.detail ? <span className="truncate text-[11px] text-faint empty:hidden">{item.detail}</span> : null}
            </Link>
          ))}
          <div className="flex items-center justify-between gap-2 rounded-lg px-2.5 py-1.5 text-[13px] font-medium text-muted">
            <span className="flex items-center gap-2.5">
              {theme === "light" ? <Sun size={15} aria-hidden="true" className="shrink-0" /> : <Moon size={15} aria-hidden="true" className="shrink-0" />}
              <span>Theme</span>
            </span>
            <div role="group" aria-label="Theme" className="inline-flex items-center gap-0.5 rounded-full border border-border bg-elev p-0.5">
              <button type="button" aria-label="Light theme" aria-pressed={theme === "light"} onClick={/** Switch to light mode. */ () => selectTheme("light")} className={cn("grid h-6 w-6 place-items-center rounded-full transition-colors", theme === "light" ? "bg-panel text-accent shadow-xs" : "text-faint hover:text-text")}><Sun size={12} aria-hidden="true" /></button>
              <button type="button" aria-label="Dark theme" aria-pressed={theme === "dark"} onClick={/** Switch to dark mode. */ () => selectTheme("dark")} className={cn("grid h-6 w-6 place-items-center rounded-full transition-colors", theme === "dark" ? "bg-panel text-accent shadow-xs" : "text-faint hover:text-text")}><Moon size={12} aria-hidden="true" /></button>
            </div>
          </div>
          <button type="button" aria-label={docs.open ? "Close documentation" : "Open documentation"} aria-expanded={docs.open} onClick={/** Toggle the documentation dock. */ () => { closeAll(); docs.setOpen(!docs.open); }} className={MENU_ITEM_CLASS}>
            <span className="flex items-center gap-2.5"><BookOpen size={15} aria-hidden="true" className="shrink-0" /><span>Docs</span></span>
            {docs.open ? <span className="text-[11px] text-accent">Open</span> : null}
          </button>
          <button type="button" aria-label="Open command palette" onClick={/** Open the keyboard command palette. */ () => { closeAll(); openCommandPalette(); }} className={MENU_ITEM_CLASS}>
            <span className="flex items-center gap-2.5"><Command size={15} aria-hidden="true" className="shrink-0" /><span>Command palette</span></span>
            <kbd className="rounded border border-border bg-elev px-1.5 py-0.5 font-mono text-[10px] text-faint">⌘K</kbd>
          </button>
          {isDevelopment !== false && (
            <>
              <Separator className="my-1 bg-border-soft" />
              <div className="px-2 py-1">
                <div className="mb-1.5 flex items-center gap-1.5 text-[11px] font-medium text-faint">
                  <Sparkles size={11} aria-hidden="true" className="text-accent" /><span>Dev role</span>
                </div>
                <div role="group" aria-label="Switch identity role" className="grid grid-cols-2 gap-1">
                  {ROLES.map(/** Render one local dev identity role switch button. */ (role) => (
                    <button key={role} type="button" onClick={/** Switch the local development identity role. */ () => setRole(role)} aria-pressed={identity.role === role} className={cn("rounded-md px-2 py-1 font-mono text-[11px] transition-colors", identity.role === role ? "bg-accent-dim text-accent" : "bg-elev/60 text-faint hover:bg-elev hover:text-text")}>
                      {role}
                    </button>
                  ))}
                </div>
              </div>
            </>
          )}
          {isDevelopment === false && (
            <>
              <Separator className="my-1 bg-border-soft" />
              <form action={handleSignOut}>
                <button type="submit" className="flex w-full items-center gap-2.5 rounded-lg px-2.5 py-2 text-left text-[13px] font-medium text-err transition-colors hover:bg-err-dim">
                  <LogOut size={15} aria-hidden="true" className="shrink-0" /><span>Sign out</span>
                </button>
              </form>
            </>
          )}
        </Popover.Dialog>
      </Popover.Content>
    </Popover>
  );
}
