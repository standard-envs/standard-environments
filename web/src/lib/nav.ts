import type { ModuleCapabilities } from "@/modules/types";
import type { Identity } from "@/contracts";
import { isPublicPath, signInHref } from "@/lib/auth-config";

/**
 * ONE route tree (SPEC §6.2). No role segments, no second copy of a page for
 * a second role — a capability predicate decides what renders in the nav and
 * what a route allows. The predecessor carried 7 role types across 3 scopes
 * driving 9 parallel page trees, with ~40 files existing only to pass a role
 * string around.
 */
export interface NavItem {
  href: string;
  label: string;
  visible: (identity: Identity, capabilities: ModuleCapabilities) => boolean;
}

const always = () => true;

export const NAV: readonly NavItem[] = [
  { href: "/tasks", label: "Tasks", visible: always },
  { href: "/agents", label: "Agents & harnesses", visible: always },
  {
    // The benchmark hierarchy: domains/categories -> benchmarks -> tasks -> runs ->
    // traces. Visible to everyone: the benchmark corpus is
    // readable by every principal (`services/visibility.py`), and browsing it
    // is the point -- gating the entrance to rows the API already hands out
    // would hide the surface without hiding the data.
    href: "/benchmarks",
    label: "Benchmarks",
    visible: always,
  },
  {
    // "Get rid of results and put runs" (principal item 4, ticket 139). Runs
    // are their own destination because a run outlives the workbench that
    // launched it: leaving that page used to lose it, and an errored run
    // vanished entirely. Visible to everyone — the page shows the caller's
    // own runs plus everyone's runs on public tasks, and the server decides
    // which rows those are (`job_visible_to`), so gating the entrance would
    // hide the surface without hiding the data.
    href: "/runs",
    label: "Runs",
    visible: always,
  },
  {
    href: "/catalog",
    label: "Catalog",
    // Customer-visible, never public (VISION_RFC §6).
    visible: (identity, caps) => caps.isAdmin || identity.role === "lab",
  },
  {
    href: "/review",
    label: "Review",
    visible: (_identity, caps) => caps.canReview,
  },
  // No "Bench" entry. The bench was a top-level page listing every trial we
  // hold; it now renders inside the benchmark that owns those trials, as the
  // Runs tab of `/benchmarks/[id]`. "Every benchmark should have that --
  // you can run with whatever model you want, that's the point of the
  // benchmark -- so it is dead weight" (principal ruling, 2026-08-26). That
  // tab reads the live runs API as of ruling 6 (2026-08-27); the snapshot
  // Results view and its leaderboard are retired.
  { href: "/registry", label: "Registry", visible: always },
  {
    href: "/settings",
    label: "Settings",
    // Visible to every identity, including `lab`. A credential belongs to the
    // person who registered it and the server scopes every operation to the
    // caller, so there is no role for whom this page is meaningless -- and a
    // lab user who cannot store their own key is a bug, not a policy.
    visible: always,
  },
];

export function visibleNav(
  identity: Identity,
  capabilities: ModuleCapabilities,
): readonly NavItem[] {
  return NAV.filter((item) => item.visible(identity, capabilities));
}

/** Where a link goes for this identity: a visitor reaches only public paths directly. */
export function navHref(identity: Identity, href: string): string {
  return identity.visitor && !isPublicPath(href) ? signInHref(href) : href;
}

export function homeHref(identity: Identity): string {
  return identity.visitor ? "/benchmarks" : "/tasks";
}
