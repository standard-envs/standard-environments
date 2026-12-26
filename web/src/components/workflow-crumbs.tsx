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
