import type { ModuleCapabilities } from "@/modules/types";
import type { Identity } from "@/contracts";
import { EXTRA_NAV_ITEMS } from "@/lib/nav-extensions";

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

export const CORE_NAV: readonly NavItem[] = [
  { href: "/tasks", label: "Evaluations", visible: always },
  { href: "/harnesses", label: "Harnesses", visible: always },
  { href: "/mcp", label: "MCP", visible: always },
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
  { href: "/campaigns", label: "Campaigns", visible: always },
  {
    // Kept, and never shown (#2475). RouteStub reads this row, and a missing
    // row would open /review to every identity.
    href: "/review",
    label: "Review",
    visible: () => false,
  },
  // No "Bench" entry. The bench was a top-level page listing every trial we
  // hold; it now renders inside the benchmark that owns those trials, as the
  // Runs tab of `/benchmarks/[id]`. "Every benchmark should have that --
  // you can run with whatever model you want, that's the point of the
  // benchmark -- so it is dead weight" (principal ruling, 2026-08-26). That
  // tab reads the live runs API as of ruling 6 (2026-08-27); the snapshot
  // Results view and its leaderboard are retired.
  // No "Registry" entry: the not-built component registry page was removed (#1791) with no
  // redirect, since its content moved nowhere; /registry 404s as /catalog does since #1335.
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

/** Append private top-level navigation items after core entries without mutating defaults. */
export function composeNav(
  extra: readonly NavItem[],
  base: readonly NavItem[] = CORE_NAV,
): readonly NavItem[] {
  const items = new Map<string, NavItem>();
  for (const item of base) items.set(item.href, item);
  const core = new Set(items.keys());
  for (const item of extra) {
    if (core.has(item.href)) continue;
    const prior = items.get(item.href);
    if (!prior) items.set(item.href, item);
    else if (prior.visible !== item.visible) {
      items.set(item.href, {
        ...prior,
        /** A repeated extension route must satisfy every visibility predicate. */
        visible: (identity, capabilities) => prior.visible(identity, capabilities) && item.visible(identity, capabilities),
      });
    }
  }
  return [...items.values()];
}

/** Active build navigation list used by the shell, command palette, and route stubs. */
export const NAV: readonly NavItem[] = composeNav(EXTRA_NAV_ITEMS);

/** Filter navigation entries to those visible for the active identity and capabilities. */
export function visibleNav(
  identity: Identity,
  capabilities: ModuleCapabilities,
  items: readonly NavItem[] = NAV,
): readonly NavItem[] {
  return items.filter(/** Evaluate each nav entry's visibility predicate. */ (item) => item.visible(identity, capabilities));
}
