"use client";

import { SunMoon } from "lucide-react";

import { Button } from "@/components/ui/button";

const STORAGE_KEY = "ge.theme";

/**
 * Dark-first with a light toggle.
 *
 * The theme lives on `document.documentElement`, applied by the inline script
 * in `layout.tsx` before first paint. This component deliberately holds no
 * React state: mirroring an external value into state would mean a render
 * pass that disagrees with the DOM until an effect fixes it, which is exactly
 * the flash the inline script exists to prevent.
 */
export function ThemeToggle() {
  const toggle = () => {
    const root = document.documentElement;
    const next = root.dataset.theme === "light" ? "dark" : "light";
    root.dataset.theme = next;
    try {
      window.localStorage.setItem(STORAGE_KEY, next);
    } catch {
      /* private mode — the toggle still works for this session */
    }
  };

  return (
    <Button variant="ghost" size="icon" onClick={toggle} aria-label="Toggle theme">
      <SunMoon size={14} />
    </Button>
  );
}
