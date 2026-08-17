"use client";

import type { ReactNode } from "react";

import { Chip } from "@/components/ui/chip";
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
        <div className="text-[26px] opacity-35">◈</div>
        <h1 className="text-sm font-medium text-muted">Not available for this identity</h1>
        <p className="max-w-[320px] text-[12.5px] leading-relaxed text-faint">
          {title} is gated by capability, not by a separate route tree. Switch
          identity in the top bar to see it.
        </p>
      </div>
    );
  }

  return (
    <div className="h-full overflow-y-auto">
      <header className="flex h-[37px] items-center gap-2.5 border-b border-border bg-panel px-3.5">
        <span className="section-label">{title}</span>
        <Chip>{spec}</Chip>
        <div className="flex-1" />
        <Chip tone="warn">not built</Chip>
      </header>
      <div className="max-w-2xl p-4">
        <p className="text-[13px] leading-relaxed text-muted">{summary}</p>
        {children}
      </div>
    </div>
  );
}
