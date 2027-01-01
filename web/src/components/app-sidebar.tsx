"use client";

import { Drawer } from "@heroui/react";
import {
  Activity, AlertTriangle, ArrowLeft, BarChart3, Boxes, Building2, Cpu, Database, Download, Flag,
  FlaskConical, FolderKanban, GitBranch, GitFork, Key, KeyRound, Layers, Library, ListChecks, Menu,
  Plug, Puzzle, Search, Shield, Sparkles, Terminal, User, Users, X, type LucideIcon,
} from "lucide-react";
import Link from "next/link";
import { usePathname, useSearchParams } from "next/navigation";
import { useState } from "react";

import {
  SETTINGS_SECTIONS, sectionVisibleTo, settingsSectionFrom, settingsSectionHref, type SettingsSectionMeta,
} from "@/app/(app)/settings/settings-sections";
import {
  CORE_TASKS_FOLLOW_TARGETS, TASKS_SECTIONS, isCoreTasksSection, tasksSectionHref,
} from "@/app/(app)/tasks/tasks-sections";
import { AnalyticsChoicesButton } from "@/components/analytics-consent";
import { openCommandPalette } from "@/components/command-palette";
import { Button } from "@/components/ui/button";
import { Chip } from "@/components/ui/chip";
import { UserProfileMenu } from "@/components/user-profile-menu";
import { DEFAULT_APP_PATH } from "@/lib/app-path";
import { docsAppRoute, settingsDocsTarget } from "@/lib/docs-targets";
import { roleLabel, useIdentity } from "@/lib/identity";
import { activeTasksChildId, activeTasksTarget, isNavHrefActive, visibleNav } from "@/lib/nav";
import { SITE_NAME } from "@/lib/site";
import { cn } from "@/lib/utils";

const CORE_EXPLORE_HREFS = new Set(["/benchmarks", "/harnesses", "/mcp", "/campaigns"]);
const ACCOUNT_SETTINGS_IDS = new Set(["profile", "credentials", "api-keys"]);
const GROUP_LABEL_CLASS = "px-2.5 pb-1 text-[11px] font-semibold uppercase tracking-[0.06em] text-faint";

const WORKSPACE_ICONS: Readonly<Record<string, LucideIcon>> = {
  benchmarks: FolderKanban, tasks: ListChecks, evals: FlaskConical,
  "eval-library": Library, workflows: GitBranch, refinements: Sparkles,
};
const EXPLORE_ICONS: Readonly<Record<string, LucideIcon>> = {
  "/benchmarks": BarChart3, "/harnesses": Cpu, "/mcp": Plug, "/campaigns": Flag,
};
const SETTINGS_ICONS: Readonly<Record<string, LucideIcon>> = {
  profile: User, credentials: KeyRound, "api-keys": Key, repositories: GitFork, databases: Database,
  organizations: Building2, usage: Activity, "task-orgs": Users, plugins: Puzzle,
  "dataset-imports": Download, "failed-runs": AlertTriangle,
};

/** Classify visible Settings sections into Account, Workspace, and Administration groups. */
export function groupSettingsSections(
  sections: readonly SettingsSectionMeta[],
): readonly { readonly heading: string; readonly items: readonly SettingsSectionMeta[] }[] {
  const account: SettingsSectionMeta[] = [];
  const workspace: SettingsSectionMeta[] = [];
  const administration: SettingsSectionMeta[] = [];
  for (const section of sections) {
    if (ACCOUNT_SETTINGS_IDS.has(section.id)) account.push(section);
    else if (section.audience === "admin" || section.audience === "owner") administration.push(section);
    else workspace.push(section);
  }
  return [
    { heading: "Account", items: account },
    { heading: "Workspace", items: workspace },
    { heading: "Administration", items: administration },
  ].filter(/** Omit groups with no visible sections for the active identity. */ (group) => group.items.length > 0);
}

