"use client";

import { type FormEvent, useId, useState } from "react";

import { Button } from "@/components/ui/button";
import type {
  CustomBenchmarkFields,
  TaxonomyAxis,
  TaxonomyRegistry,
} from "@/data/custom-benchmarks-client";
import { useTaxonomyRegistry } from "@/data/custom-benchmarks-hooks";

export const EMPTY_BENCHMARK_FIELDS: CustomBenchmarkFields = {
  name: "",
  description: "",
  domainKeys: [],
  capabilityKeys: [],
  environmentKeys: [],
  tags: [],
};

type AxisField = "domainKeys" | "capabilityKeys" | "environmentKeys";

/* The registry names the axes; an axis this form has no field for is skipped. */
const AXIS_FIELDS: Readonly<Record<string, AxisField | undefined>> = {
  domain: "domainKeys",
  capability: "capabilityKeys",
  environment: "environmentKeys",
};

const AXIS_LABELS: Readonly<Record<string, string | undefined>> = {
  domain: "Domain",
  capability: "Capability",
  environment: "Environment",
};

/** Name set and every axis the API carries that needs a primary has one.
 * An axis with no field here is not sent, and the server checks only these three. */
export function benchmarkFieldsReady(
  fields: CustomBenchmarkFields,
  registry: TaxonomyRegistry | undefined,
): boolean {
  if (!registry || fields.name.trim() === "" || tagProblem(fields.tags)) return false;
  return registry.axes.every((axis) => {
    const field = AXIS_FIELDS[axis.axis];
    return field === undefined || !axis.requiresPrimary || fields[field].length > 0;
  });
}

/** The API's limits on a benchmark's tags: how many, and how long each. */
const MAX_TAGS = 20;
const MAX_TAG_LENGTH = 128;

/** What stops these tags from saving, in the API's terms, or null when nothing does. */
function tagProblem(tags: readonly string[]): string | null {
  if (tags.length > MAX_TAGS) {
    return `At most ${MAX_TAGS} tags; remove ${tags.length - MAX_TAGS} to save.`;
  }
  if (tags.some((tag) => tag.length > MAX_TAG_LENGTH)) {
    return `Each tag is at most ${MAX_TAG_LENGTH} characters.`;
  }
  return null;
}

/** Comma-separated text to tags: trimmed, blanks dropped, none cut off. */
function parseTags(text: string): readonly string[] {
  return text
    .split(",")
    .map((tag) => tag.trim())
    .filter(Boolean);
}

/** Whether two tag lists hold the same tags in the same order. */
function sameTags(left: readonly string[], right: readonly string[]): boolean {
  return left.length === right.length && left.every((tag, index) => tag === right[index]);
}

/** One taxonomy axis: its chosen terms, the first marked primary, and a picker for more. */
function AxisControl({
  axis,
  keys,
  onChange,
  disabled,
}: {
  axis: TaxonomyAxis;
  keys: readonly string[];
  onChange: (keys: readonly string[]) => void;
  disabled?: boolean;
}) {
  const selectId = useId();
  const labels = new Map(axis.terms.map((term) => [term.key, term.label]));
  const name = AXIS_LABELS[axis.axis] ?? axis.axis;
  const full = keys.length >= axis.maxSelections;
  return (
    <fieldset className="grid gap-1.5" disabled={disabled}>
      <legend className="section-label mb-1 flex gap-2">
        {name}
        <span className="font-mono text-[10.5px] text-faint">
          {keys.length}/{axis.maxSelections}
          {axis.requiresPrimary ? " · first is primary, required" : ""}
        </span>
      </legend>
      <ol className="flex flex-wrap gap-1.5" aria-label={`${name} selections`}>
        {keys.map((key, index) => (
          <li
            key={key}
            className="flex items-center gap-1 rounded-full border border-border-soft bg-elev px-2 py-0.5 font-mono text-[11px]"
          >
            {index === 0 ? <span className="text-accent">primary ·</span> : null}
            {labels.get(key) ?? key}
            {index > 0 ? (
              <button
                type="button"
                className="text-faint hover:text-text"
                aria-label={`Make ${labels.get(key) ?? key} primary`}
                onClick={() => onChange([key, ...keys.filter((other) => other !== key)])}
              >
                ↑
              </button>
            ) : null}
            <button
              type="button"
              className="text-faint hover:text-text"
              aria-label={`Remove ${labels.get(key) ?? key}`}
              onClick={() => onChange(keys.filter((other) => other !== key))}
            >
              ×
            </button>
          </li>
        ))}
      </ol>
      <label htmlFor={selectId} className="sr-only">
        Add {name.toLowerCase()}
      </label>
      <select
        id={selectId}
        className="input max-w-xs"
        value=""
        disabled={full}
        onChange={(event) => {
          if (event.target.value) onChange([...keys, event.target.value]);
        }}
      >
        <option value="">
          {full ? `At most ${axis.maxSelections}` : `Add ${name.toLowerCase()}…`}
        </option>
        {axis.terms
          .filter((term) => !keys.includes(term.key))
          .map((term) => (
            <option key={term.key} value={term.key}>
              {term.label}
            </option>
          ))}
      </select>
    </fieldset>
  );
}

