"use client";

import { usePathname } from "next/navigation";
import { useLayoutEffect, useMemo, useRef } from "react";

import { useSharedOrganization } from "@/app/(app)/tasks/organization-work";
import { useAnalyticsConsent } from "@/components/analytics-consent";
import { useProfile } from "@/data/profile-hooks";
import { trackingAllowed } from "@/lib/analytics-consent";
import type { AnalyticsPage } from "@/lib/app-analytics";
import { useIdentity } from "@/lib/identity";

/** Only these signed-in pages may be recorded. Dynamic paths leave the browser as templates. */
function analyticsPath(path: string): string | null {
  if (path === "/benchmarks/custom") return path;
  if (path === "/benchmarks/analyses" || path === "/harnesses/versions") return null;
  const match = /^\/(benchmarks|campaigns|harnesses|mcp)(\/[\w.-]+)?$/.exec(path);
  if (!match) return null;
  return "/" + match[1] + (match[2] ? "/:id" : "");
}

/** Keep the SDK and organization read out of pages that cannot use analytics. */
export function AppAnalytics() {
  const { posthogKey, choice } = useAnalyticsConsent();
  const { identity, isDevelopment } = useIdentity();
  const pathname = usePathname();
  const page = analyticsPath(pathname);
  if (!posthogKey || !page || isDevelopment || choice !== "allow" || !trackingAllowed()) return null;
  return <AllowedAnalytics key={identity.userId} project={posthogKey} pathname={pathname} page={page} />;
}

/** Keep a session across allowed navigations, and close it before a private page paints. */
function AllowedAnalytics({ project, pathname, page }: { project: string; pathname: string; page: string }) {
  const { identity } = useIdentity();
  const { sharedId } = useSharedOrganization(identity);
  const { data: profile } = useProfile(identity.userId, identity);
  // Review #5058: saved answers cannot be cleared. A missing value can mean
  // the profile is still loading, so it must not erase a PostHog property.
  const building = profile?.building ?? null;
  const heardAbout = profile?.heardAbout ?? null;
  const personProperties = useMemo(/** Send only the signed-in account's analytics fields. */ () => ({
    email: identity.email ?? null, organization_id: sharedId ?? null,
    ...(building && { building }),
    ...(heardAbout && { heard_about: heardAbout }),
  }), [identity.email, sharedId, building, heardAbout]);
  const current = useRef<AnalyticsPage>({ pathname, page, personProperties });
  const update = useRef<(() => void) | null>(null);

  useLayoutEffect(/** Publish committed route and account changes to the current client. */ () => {
    current.current = { pathname, page, personProperties };
    update.current?.();
  }, [pathname, page, personProperties]);

  useLayoutEffect(/** Import only while the verified account has permission. */ () => {
    let active = true;
    let stop: (() => void) | undefined;
    /** The URL can change before React commits the next page. */
    const allowedPage = () => active && location.pathname === current.current.pathname && trackingAllowed() ? current.current : null;
    if (!allowedPage()) return;
    void import("@/lib/app-analytics").then(/** A navigation or denial can win the race with the import. */ ({ startAnalytics }) => {
      if (!allowedPage()) return;
      const session = startAnalytics(project, identity.userId, allowedPage);
      stop = session.stop;
      update.current = session.update;
    }).catch(/** Analytics is optional even when the browser blocks the script. */ () => undefined);
    return /** Discard late callbacks and shut down the previous account's recorder. */ () => {
      active = false;
      update.current = null;
      stop?.();
    };
  }, [project, identity.userId]);
  return null;
}