/** Shared link classes for active and inactive sidebar navigation rows. */
function navLinkClass(active: boolean): string {
  return cn(
    "flex items-center gap-2.5 rounded-lg px-2.5 py-1.5 text-[13px] font-medium transition-colors",
    active
      ? "bg-accent-dim text-accent"
      : "text-muted hover:bg-elev hover:text-text",
  );
}

/** Render the brand icon and lowercase site title linking to the default app path. */
function SidebarBrand({ onNavigate }: { onNavigate?: () => void }) {
  return (
    <Link href={DEFAULT_APP_PATH} onClick={onNavigate} className="group flex min-w-0 items-center gap-2.5 font-semibold tracking-[-0.02em] text-text">
      <span className="grid h-7 w-7 shrink-0 place-items-center rounded-lg border border-accent/40 bg-accent-dim text-accent transition-transform group-hover:-rotate-3">
        <Boxes size={14} strokeWidth={2.2} aria-hidden="true" />
      </span>
      <span className="truncate text-[14px]">{SITE_NAME.toLowerCase()}</span>
    </Link>
  );
}

/** Render one sidebar destination link with an icon, active state, and optional Follow target. */
function SidebarLink({
  href, label, icon: Icon, active, followTarget, onNavigate,
}: {
  href: string; label: string; icon: LucideIcon; active: boolean; followTarget?: string; onNavigate?: () => void;
}) {
  return (
    <Link
      href={href}
      onClick={onNavigate}
      data-docs-follow-target={followTarget}
      aria-current={active ? "page" : undefined}
      className={navLinkClass(active)}
    >
      <Icon size={15} strokeWidth={1.75} aria-hidden="true" className="shrink-0" />
      <span className="truncate">{label}</span>
    </Link>
  );
}

