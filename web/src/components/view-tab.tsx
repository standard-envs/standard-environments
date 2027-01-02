"use client";

import { usePathname, useSearchParams } from "next/navigation";
import type { KeyboardEvent, MouseEvent, ReactNode } from "react";

import { pillTabClass } from "@/lib/tabs";
import { viewHref, type BenchmarkView } from "@/lib/url-view";
import { cn } from "@/lib/utils";

/** A benchmark page's tab, drawn as a link to its view. A plain click switches in place; a
 * modified, middle or right click is left to the browser, which opens the view in a new tab. */
export function ViewTab({
  view,
  selected,
  onSelect,
  tabStop = selected,
  className,
  docsFollowTarget,
  children,
}: {
  view: BenchmarkView;
  selected: boolean;
  onSelect: (view: BenchmarkView) => void;
  /** Whether Tab lands here; a strip with no selected tab names one. */
  tabStop?: boolean;
  className?: string;
  docsFollowTarget?: string;
  children: ReactNode;
}) {
  const pathname = usePathname();
  const search = useSearchParams().toString();

  /** Switches in place on an unmodified primary click; any other click opens the link. */
  function click(event: MouseEvent<HTMLAnchorElement>) {
    if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    onSelect(view);
  }

  /** Space selects a tab as it did when tabs were buttons; Enter already clicks a link. */
  function keyDown(event: KeyboardEvent<HTMLAnchorElement>) {
    if (event.key !== " ") return;
    event.preventDefault();
    onSelect(view);
  }

  return (
    <a
      role="tab"
      aria-selected={selected}
      tabIndex={tabStop ? 0 : -1}
      href={viewHref(pathname, search, view)}
      data-docs-follow-target={docsFollowTarget}
      data-docs-view={view}
      onClick={click}
      onKeyDown={keyDown}
      className={cn("rounded px-2 py-1 font-sans text-[13px] whitespace-nowrap", pillTabClass(selected), className)}
    >
      {children}
    </a>
  );
}
