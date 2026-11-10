import type { ComponentProps, ReactNode } from "react";

import { displayModelName } from "@/lib/self-hosted";
import { cn } from "@/lib/utils";

export type EntityKind = "agent" | "harness" | "model" | "plugin" | "provider";

const PALETTE = ["aqua", "teal", "lime", "amber", "coral", "rose"] as const;
export type EntityPalette = (typeof PALETTE)[number];

/** Stable across browsers, runtimes, and list order. Kind is part of the key
 * so a harness and its selected model remain visually separable. */
export function paletteForEntity(kind: EntityKind, value: string): EntityPalette {
  const key = `${kind}:${value.trim().toLowerCase()}`;
  let hash = 2166136261;
  for (let index = 0; index < key.length; index += 1) {
    hash ^= key.charCodeAt(index);
    hash = Math.imul(hash, 16777619);
  }
  return PALETTE[(hash >>> 0) % PALETTE.length]!;
}

type EntityChipProps = Omit<ComponentProps<"span">, "children"> & {
  kind: EntityKind;
  value: string;
  children?: ReactNode;
};

/** Identity, not status: status chips retain their semantic tones while this
 * gives models, harnesses, agents, and providers a consistent visual identity. */
export function EntityChip({
  kind,
  value,
  children,
  className,
  ...props
}: EntityChipProps) {
  const shown = kind === "model" ? displayModelName(value) : value;
  return (
    <span
      className={cn("entity-chip", className)}
      data-entity-kind={kind}
      data-palette={paletteForEntity(kind, value)}
      title={shown !== value ? value : undefined}
      {...props}
    >
      {children ?? shown}
    </span>
  );
}
