import { cva, type VariantProps } from "class-variance-authority";
import type { ComponentProps } from "react";

import { cn } from "@/lib/utils";

const chipVariants = cva(
  "inline-flex items-center gap-1 whitespace-nowrap rounded-full border px-2 py-[2px] text-[10.5px] font-medium tracking-[0.025em] shadow-sm",
  {
    variants: {
      tone: {
        neutral: "border-border bg-elev text-muted",
        accent: "border-accent bg-accent-dim text-accent",
        ok: "border-ok bg-ok-dim text-ok",
        warn: "border-warn bg-warn-dim text-warn",
        err: "border-err bg-err-dim text-err",
        model: "border-model bg-model-dim text-model",
        cost: "border-cost bg-cost-dim text-cost",
        taxonomy: "border-model bg-model-dim text-model",
        tool: "border-cost bg-cost-dim text-cost",
      },
    },
    defaultVariants: { tone: "neutral" },
  },
);

export type ChipProps = ComponentProps<"span"> & VariantProps<typeof chipVariants>;

export function Chip({ className, tone, ...props }: ChipProps) {
  return <span className={cn(chipVariants({ tone }), className)} {...props} />;
}

/** Small square glyph badge — the `.kind` / `.mark-ico` shape from the prototype. */
const glyphVariants = cva(
  "grid shrink-0 place-items-center rounded-[5px] font-mono font-bold",
  {
    variants: {
      tone: {
        neutral: "bg-elev2 text-muted",
        accent: "bg-accent-dim text-accent",
        ok: "bg-ok-dim text-ok",
        warn: "bg-warn-dim text-warn",
        err: "bg-err-dim text-err",
        faint: "bg-elev2 text-faint",
      },
      size: {
        default: "h-[17px] w-[17px] text-[9px]",
        lg: "h-[19px] w-[19px] text-[10px]",
      },
    },
    defaultVariants: { tone: "neutral", size: "default" },
  },
);

export type GlyphProps = ComponentProps<"span"> & VariantProps<typeof glyphVariants>;

export function Glyph({ className, tone, size, ...props }: GlyphProps) {
  return <span className={cn(glyphVariants({ tone, size }), className)} {...props} />;
}
