"use client";

import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useId,
  useRef,
  useState,
  type KeyboardEvent,
  type ReactNode,
} from "react";

import { cn } from "@/lib/utils";

/** What the list inside the drop-down reads and calls. */
interface DropdownList {
  /** The search box's text. */
  readonly query: string;
  /** After a pick that leaves more to choose: the search empties and keeps the keyboard. */
  readonly next: () => void;
  /** After the last pick: the list closes and the button takes the focus. */
  readonly close: () => void;
}

const DropdownContext = createContext<DropdownList | null>(null);

/** The drop-down around the caller, or null where there is none. */
export function useDropdownList(): DropdownList | null {
  return useContext(DropdownContext);
}

/** One button naming the current credential and model, which opens one search box over one scrolling list. */
export function AgentDropdown({
  summary,
  onOpenChange,
  disabled = false,
  beside,
  names = { held: "Credential and model", searched: "credential or model" },
  children,
}: {
  /** The current pick, or what it still lacks. */
  summary: string;
  /** Let the picker defer account reads until the list opens. */
  onOpenChange?: (open: boolean) => void;
  disabled?: boolean;
  /** A control shown on the button's row. */
  beside?: ReactNode;
  /** The words for what the list holds, to name the pick and in the search box. */
  names?: { readonly held: string; readonly searched: string };
  /** The list of `role="option"` rows to choose from. */
  children: ReactNode;
}) {
  const [open, setOpen] = useState(false);
  const [query, setQuery] = useState("");
  const root = useRef<HTMLDivElement>(null);
  const trigger = useRef<HTMLButtonElement>(null);
  const search = useRef<HTMLInputElement>(null);
  const panelId = useId();
  const listId = useId();

  /** Opens the list on an empty search. */
  function show() {
    setQuery("");
    setOpen(true);
    onOpenChange?.(true);
  }
  /** Closes the list. The search empties at the next opening: emptied here, it would ask for a new list. */
  const dismiss = useCallback(() => {
    setOpen(false);
    onOpenChange?.(false);
  }, [onOpenChange]);
  /** Closes the list and hands the keyboard back to the button. */
  function close() {
    dismiss();
    trigger.current?.focus();
  }
  /** Empties the search and keeps the keyboard in the list, whose rows are about to change. */
  function next() {
    setQuery("");
    search.current?.focus();
  }

  useEffect(() => {
    if (!open) return undefined;
    search.current?.focus();
    /** Closes on a press outside the button and its list. */
    const pressed = (event: Event) => {
      if (!root.current?.contains(event.target as Node)) dismiss();
    };
    document.addEventListener("mousedown", pressed);
    return () => document.removeEventListener("mousedown", pressed);
  }, [open, dismiss]);

  /** Arrows walk the search box and the rows, Enter takes a match, Escape closes. */
  function onKeyDown(event: KeyboardEvent<HTMLDivElement>) {
    // An input method's Enter or Escape ends its own composition, not the pick.
    if (event.nativeEvent.isComposing) return;
    if (event.key === "Escape") {
      event.preventDefault();
      close();
      return;
    }
    // Native select controls keep their arrow keys and type-ahead.
    if (event.target instanceof HTMLSelectElement) return;
    const rows = Array.from(
      root.current?.querySelectorAll<HTMLButtonElement>('[role="option"]:not(:disabled)') ?? [],
    );
    const typing = event.target === search.current;
    // A letter typed on a row goes to the search box: the browser types it there once focus moves
    // (tried with real key presses in WebKit, Chrome and Firefox), so adding event.key here would double it.
    if (!typing && event.key.length === 1 && event.key !== " " && !event.ctrlKey && !event.metaKey && !event.altKey) {
      search.current?.focus();
      return;
    }
    // Enter in a text box would submit the form around the picker.
    if (event.key === "Enter" && typing) {
      event.preventDefault();
      // Passes over the current pick, which stays listed, for the first match of any kind, a credential included.
      if (query) (rows.find((row) => row.getAttribute("aria-selected") !== "true") ?? rows[0])?.click();
      return;
    }
    if (event.key !== "ArrowDown" && event.key !== "ArrowUp") return;
    event.preventDefault();
    const at = rows.indexOf(event.target as HTMLButtonElement);
    // ArrowUp from the search box wraps to the last row.
    let to = typing ? rows.length - 1 : at - 1;
    if (event.key === "ArrowDown") to = at + 1;
    if (to < 0) search.current?.focus();
    else rows[Math.min(to, rows.length - 1)]?.focus();
  }

  return (
    <div className="flex w-full min-w-0 flex-wrap items-center gap-2">
      <div
        ref={root}
        className="relative min-w-52 flex-1"
        // Focus moving to another control closes the list; focus lost to the page itself does not.
        onBlur={(event) => {
          if (event.relatedTarget && !event.currentTarget.contains(event.relatedTarget)) dismiss();
        }}
      >
        <button
          ref={trigger}
          type="button"
          // Stated, or Safari's Tab passes the button by.
          tabIndex={0}
          aria-haspopup="dialog"
          aria-expanded={open}
          aria-controls={panelId}
          aria-label={`${names.held}: ${summary}`}
          disabled={disabled}
          className="flex min-h-8 w-full min-w-0 items-center gap-2 rounded-sm border border-[var(--field-border)] bg-elev px-2 py-1 text-left font-mono text-xs text-muted disabled:opacity-50"
          onClick={() => (open ? close() : show())}
          onKeyDown={(event) => {
            if (event.key === "Escape" && open) close();
            if (event.key !== "ArrowDown") return;
            event.preventDefault();
            if (open) search.current?.focus();
            else show();
          }}
        >
          <span aria-live="polite" className="min-w-0 flex-1 break-words">{summary}</span>
          <span aria-hidden="true">▾</span>
        </button>
        <div
          id={panelId}
          role="dialog"
          aria-label={`${names.held} choices`}
          hidden={!open}
          className={cn(
            "absolute top-full right-0 left-0 z-20 mt-1 gap-1 rounded-md border border-border bg-panel p-2 shadow-xl",
            open ? "grid" : "hidden",
          )}
          onKeyDown={onKeyDown}
        >
          <input
            ref={search}
            type="search"
            aria-label={`Search ${names.searched}`}
            aria-controls={listId}
            autoComplete="off"
            placeholder={`Search ${names.searched}…`}
            value={query}
            className="h-8 min-w-0 w-full rounded-sm border border-field-border bg-bg px-2 font-mono text-[11px] text-muted"
            onChange={(event) => setQuery(event.target.value)}
          />
          <div id={listId} className="min-w-0">
            <DropdownContext.Provider value={{ query, next, close }}>{children}</DropdownContext.Provider>
          </div>
        </div>
      </div>
      {beside}
    </div>
  );
}

