"use client";

import { useEffect, useId, useState } from "react";

import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";

import {
  EMPTY_SEARCH_FILTER_STATE,
  type SearchFacetAxis,
  type SearchFacetCounts,
  type SearchFacetLabels,
  type SearchFilterState,
} from "./types";

type ArrayFilterKey =
  | "appSlug"
  | "mcp"
  | "domain"
  | "capability"
  | "difficulty"
  | "empiricalDifficulty";

interface FacetAxisSpec {
  readonly facetKey: SearchFacetAxis;
  readonly stateKey: ArrayFilterKey;
  readonly label: string;
  readonly plural: string;
}

const FACET_AXES: readonly FacetAxisSpec[] = [
  { facetKey: "apps", stateKey: "appSlug", label: "App", plural: "apps" },
  { facetKey: "mcps", stateKey: "mcp", label: "Named MCP", plural: "MCPs" },
  { facetKey: "domains", stateKey: "domain", label: "Domain", plural: "domains" },
  { facetKey: "capabilities", stateKey: "capability", label: "Capability", plural: "capabilities" },
  { facetKey: "difficulty", stateKey: "difficulty", label: "Declared difficulty", plural: "declared difficulties" },
  {
    facetKey: "empirical_difficulty",
    stateKey: "empiricalDifficulty",
    label: "Empirical difficulty",
    plural: "empirical difficulties",
  },
];

const CONTROL_CLASS =
  "w-full rounded-md border border-field-border bg-surface px-3 py-2 text-sm text-text focus:outline-2 focus:outline-accent disabled:opacity-50";

interface FacetOption {
  readonly key: string;
  readonly label: string;
  readonly count: number | undefined;
}

/** Build sorted selectable options from facet counts plus any active keys missing counts. */
function buildOptions(
  counts: Readonly<Record<string, number>> | undefined,
  labels: Readonly<Record<string, string>> | undefined,
  selected: readonly string[],
  seeds: readonly string[] = [],
): FacetOption[] {
  const counted = Object.keys(counts ?? {});
  const keys = new Set([...counted, ...selected, ...(!counted.length || selected.length ? seeds : [])]);
  return [...keys]
    .map((key) => ({
      key, label: labels && Object.hasOwn(labels, key) ? labels[key]! : key,
      count: counts && Object.hasOwn(counts, key) ? counts[key] : undefined,
    }))
    .sort((left, right) => {
      const countDiff = (right.count ?? -1) - (left.count ?? -1);
      return countDiff !== 0 ? countDiff : left.label.localeCompare(right.label);
    });
}

/** Format a numeric runtime bound for controlled input text. */
function formatBound(value: number | null): string {
  return value === null ? "" : String(value);
}

/** Parse one runtime input string into a non-negative finite bound or an error message. */
function parseBound(raw: string): { value: number | null; error: string | null } {
  const trimmed = raw.trim();
  if (!trimmed) return { value: null, error: null };
  const parsed = Number(trimmed);
  if (!Number.isFinite(parsed)) return { value: null, error: "Enter a valid number of seconds." };
  if (parsed < 0) return { value: null, error: "Runtime bounds must be 0 seconds or greater." };
  return { value: parsed, error: null };
}

/** Format the active runtime range pill label. */
function formatRuntimeRange(min: number | null, max: number | null): string {
  if (min !== null && max !== null) return `${min}s–${max}s`;
  if (min !== null) return `≥ ${min}s`;
  return `≤ ${max}s`;
}

