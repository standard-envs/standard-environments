"use client";

import { Button, type ButtonProps } from "@/components/ui/button";

/** The Run immediately button beside a start's Start campaign: while pressed, the campaign
 *  runs as it starts instead of waiting until every task is pledged. */
export function RunNowToggle({
  pressed,
  onChange,
  disabled = false,
  size,
}: {
  pressed: boolean;
  onChange: (pressed: boolean) => void;
  disabled?: boolean;
  /** The size of the button it sits beside. */
  size?: ButtonProps["size"];
}) {
  // Review finding shown invalid: the state is not color alone. Screen readers announce
  // aria-pressed, the dot fills when pressed (a shape change), and the form's note changes.
  return (
    <Button
      type="button"
      size={size}
      aria-pressed={pressed}
      disabled={disabled}
      className="group aria-pressed:border-accent aria-pressed:bg-accent-dim aria-pressed:text-accent"
      onClick={/** Flip between running at start and waiting until the campaign fills. */ () => onChange(!pressed)}
    >
      <span aria-hidden="true" className="size-2.5 rounded-full border border-current group-aria-pressed:bg-current" />
      Run immediately
    </Button>
  );
}