/** Render either the unified app navigation tree or contextual Settings navigation. */
function SidebarContents({ backHref, onNavigate }: { backHref: string; onNavigate?: () => void }) {
  const pathname = usePathname();
  const searchParams = useSearchParams();
  const { identity, capabilities } = useIdentity();

  if (pathname === "/settings" || pathname.startsWith("/settings/")) {
    const activeSection = settingsSectionFrom(searchParams.get("section") ?? undefined);
    const groups = groupSettingsSections(
      SETTINGS_SECTIONS.filter(/** Hide sections outside the viewer's audience. */ (s) => sectionVisibleTo(s.audience, capabilities)),
    );
    return (
      <div className="flex h-full min-h-0 min-w-0 flex-col overflow-clip">
        <div className="flex shrink-0 items-center px-3 pb-2 pt-3"><SidebarBrand onNavigate={onNavigate} /></div>
        <div className="shrink-0 px-2.5 pb-2">
          <Link href={backHref} onClick={onNavigate} className="flex items-center gap-2 rounded-lg px-2.5 py-1.5 text-[13px] font-medium text-muted transition-colors hover:bg-elev hover:text-text">
            <ArrowLeft size={14} aria-hidden="true" className="shrink-0" /><span>Back</span>
          </Link>
        </div>
        <nav aria-label="Settings sections" className="min-h-0 flex-1 space-y-4 overflow-y-auto px-2.5 pb-3">
          {groups.map(/** Render one grouped section list in Settings sidebar mode. */ (group) => (
            <div key={group.heading} className="space-y-0.5">
              <p className={GROUP_LABEL_CLASS}>{group.heading}</p>
              {group.items.map(/** Render one Settings navigation link with its Follow target. */ (each) => (
                <SidebarLink
                  key={each.id}
                  href={settingsSectionHref(each.id)}
                  label={each.label}
                  icon={SETTINGS_ICONS[each.id] ?? Shield}
                  active={activeSection === each.id}
                  followTarget={settingsDocsTarget(each.id)}
                  onNavigate={onNavigate}
                />
              ))}
            </div>
          ))}
        </nav>
        <div className="shrink-0 border-t border-border-soft px-3 py-2">
          <div className="flex items-center justify-between gap-2 pb-1.5">
            <AnalyticsChoicesButton className="text-xs" onOpen={onNavigate} />
            {/* Show the active role without exposing the account ID. */}
            <Chip>{roleLabel(identity.role)}</Chip>
          </div>
          <UserProfileMenu onNavigate={onNavigate} />
        </div>
      </div>
    );
  }

  const tasksState = activeTasksTarget(pathname, searchParams);
  const visibleTasks = TASKS_SECTIONS.filter(/** Hide workspace sections outside the viewer's audience. */ (s) =>
    sectionVisibleTo(s.audience ?? "all", capabilities),
  );
  const coreSections = visibleTasks.filter(/** Select built-in Workspace sections. */ (s) => isCoreTasksSection(s.id));
  const extraSections = visibleTasks.filter(/** Select deployment-supplied sections. */ (s) => !isCoreTasksSection(s.id));
  const navItems = visibleNav(identity, capabilities).filter(/** Settings lives in the account popover. */ (item) => item.href !== "/settings");
  const exploreItems = navItems.filter(/** Select core Explore catalogue links. */ (item) => CORE_EXPLORE_HREFS.has(item.href));
  const extraNavItems = navItems.filter(/** Select deployment-supplied top-level links. */ (item) => !CORE_EXPLORE_HREFS.has(item.href));

  return (
    <div className="flex h-full min-h-0 min-w-0 flex-col overflow-clip">
      <div className="flex shrink-0 items-center px-3 pb-2 pt-3"><SidebarBrand onNavigate={onNavigate} /></div>
      <div className="shrink-0 px-2.5 pb-3">
        <button
          type="button"
          onClick={/** Open the command palette from the sidebar quick jump control. */ () => { onNavigate?.(); openCommandPalette(); }}
          aria-label="Quick jump"
          className="flex w-full items-center justify-between gap-2 rounded-lg border border-border-soft bg-elev/60 px-2.5 py-1.5 text-[12.5px] text-faint transition-colors hover:border-border hover:bg-elev hover:text-text"
        >
          <span className="flex items-center gap-2"><Search size={13} aria-hidden="true" className="shrink-0" /><span>Quick jump…</span></span>
          <kbd className="rounded border border-border-soft bg-panel px-1.5 py-0.5 font-mono text-[10px] text-faint">⌘K</kbd>
        </button>
      </div>
      <nav aria-label="Main navigation" className="min-h-0 flex-1 space-y-4 overflow-y-auto px-2.5 pb-3">
        <div className="space-y-0.5">
          <p className={GROUP_LABEL_CLASS}>Workspace</p>
          {coreSections.map(/** Render one core Workspace destination without count badges. */ (each) => (
            <SidebarLink
              key={each.id}
              href={tasksSectionHref(each.id)}
              label={each.label}
              icon={WORKSPACE_ICONS[each.id] ?? FolderKanban}
              active={tasksState?.section === each.id}
              followTarget={isCoreTasksSection(each.id) ? CORE_TASKS_FOLLOW_TARGETS[each.id] : each.docsFollowTarget}
              onNavigate={onNavigate}
            />
          ))}
        </div>
        <div className="space-y-0.5">
          <p className={GROUP_LABEL_CLASS}>Explore</p>
          {exploreItems.map(/** Render one public catalogue destination. */ (item) => (
            <SidebarLink
              key={item.href}
              href={item.href}
              label={item.label}
              icon={EXPLORE_ICONS[item.href] ?? BarChart3}
              active={isNavHrefActive(item.href, pathname)}
              onNavigate={onNavigate}
            />
          ))}
        </div>
        {extraSections.map(/** Render a deployment section with nested children or a direct link. */ (section) => {
          const sectionActive = tasksState?.section === section.id;
          if (section.children?.length) {
            const activeChild = sectionActive ? activeTasksChildId(section, tasksState.tab) : null;
            return (
              <div key={section.id} className="space-y-0.5">
                <p className={GROUP_LABEL_CLASS}>{section.label}</p>
                {section.children.map(/** Render one child link nested directly under the deployment heading. */ (child) => (
                  <SidebarLink
                    key={child.id}
                    href={child.href}
                    label={child.label}
                    icon={Terminal}
                    active={sectionActive && activeChild === child.id}
                    followTarget={child.docsFollowTarget}
                    onNavigate={onNavigate}
                  />
                ))}
              </div>
            );
          }
          return (
            <div key={section.id} className="space-y-0.5">
              <SidebarLink
                href={tasksSectionHref(section.id)}
                label={section.label}
                icon={Terminal}
                active={sectionActive}
                followTarget={section.docsFollowTarget}
                onNavigate={onNavigate}
              />
            </div>
          );
        })}
        {extraNavItems.length > 0 && (
          <div className="space-y-0.5">
            {extraNavItems.map(/** Render deployment-added top-level routes such as Private probe. */ (item) => (
              <SidebarLink
                key={item.href}
                href={item.href}
                label={item.label}
                icon={Layers}
                active={isNavHrefActive(item.href, pathname)}
                onNavigate={onNavigate}
              />
            ))}
          </div>
        )}
      </nav>
      <div className="shrink-0 border-t border-border-soft px-2 py-2"><UserProfileMenu onNavigate={onNavigate} /></div>
    </div>
  );
}