/** Searchable multi-select combobox for one Search v2 facet axis. */
function FacetAxisPicker({
  spec,
  seeds,
  allowCustom,
  selected,
  counts,
  labels,
  disabled,
  onChange,
}: {
  readonly spec: FacetAxisSpec;
  readonly seeds?: readonly string[];
  readonly allowCustom?: boolean;
  readonly selected: readonly string[];
  readonly counts?: Readonly<Record<string, number>>;
  readonly labels?: Readonly<Record<string, string>>;
  readonly disabled: boolean;
  readonly onChange: (values: readonly string[]) => void;
}) {
  const id = useId();
  const [open, setOpen] = useState(false);
  const [prevDisabled, setPrevDisabled] = useState(disabled);
  const [search, setSearch] = useState("");
  const [active, setActive] = useState(0);
  if (prevDisabled !== disabled) {
    setPrevDisabled(disabled);
    if (disabled) {
      setOpen(false);
      setSearch("");
    }
  }
  const isOpen = open && !disabled;
  const options = buildOptions(counts, labels, selected, seeds);
  const query = search.trim().toLowerCase();
  const choices = options.filter(
    (option) =>
      !query ||
      option.label.toLowerCase().includes(query) ||
      option.key.toLowerCase().includes(query),
  );
  const custom = search.trim();
  if (allowCustom && custom && !choices.some(/** Match the exact filter key. */ (option) => option.key === custom)) {
    choices.push({ key: custom, label: `Add "${custom}"`, count: undefined });
  }
  const clampedActive = choices.length ? Math.min(active, choices.length - 1) : 0;

  useEffect(() => {
    if (isOpen && choices.length) {
      document.getElementById(`${id}-option-${clampedActive}`)?.scrollIntoView?.({ block: "nearest" });
    }
  }, [choices.length, clampedActive, id, isOpen]);

  /** Toggle one facet value while preserving other active selections. */
  function toggle(key: string) {
    if (disabled) return;
    onChange(
      selected.includes(key)
        ? selected.filter((item) => item !== key)
        : [...selected, key],
    );
  }

  const displayValue = selected
    .map((key) => labels?.[key] ?? key)
    .join(", ");

  return (
    <div
      className="relative min-w-44 flex-1"
      onBlur={(event) => {
        if (!event.currentTarget.contains(event.relatedTarget)) {
          setOpen(false);
          setSearch("");
        }
      }}
    >
      <label htmlFor={id} className="mb-1 block text-xs text-muted">
        {spec.label}
      </label>
      <input
        id={id}
        role="combobox"
        aria-expanded={isOpen}
        aria-controls={`${id}-options`}
        aria-autocomplete="list"
        aria-activedescendant={isOpen && choices.length ? `${id}-option-${clampedActive}` : undefined}
        autoComplete="off"
        disabled={disabled}
        className={CONTROL_CLASS}
        value={isOpen ? search : displayValue}
        placeholder={`All ${spec.plural}`}
        onFocus={() => {
          if (disabled) return;
          setOpen(true);
          setSearch("");
          setActive(0);
        }}
        onClick={() => {
          if (!disabled) setOpen(true);
        }}
        onChange={(event) => {
          if (disabled) return;
          setSearch(event.target.value);
          setActive(0);
          setOpen(true);
        }}
        onKeyDown={(event) => {
          if (disabled) return;
          if (event.key === "Escape") {
            setOpen(false);
            setSearch("");
          } else if (event.key === "ArrowDown" || event.key === "ArrowUp") {
            event.preventDefault();
            setOpen(true);
            setActive(
              choices.length
                ? Math.max(0, Math.min(choices.length - 1, clampedActive + (event.key === "ArrowDown" ? 1 : -1)))
                : 0,
            );
          } else if (event.key === "Enter" && isOpen && choices[clampedActive]) {
            event.preventDefault();
            toggle(choices[clampedActive].key);
          }
        }}
      />
      {isOpen ? (
        <ul
          id={`${id}-options`}
          role="listbox"
          aria-label={spec.label}
          aria-multiselectable="true"
          className="absolute z-20 mt-1 max-h-64 w-full overflow-auto rounded-md border border-border bg-surface p-1 shadow-lg"
        >
          {choices.map((option, index) => (
            <li
              key={option.key}
              id={`${id}-option-${index}`}
              role="option"
              aria-selected={selected.includes(option.key)}
              className={cn(
                "cursor-pointer rounded px-2 py-1.5 text-sm",
                index === clampedActive ? "bg-elev text-accent" : "text-muted",
                selected.includes(option.key) && "font-semibold",
              )}
              onMouseDown={(event) => event.preventDefault()}
              onMouseEnter={() => setActive(index)}
              onClick={() => toggle(option.key)}
            >
              {option.label}
              {option.count !== undefined ? (
                <>
                  {" "}
                  <span className="text-xs text-faint">({option.count})</span>
                </>
              ) : null}
            </li>
          ))}
          {!choices.length ? (
            <li className="p-2 text-xs text-muted">No matching options</li>
          ) : null}
        </ul>
      ) : null}
    </div>
  );
}

