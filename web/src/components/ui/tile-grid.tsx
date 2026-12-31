import type { HTMLAttributes } from "react";

import { cn } from "@/lib/utils";

/** Keep empty tracks so the last tile in a row stays the same width as the others. */
export function TileGrid({
  as: Tag = "div",
  className,
  ...props
}: HTMLAttributes<HTMLElement> & { as?: "div" | "ul" }) {
  return (
    <Tag
      className={cn(className, "grid grid-cols-[repeat(auto-fill,minmax(min(100%,20rem),1fr))] gap-3")}
      {...props}
    />
  );
}

/** One card in a collection. An open editor can use the full row without remounting its controls. */
export function Tile({
  as: Tag = "article",
  expanded = false,
  className,
  ...props
}: HTMLAttributes<HTMLElement> & { as?: "article" | "li" | "div"; expanded?: boolean }) {
  return (
    <Tag
      className={cn(
        "surface-card flex flex-col",
        className,
        "min-w-0 w-full wrap-anywhere",
        // STA-1966 (2026-12-30) reported a single trigger stretching to 1400px.
        expanded ? "col-span-full max-w-none" : "max-w-[28rem]",
      )}
      {...props}
    />
  );
}