/** The benchmark's identifying fields; the caller owns submit. */
export function CustomBenchmarkFieldsEditor({
  value,
  onChange,
  disabled,
}: {
  value: CustomBenchmarkFields;
  onChange: (value: CustomBenchmarkFields) => void;
  disabled?: boolean;
}) {
  const registry = useTaxonomyRegistry();
  // The raw text keeps a trailing comma while typing; tags from outside replace it.
  // Compared with the tags last shown, since a stored tag may itself hold a comma.
  const [tagText, setTagText] = useState(value.tags.join(", "));
  const [shownTags, setShownTags] = useState(value.tags);
  if (!sameTags(shownTags, value.tags)) {
    setShownTags(value.tags);
    setTagText(value.tags.join(", "));
  }
  return (
    <div className="grid gap-3">
      <label className="grid gap-1 text-[11.5px]">
        <span className="section-label">name</span>
        <input
          className="input"
          value={value.name}
          maxLength={200}
          required
          disabled={disabled}
          onChange={(event) => onChange({ ...value, name: event.target.value })}
        />
      </label>
      <label className="grid gap-1 text-[11.5px]">
        <span className="section-label">description</span>
        <textarea
          className="input min-h-16"
          value={value.description}
          maxLength={4000}
          disabled={disabled}
          onChange={(event) => onChange({ ...value, description: event.target.value })}
        />
      </label>
      {/* A failed refetch keeps the cached registry's controls, with a Retry beside them. */}
      {registry.error ? (
        <p role="alert" className="font-mono text-[11.5px] text-danger">
          {registry.error.message}{" "}
          <button type="button" className="underline" onClick={() => void registry.refetch()}>
            Retry
          </button>
        </p>
      ) : null}
      {registry.data ? (
        registry.data.axes.map((axis) => {
          const field = AXIS_FIELDS[axis.axis];
          if (field === undefined) return null;
          return (
            <AxisControl
              key={axis.axis}
              axis={axis}
              keys={value[field]}
              disabled={disabled}
              onChange={(keys) => onChange({ ...value, [field]: keys })}
            />
          );
        })
      ) : registry.error ? null : (
        <p className="font-mono text-[11px] text-faint">loading taxonomy…</p>
      )}
      <label className="grid gap-1 text-[11.5px]">
        <span className="section-label">tags</span>
        <input
          className="input"
          value={tagText}
          placeholder="comma separated"
          disabled={disabled}
          onChange={(event) => {
            const tags = parseTags(event.target.value);
            setTagText(event.target.value);
            setShownTags(tags);
            onChange({ ...value, tags });
          }}
        />
      </label>
      {tagProblem(value.tags) ? (
        <p role="alert" className="font-mono text-[11px] text-danger">
          {tagProblem(value.tags)}
        </p>
      ) : null}
      <p className="font-mono text-[11px] text-faint">
        Visibility: private. Only you can see this benchmark and its tasks.
      </p>
    </div>
  );
}

/** Name, description, taxonomy terms picked from the registry, and tags for a custom benchmark. */
export function CustomBenchmarkForm({
  value,
  onChange,
  onSubmit,
  onCancel,
  submitLabel,
  busy,
  error,
}: {
  value: CustomBenchmarkFields;
  onChange: (value: CustomBenchmarkFields) => void;
  onSubmit: (value: CustomBenchmarkFields) => void;
  onCancel?: () => void;
  submitLabel: string;
  busy?: boolean;
  error?: string;
}) {
  const registry = useTaxonomyRegistry();
  /** Submits only when not busy and the fields satisfy the registry. */
  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!busy && benchmarkFieldsReady(value, registry.data)) onSubmit(value);
  }
  return (
    <form className="grid gap-3" onSubmit={submit}>
      <CustomBenchmarkFieldsEditor value={value} onChange={onChange} disabled={busy} />
      {error ? (
        <p role="alert" className="font-mono text-[11.5px] text-danger">
          {error}
        </p>
      ) : null}
      <div className="flex gap-2">
        <Button
          type="submit"
          variant="primary"
          disabled={busy || !benchmarkFieldsReady(value, registry.data)}
        >
          {submitLabel}
        </Button>
        {onCancel ? (
          <Button type="button" onClick={onCancel} disabled={busy}>
            Cancel
          </Button>
        ) : null}
      </div>
    </form>
  );
}
