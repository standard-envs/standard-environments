import { cva, type VariantProps } from "class-variance-authority";
import type { ComponentProps } from "react";

import { cn } from "@/lib/utils";

/** Native buttons and links share the same HeroUI colors, including in server components. */
const buttonVariants = cva(
  "inline-flex items-center justify-center gap-1.5 whitespace-nowrap rounded-full font-semibold transition-colors duration-100 disabled:pointer-events-none disabled:opacity-40",
  {
    variants: {
      variant: {
        default: "bg-default text-text hover:bg-default-hover",
        primary: "bg-accent text-accent-fg hover:bg-accent-hover",
        secondary: "bg-action-soft text-action-soft-fg hover:bg-action-soft-hover",
        ghost: "bg-transparent text-muted hover:bg-elev hover:text-text",
        // Use danger-soft to open a confirmation or unlink a workflow repository.
        // Use danger for the confirmation itself and for immediate destructive actions such as revoking access.
        "danger-soft": "bg-danger-soft text-danger-soft-foreground hover:bg-danger/10",
        danger: "bg-danger text-danger-foreground hover:bg-danger-hover",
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
