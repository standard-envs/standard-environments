"use client";

import { useEffect, useMemo, useRef, useState } from "react";
import { useRouter } from "next/navigation";

import { sectionVisibleTo } from "@/app/(app)/settings/settings-sections";
import { TASKS_SECTIONS, tasksSectionHref } from "@/app/(app)/tasks/tasks-sections";
import { ROLES } from "@/contracts";
import { useIdentity } from "@/lib/identity";
import { trapTab } from "@/lib/modal-focus";
import { visibleNav } from "@/lib/nav";
import { cn } from "@/lib/utils";

const PALETTE_EVENT = "ge:palette";

/** Return focus to *saved* when still connected and visible, else a persistent shell trigger. */
function restorePaletteFocus(saved: HTMLElement | null): void {
  if (saved?.isConnected && !saved.closest("[hidden]") && getComputedStyle(saved).display !== "none") { saved.focus(); return; }
  let fallback: HTMLElement | null = null;
  for (const selector of ["[data-user-menu-trigger]", "[data-mobile-nav-trigger]"]) {
    for (const node of document.querySelectorAll<HTMLElement>(selector)) {
      fallback ??= node;
      if (!node.closest("[hidden]") && getComputedStyle(node).display !== "none" && node.getClientRects().length > 0) { node.focus(); return; }
    }
  }
  fallback?.focus();
}

/** Opens the palette from a click. Keyboard users get ⌘K directly. */
export function openCommandPalette() {
  window.dispatchEvent(new Event(PALETTE_EVENT));
}

interface Command {
  id: string;
  label: string;
  icon: string;
  hint?: string;
  run: () => void;
}

/** ⌘K, per the prototype. Keyboard-first is part of the register. */
export function CommandPalette() {
  const [open, setOpen] = useState(false);
  const [query, setQuery] = useState("");
  const [selected, setSelected] = useState(0);
  const dialogRef = useRef<HTMLDivElement>(null);
  const inputRef = useRef<HTMLInputElement>(null);
  const returnFocus = useRef<HTMLElement | null>(null);
  const router = useRouter();
  const { identity, capabilities, setRole, isDevelopment } = useIdentity();

  const commands = useMemo<Command[]>(() => {
    const workspace: Command[] = [];
    for (const section of TASKS_SECTIONS) {
      if (!sectionVisibleTo(section.audience ?? "all", capabilities)) continue;
      if (section.children && section.children.length > 0) {
        for (const child of section.children) {
          workspace.push({
            id: `go:tasks:${section.id}:${child.id}`,
            label: `Go to ${section.label}: ${child.label}`,
            icon: "→",
            run: /** Navigate to a nested deployment workspace destination. */ () => router.push(child.href),
          });
        }
      } else {
        const href = tasksSectionHref(section.id);
        workspace.push({
          id: `go:tasks:${section.id}`,
          label: `Go to ${section.label}`,
          icon: "→",
          run: /** Navigate to a workspace section. */ () => router.push(href),
        });
      }
    }
    const nav = visibleNav(identity, capabilities).map(/** Map each visible top-level route into a command. */ (item) => ({
      id: `go:${item.href}`,
      label: `Go to ${item.label}`,
      icon: "→",
      run: /** Navigate to a top-level destination. */ () => router.push(item.href),
    }));
    const roles: Command[] = ROLES
      .filter(/** Skip the role already active. */ (role) => role !== identity.role)
      .map(/** Map a dev role switch command. */ (role) => ({
        id: `role:${role}`,
        label: `Switch identity to ${role}`,
        icon: "⇅",
        hint: "dev stub",
        run: /** Switch the local dev identity role. */ () => setRole(role),
      }));
    const destinations = [...workspace, ...nav];
    return isDevelopment === false ? destinations : [...destinations, ...roles];
  }, [identity, capabilities, router, setRole, isDevelopment]);

  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase();
    return q ? commands.filter((c) => c.label.toLowerCase().includes(q)) : commands;
  }, [commands, query]);

  useEffect(() => {
    const show = () => {
      setOpen((current) => {
        if (!current && document.activeElement instanceof HTMLElement) {
          returnFocus.current = document.activeElement;
        }
        return !current;
      });
      setQuery("");
      setSelected(0);
    };
    const onKey = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") {
        e.preventDefault();
        show();
      }
      if (e.key === "Escape") setOpen(false);
    };
    window.addEventListener("keydown", onKey);
    window.addEventListener(PALETTE_EVENT, show);
    return () => {
      window.removeEventListener("keydown", onKey);
      window.removeEventListener(PALETTE_EVENT, show);
    };
  }, []);

  useEffect(() => {
    if (open) {
      inputRef.current?.focus();
      return;
    }
    if (returnFocus.current) {
      restorePaletteFocus(returnFocus.current);
      returnFocus.current = null;
    }
  }, [open]);

  if (!open) return null;

  const runAt = (index: number) => {
    const command = filtered[index];
    if (!command) return;
    setOpen(false);
    command.run();
  };

  return (
    <div
      className="fixed inset-0 z-50 grid place-items-start justify-items-center bg-scrim pt-[16vh]"
      onClick={(e) => {
        if (e.target === e.currentTarget) setOpen(false);
      }}
    >
      <div
        ref={dialogRef}
        role="dialog"
        aria-modal="true"
        aria-labelledby="command-palette-title"
        onKeyDown={(event) => trapTab(event, dialogRef.current)}
        className="surface-card w-[min(560px,92vw)] overflow-hidden shadow-2xl"
      >
        <h2 id="command-palette-title" className="sr-only">
          Command palette
        </h2>
        <input
          ref={inputRef}
          autoFocus
          role="combobox"
          aria-label="Search commands"
          aria-expanded="true"
          aria-controls="command-palette-options"
          aria-activedescendant={
            filtered[selected] ? `command-${filtered[selected].id}` : undefined
          }
          value={query}
          placeholder="Run a command…"
          onChange={(e) => {
            setQuery(e.target.value);
            setSelected(0);
          }}
          onKeyDown={(e) => {
            if (e.key === "ArrowDown") {
              e.preventDefault();
              setSelected((i) => Math.min(i + 1, filtered.length - 1));
            }
            if (e.key === "ArrowUp") {
              e.preventDefault();
              setSelected((i) => Math.max(i - 1, 0));
            }
            if (e.key === "Enter") {
              e.preventDefault();
              runAt(selected);
            }
          }}
          className="w-full border-b border-field-border bg-transparent px-4 py-4 text-[15px] text-text outline-none"
        />
        <div
          id="command-palette-options"
          role="listbox"
          aria-label="Commands"
          className="max-h-[46vh] overflow-y-auto py-1"
        >
          {filtered.map((command, i) => (
            <button
              key={command.id}
              id={`command-${command.id}`}
              type="button"
              role="option"
              aria-selected={i === selected}
              onMouseEnter={() => setSelected(i)}
              onClick={() => runAt(i)}
              className={cn(
                "flex w-full items-center gap-2.5 px-4 py-2 text-left text-[13px]",
                i === selected ? "bg-accent-dim text-accent" : "text-muted",
              )}
            >
              <span className="w-4 text-center text-[11px] text-faint">{command.icon}</span>
              {command.label}
              {command.hint ? (
                <span className="ml-auto font-mono text-[10.5px] text-faint">
                  {command.hint}
                </span>
              ) : null}
            </button>
          ))}
          {filtered.length === 0 ? (
            <p className="px-4 py-3 text-[12.5px] text-faint">No matching command.</p>
          ) : null}
        </div>
      </div>
    </div>
  );
}