/** A headed set of choices in the drop-down; one with no row left is hidden. */
export function DropdownGroup({ title, children }: { title: string; children: ReactNode }) {
  return (
    <div role="group" aria-label={title} className="grid min-w-0 gap-0.5 [&:not(:has([role=option]))]:hidden">
      <div
        aria-hidden="true"
        className="px-1.5 pt-1.5 pb-0.5 font-mono text-[10px] font-semibold uppercase tracking-wide text-faint"
      >
        {title}
      </div>
      {children}
    </div>
  );
}

/** One choice in the drop-down, with why it cannot be taken; absent when the search misses it. */
export function DropdownRow({
  label,
  detail,
  selected,
  disabled = false,
  onPick,
}: {
  label: string;
  detail?: string;
  selected: boolean;
  disabled?: boolean;
  onPick?: () => void;
}) {
  const list = useDropdownList();
  if (!label.toLowerCase().includes(list?.query.trim().toLowerCase() ?? "")) return null;
  return (
    <button
      type="button"
      role="option"
      // The arrows walk the rows, so Tab passes them by.
      tabIndex={-1}
      aria-selected={selected}
      disabled={disabled}
      onClick={() => {
        onPick?.();
        list?.next();
      }}
      className={cn(
        "flex min-w-0 items-start gap-2 rounded-sm border px-1.5 py-1 text-left font-mono text-[11px] text-muted disabled:opacity-50",
        selected ? "border-accent bg-accent-dim text-accent" : "border-transparent enabled:hover:bg-elev",
      )}
    >
      <span className="grid min-w-0 flex-1 gap-0.5">
        <span className="break-words font-semibold">{label}</span>
        {detail ? <span className="break-words text-[10px] text-warn">{detail}</span> : null}
      </span>
      {selected ? <span aria-hidden="true" className="shrink-0 font-semibold">✓ Selected</span> : null}
    </button>
  );
}
