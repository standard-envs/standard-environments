"use client";

import Link from "next/link";
import { Fragment } from "react";

/** One clickable step in the Workflows breadcrumb trail. */
export interface WorkflowCrumb {
  readonly label: string;
  readonly href: string;
}

/** Breadcrumb trail above a workflow, lane or run heading (`Workflows › <workflow> › <lane>`). */
export function WorkflowCrumbs({ items }: { readonly items: readonly WorkflowCrumb[] }) {
  if (items.length === 0) return null;
  return (
    <nav aria-label="Where you are" className="flex flex-wrap items-center gap-1.5 text-[12px] text-muted">
      {items.map((item) => (
        <Fragment key={item.href}>
          <Link className="text-accent hover:underline" href={item.href}>
            {item.label}
          </Link>
          <span aria-hidden="true" className="text-faint">›</span>
        </Fragment>
      ))}
    </nav>
  );
}

/** Format an ISO timestamp as `Dec 25 at 18:10` in the viewer's time zone. */
export function formatDayTime(iso: string, timeZone?: string): string {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return iso;
  const parts = new Intl.DateTimeFormat("en-US", {
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
    hourCycle: "h23",
    timeZone,
  }).formatToParts(date);
  const pick = (type: Intl.DateTimeFormatPartTypes) => parts.find((part) => part.type === type)?.value ?? "";
  return `${pick("month")} ${pick("day")} at ${pick("hour")}:${pick("minute")}`;
}