interface RuntimeDraft {
  readonly baseMin: number | null;
  readonly baseMax: number | null;
  readonly minText: string;
  readonly maxText: string;
  readonly error: string | null;
}

export interface SearchFacetFilterBarProps {
  /** Embed just these pickers and runtime inputs in a parent that owns the active chips. */
  readonly axes?: readonly SearchFacetAxis[];
  readonly seedOptions?: Partial<Record<SearchFacetAxis, readonly string[]>>;
  readonly allowCustomAxes?: readonly SearchFacetAxis[];
  readonly value: SearchFilterState;
  readonly facets?: SearchFacetCounts;
  readonly labels?: SearchFacetLabels;
  readonly disabled?: boolean;
  readonly className?: string;
  readonly onChange: (next: SearchFilterState) => void;
}

/** Controlled multi-axis facet filter bar with runtime range validation and active pills. */
export function SearchFacetFilterBar({
  axes,
  seedOptions,
  allowCustomAxes,
  value,
  facets,
  labels,
  disabled = false,
  className,
  onChange,
}: SearchFacetFilterBarProps) {
  const minId = useId();
  const maxId = useId();
  const errorId = useId();
  const [draft, setDraft] = useState<RuntimeDraft>(() => ({
    baseMin: value.minRuntimeSec,
    baseMax: value.maxRuntimeSec,
    minText: formatBound(value.minRuntimeSec),
    maxText: formatBound(value.maxRuntimeSec),
    error: null,
  }));

  if (draft.baseMin !== value.minRuntimeSec || draft.baseMax !== value.maxRuntimeSec) {
    setDraft({
      baseMin: value.minRuntimeSec,
      baseMax: value.maxRuntimeSec,
      minText: formatBound(value.minRuntimeSec),
      maxText: formatBound(value.maxRuntimeSec),
      error: null,
    });
  }

  const synced = draft.baseMin === value.minRuntimeSec && draft.baseMax === value.maxRuntimeSec;
  const minText = synced ? draft.minText : formatBound(value.minRuntimeSec);
  const maxText = synced ? draft.maxText : formatBound(value.maxRuntimeSec);
  const runtimeError = synced ? draft.error : null;

  /** Validate both runtime inputs and emit only valid non-negative ordered bounds. */
  function updateRuntime(nextMinText: string, nextMaxText: string) {
    if (disabled) return;
    const parsedMin = parseBound(nextMinText);
    const parsedMax = parseBound(nextMaxText);
    let error = parsedMin.error ?? parsedMax.error;
    if (
      !error &&
      parsedMin.value !== null &&
      parsedMax.value !== null &&
      parsedMin.value > parsedMax.value
    ) {
      error = "Min runtime cannot exceed max runtime.";
    }
    if (error) {
      setDraft({
        baseMin: value.minRuntimeSec,
        baseMax: value.maxRuntimeSec,
        minText: nextMinText,
        maxText: nextMaxText,
        error,
      });
      return;
    }
    setDraft({
      baseMin: parsedMin.value,
      baseMax: parsedMax.value,
      minText: nextMinText,
      maxText: nextMaxText,
      error: null,
    });
    onChange({
      ...value,
      minRuntimeSec: parsedMin.value,
      maxRuntimeSec: parsedMax.value,
    });
  }

  /** Reset every filter axis, runtime draft, and validation error. */
  function clearAll() {
    if (disabled) return;
    setDraft({ baseMin: null, baseMax: null, minText: "", maxText: "", error: null });
    onChange(EMPTY_SEARCH_FILTER_STATE);
  }

  const hasActive =
    FACET_AXES.some((axis) => value[axis.stateKey].length > 0) ||
    value.minRuntimeSec !== null ||
    value.maxRuntimeSec !== null;

  return (
    <section aria-label="Search filters" className={cn("space-y-3", className)}>
      <div className="flex flex-wrap items-end gap-3">
        {FACET_AXES.filter(/** Limit embedded pickers to the requested set. */ (axis) => !axes || axes.includes(axis.facetKey)).map((axis) => (
          <FacetAxisPicker
            key={axis.facetKey}
            spec={axis}
            seeds={seedOptions?.[axis.facetKey]}
            allowCustom={allowCustomAxes?.includes(axis.facetKey)}
            selected={value[axis.stateKey]}
            counts={facets?.[axis.facetKey]}
            labels={labels?.[axis.facetKey]}
            disabled={disabled}
            onChange={(nextValues) => onChange({ ...value, [axis.stateKey]: nextValues })}
          />
        ))}
        <div className="flex min-w-52 flex-1 items-end gap-2">
          <div className="min-w-24 flex-1">
            <label htmlFor={minId} className="mb-1 block text-xs text-muted">
              Min runtime (s)
            </label>
            <input
              id={minId}
              type="number"
              inputMode="decimal"
              min={0}
              step="any"
              disabled={disabled}
              aria-invalid={runtimeError ? "true" : undefined}
              aria-describedby={runtimeError ? errorId : undefined}
              className={CONTROL_CLASS}
              value={minText}
              placeholder="0"
              onChange={(event) => updateRuntime(event.target.value, maxText)}
            />
          </div>
          <div className="min-w-24 flex-1">
            <label htmlFor={maxId} className="mb-1 block text-xs text-muted">
              Max runtime (s)
            </label>
            <input
              id={maxId}
              type="number"
              inputMode="decimal"
              min={0}
              step="any"
              disabled={disabled}
              aria-invalid={runtimeError ? "true" : undefined}
              aria-describedby={runtimeError ? errorId : undefined}
              className={CONTROL_CLASS}
              value={maxText}
              placeholder="Any"
              onChange={(event) => updateRuntime(minText, event.target.value)}
            />
          </div>
        </div>
      </div>

      {runtimeError ? (
        <p id={errorId} role="alert" className="text-xs text-err">
          {runtimeError}
        </p>
      ) : null}

      {!axes && hasActive ? (
        <div className="flex flex-wrap items-center gap-2 text-xs">
          {FACET_AXES.flatMap((axis) =>
            value[axis.stateKey].map((item) => {
              const itemLabel = labels?.[axis.facetKey]?.[item] ?? item;
              return (
                <button
                  key={`${axis.facetKey}-${item}`}
                  type="button"
                  disabled={disabled}
                  className="rounded-full border border-border bg-elev px-3 py-1 text-muted hover:border-accent hover:text-text disabled:pointer-events-none disabled:opacity-50"
                  aria-label={`Remove ${axis.label} ${itemLabel} filter`}
                  onClick={() => {
                    if (disabled) return;
                    onChange({
                      ...value,
                      [axis.stateKey]: value[axis.stateKey].filter((entry) => entry !== item),
                    });
                  }}
                >
                  {axis.label}: {itemLabel} ×
                </button>
              );
            }),
          )}
          {value.minRuntimeSec !== null || value.maxRuntimeSec !== null ? (
            <button
              type="button"
              disabled={disabled}
              className="rounded-full border border-border bg-elev px-3 py-1 text-muted hover:border-accent hover:text-text disabled:pointer-events-none disabled:opacity-50"
              aria-label="Remove runtime filter"
              onClick={() => {
                if (disabled) return;
                setDraft({ baseMin: null, baseMax: null, minText: "", maxText: "", error: null });
                onChange({ ...value, minRuntimeSec: null, maxRuntimeSec: null });
              }}
            >
              Runtime: {formatRuntimeRange(value.minRuntimeSec, value.maxRuntimeSec)} ×
            </button>
          ) : null}
          <Button type="button" variant="ghost" size="sm" disabled={disabled} onClick={clearAll}>
            Clear filters
          </Button>
        </div>
      ) : null}
    </section>
  );
}