/** Persistent 240px desktop sidebar and thin 48px mobile header with HeroUI v3 Drawer. */
export function AppSidebar({ inert = false }: { inert?: boolean }) {
  const pathname = usePathname();
  const search = useSearchParams().toString();
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [lastNonSettings, setLastNonSettings] = useState<string>(DEFAULT_APP_PATH);
  const locationKey = `${pathname}?${search}`;
  const [lastLocation, setLastLocation] = useState<string>(locationKey);

  if (lastLocation !== locationKey) {
    setLastLocation(locationKey);
    if (drawerOpen) setDrawerOpen(false);
  }
  const isNonSettings = pathname !== "/settings" && !pathname.startsWith("/settings/");
  const currentAppHref = docsAppRoute(pathname, search);
  if (isNonSettings && lastNonSettings !== currentAppHref) setLastNonSettings(currentAppHref);
  const backHref = isNonSettings ? currentAppHref : lastNonSettings;

  return (
    <>
      <header inert={inert ? true : undefined} className="flex h-12 w-full min-w-0 shrink-0 items-center justify-between gap-2 border-b border-border bg-panel px-3 md:hidden">
        <div className="flex min-w-0 items-center gap-2">
          <Drawer isOpen={drawerOpen} onOpenChange={setDrawerOpen}>
            <Drawer.Trigger data-mobile-nav-trigger aria-label="Open navigation" className="grid h-8 w-8 shrink-0 place-items-center rounded-lg text-muted transition-colors hover:bg-elev hover:text-text">
              <Menu size={18} aria-hidden="true" />
            </Drawer.Trigger>
            <Drawer.Backdrop isDismissable>
              <Drawer.Content placement="left" className="w-[260px] max-w-[85vw] bg-panel p-0 text-text">
                <Drawer.Dialog aria-label="Navigation" className="relative flex h-full min-h-0 min-w-0 flex-col overflow-clip p-0 outline-none">
                  <Button type="button" variant="ghost" size="icon" aria-label="Close navigation" onClick={/** Dismiss the mobile navigation drawer. */ () => setDrawerOpen(false)} className="absolute right-2.5 top-2.5 z-10">
                    <X size={15} aria-hidden="true" />
                  </Button>
                  <SidebarContents backHref={backHref} onNavigate={/** Close the drawer after selecting a link. */ () => setDrawerOpen(false)} />
                </Drawer.Dialog>
              </Drawer.Content>
            </Drawer.Backdrop>
          </Drawer>
          <SidebarBrand />
        </div>
        <Button type="button" variant="ghost" size="icon" onClick={openCommandPalette} aria-label="Open command palette" className="shrink-0">
          <Search size={15} aria-hidden="true" />
        </Button>
      </header>
      <aside aria-label="Sidebar" inert={inert ? true : undefined} className="hidden h-full min-h-0 min-w-0 flex-col overflow-clip border-r border-border bg-bg md:flex">
        <SidebarContents backHref={backHref} />
      </aside>
    </>
  );
}
