import { cva, type VariantProps } from "class-variance-authority";
import type { ComponentProps } from "react";

import { cn } from "@/lib/utils";

/**
 * shadcn/ui structure (cva + `cn`, no forwardRef under React 19) retokenized
 * onto the prototype's palette. See components.json for why shadcn's own
 * token names are not used verbatim.
 */
const buttonVariants = cva(
  "inline-flex items-center justify-center gap-1.5 whitespace-nowrap rounded-[var(--radius)] font-semibold transition-[background,border-color,filter] duration-100 disabled:pointer-events-none disabled:opacity-40",
  {
    variants: {
      variant: {
        default:
          "border border-border bg-elev text-text shadow-sm hover:-translate-y-px hover:border-accent/60 hover:bg-elev2",
        primary:
          "border border-accent bg-accent text-accent-fg shadow-[0_8px_22px_var(--accent-dim)] hover:-translate-y-px hover:brightness-110",
        ghost:
          "border border-transparent bg-transparent text-muted hover:bg-elev hover:text-text",
        danger:
          "border border-err bg-err-dim text-err hover:brightness-110",
      },
      size: {
        default: "h-7 px-[11px] text-[13px]",
        sm: "h-6 px-2 text-xs",
        icon: "h-7 w-7 px-0 text-[13px]",
      },
    },
    defaultVariants: { variant: "default", size: "default" },
  },
);

export type ButtonProps = ComponentProps<"button"> &
  VariantProps<typeof buttonVariants>;

/** Render a shared button with semantic theme colors and consistent emphasis. */
export function Button({ className, variant, size, ...props }: ButtonProps) {
  return (
    <button
      className={cn(buttonVariants({ variant, size }), className)}
      {...props}
    />
  );
}

export { buttonVariants };
