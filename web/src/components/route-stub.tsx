"use client";

import type { ReactNode } from "react";

import { Chip } from "@/components/ui/chip";
import { WorkspaceHeader } from "@/components/workspace-header";
import { useIdentity } from "@/lib/identity";
import { NAV } from "@/lib/nav";

interface RouteStubProps {
  /** The route's own href. Its access predicate is read from `NAV`. */
  href: string;
  title: string;
  spec: string;
  summary: string;
  children?: ReactNode;
}

/**
 * Placeholder for a route whose modules are not built yet.
 *
 * Access is resolved by looking the route up in `NAV` rather than by taking a
 * predicate prop, so "shown in the nav" and "reachable by URL" cannot drift —
 * they are the same function. (It also keeps these pages server-renderable:
 * a predicate passed from a server component to a client one is not
 * serializable.)
 */
export function RouteStub({ href, title, spec, summary, children }: RouteStubProps) {
  const { identity, capabilities } = useIdentity();
  const item = NAV.find((entry) => entry.href === href);
  const permitted = item ? item.visible(identity, capabilities) : true;

  if (!permitted) {
    return (
      <div className="grid h-full place-content-center justify-items-center gap-3 p-10 text-center">
        <div className="grid h-14 w-14 place-items-center rounded-2xl border border-accent/30 bg-accent-dim text-[26px] text-accent shadow-[0_0_35px_var(--accent-dim)]">◈</div>
        <h1 className="text-base font-semibold text-text">Not available for this identity</h1>
        <p className="max-w-[320px] text-[12.5px] leading-relaxed text-faint">
          {title} is gated by capability, not by a separate route tree. Switch
          identity in the top bar to see it.
        </p>
      </div>
    );
  }

  return (
    <div className="h-full overflow-y-auto">
      <WorkspaceHeader
        eyebrow="product surface"
        title={title}
        description={summary}
        spec={spec}
        actions={<Chip tone="warn">not built</Chip>}
      />
      <div className="mx-auto max-w-4xl p-5">
        <div className="surface-card p-5">
          <div className="mb-4 flex items-center gap-2">
            <span className="h-2 w-2 rounded-full bg-accent shadow-[0_0_14px_var(--accent)]" />
            <span className="section-label">system preview</span>
          </div>
        {children}
          {!children ? (
            <p className="max-w-xl text-[13px] leading-relaxed text-muted">
              This capability already has its route, permissions, and product
              contract in place. Its operational modules will land here.
            </p>
          ) : null}
        </div>
      </div>
    </div>
  );
}
