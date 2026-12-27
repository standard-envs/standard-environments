"use client";

/**
 * Sampling for runs on one self-hosted model. The fields come from the API's
 * registry (`model.samplingFields`); a blank field uses the server's default.
 */

import { useEffect, useId, useRef, useState, type ReactNode } from "react";

import { Button } from "@/components/ui/button";
import { FieldHelp } from "@/components/ui/field-help";
import type { EndpointModel, SamplingField, SamplingValues } from "@/contracts";
import { cn } from "@/lib/utils";

const FIELD =
  "h-6 w-full rounded-sm border border-border bg-bg px-1.5 font-mono text-[10.5px] text-text outline-none focus:border-accent disabled:opacity-50";
const ANTHROPIC = "anthropic_compatible";
const ACTION_UNAVAILABLE = "Sampling cannot be saved in this view.";
const ANTHROPIC_NOTE =
  "Not applied for agents that use the Anthropic protocol, such as Claude Code.";

export type SettingsSave = () => Promise<boolean>;

export interface ModelSamplingFormProps {
  children?: ReactNode;
  applyLoad?: (automatic?: boolean) => Promise<void>;
  allowAutomaticLoad?: boolean;
  loadDirty?: boolean;
  loadInvalid?: boolean;
  onSaveReady?: (save: SettingsSave | null) => void;
  /** Runs when a save attempt starts, before calling `onSave` or `applyLoad`. */
  onSaveStart?: () => void;
  /** Runs once when `onSave` or `applyLoad` rejects, keeping edits and original error. */
  onSaveFailed?: () => Promise<void> | void;
  endpointId: string;
  model: EndpointModel;
  onSave: (
    endpointId: string,
    gatewayAlias: string,
    sampling: Readonly<Record<string, number | string | null>>,
  ) => Promise<void>;
  /** Mirrors unsaved or in-flight edits under this form's own id, so a launch
   *  gate can wait for the save and tell two forms on one model apart. */
  onPendingChange?: (pending: boolean, formId: string) => void;
}

const STORAGE_CAP = 2 ** 31 - 1;
// The fields sit in a `grid-cols-3`; a card in the last column opens leftward.
const COLUMNS = 3;

/** Whether the field's maximum is only the database column's limit, not a bound worth showing. */
function storageCapped(field: SamplingField): boolean {
  return field.maximum !== null && field.maximum >= STORAGE_CAP;
}

/** The accepted range in words, e.g. "0 to 2", "above 0, up to 1" or "0 or more". */
function rangeText(field: SamplingField): string {
  const lower = field.exclusiveMinimum
    ? `above ${field.minimum}`
    : `${field.minimum}`;
  if (field.maximum === null || storageCapped(field)) return `${lower} or more`;
  return field.exclusiveMinimum
    ? `${lower}, up to ${field.maximum}`
    : `${lower} to ${field.maximum}`;
}

/** What to type, for the field's help, e.g. "a whole number, 0 or more". */
function enterText(field: SamplingField): string {
  const range = rangeText(field);
  if (field.kind === "int") return `a whole number, ${range}`;
  return field.exclusiveMinimum ? `a number ${range}` : `a number from ${range}`;
}

/** A typed value as the value to save, `null` for blank, or why it is refused. */
function parseField(
  field: SamplingField,
  text: string,
): { value: number | string | null } | { error: string } {
  const trimmed = text.trim();
  if (!trimmed) return { value: null };
  // A choice comes from the field's own list, so it has nothing to refuse.
  if (field.kind === "choice") return { value: trimmed };
  const value = Number(trimmed);
  if (!Number.isFinite(value)) return { error: `${field.label} must be a number` };
  if (field.kind === "int" && !Number.isInteger(value)) {
    return { error: `${field.label} must be a whole number` };
  }
  const below = field.exclusiveMinimum
    ? value <= field.minimum
    : value < field.minimum;
  if (below) return { error: `${field.label} must be ${rangeText(field)}` };
  if (field.maximum !== null && value > field.maximum) {
    return storageCapped(field)
      ? { error: `${field.label} must be ${field.maximum} or less` }
      : { error: `${field.label} must be ${rangeText(field)}` };
  }
  return { value };
}

function stored(sampling: SamplingValues | null | undefined, name: string): string {
  const value = sampling?.[name];
  return value === undefined ? "" : String(value);
}

/** Render sampling fields with one save action for their owning settings form. */
export function ModelSamplingForm({
  endpointId,
  model,
  onSave,
  onPendingChange,
  children, applyLoad, allowAutomaticLoad = false, loadDirty = false, loadInvalid = false, onSaveReady, onSaveStart, onSaveFailed,
}: ModelSamplingFormProps) {
  const fields = model.samplingFields ?? [];
  const baseId = useId();
  // Edits are kept per field; an untouched field follows the model's saved value.
  const [edits, setEdits] = useState<Readonly<Record<string, string>>>({});
  const [saving, setSaving] = useState(false);
  const [failure, setFailure] = useState<string | null>(null);
  const text = (field: SamplingField) =>
    edits[field.name] ?? stored(model.sampling, field.name);
  const dirty = loadDirty || fields.some(
    (field) => text(field).trim() !== stored(model.sampling, field.name),
  );
  const pending = saving || dirty;
  const onPendingChangeRef = useRef(onPendingChange);
  useEffect(() => {
    onPendingChangeRef.current = onPendingChange;
  });
  useEffect(() => {
    onPendingChangeRef.current?.(pending, baseId);
  }, [pending, baseId]);
  // An unmount mid-save clears the gate, which is safe: the server serializes a
  // save with a submission (`_hold_sampling`), so a run launched then waits for
  // the save and freezes its values (review, 2026-10-04).
  useEffect(() => () => onPendingChangeRef.current?.(false, baseId), [baseId]);


  const parsed = fields.map((field) => ({ field, result: parseField(field, text(field)) }));
  const firstError = parsed.find(({ result }) => "error" in result)?.result;

  const saveRef = useRef<SettingsSave>(async () => false);
  useEffect(() => {
    onSaveReady?.(() => saveRef.current());
    return () => onSaveReady?.(null);
  }, [onSaveReady]);

  /** Save sampling and await verified load settings before releasing the launch. */
  async function performSave(automatic = false): Promise<boolean> {
    if (loadInvalid && !(automatic && allowAutomaticLoad)) return false;
    const sampling: Record<string, number | string | null> = {};
    for (const { field, result } of parsed) {
      if ("error" in result) return false;
      sampling[field.name] = result.value;
    }
    setSaving(true);
    setFailure(null);
    onSaveStart?.();
    try {
      await onSave(endpointId, model.gatewayAlias, sampling);
      await applyLoad?.(automatic);
      setEdits({});
      return true;
    } catch (error) {
      setFailure(error instanceof Error ? error.message : ACTION_UNAVAILABLE);
      try {
        await onSaveFailed?.();
      } catch {
        // Keep the original save/load error shown by the form.
      }
      return false;
    } finally {
      setSaving(false);
    }
  }

  const inFlight = useRef<Promise<boolean> | null>(null);
  /** Join an existing save when Run is pressed during a manual save. */
  function save(automatic = false): Promise<boolean> {
    if (inFlight.current) return inFlight.current;
    const pending = performSave(automatic).finally(() => { inFlight.current = null; });
    inFlight.current = pending;
    return pending;
  }
  useEffect(() => { saveRef.current = () => save(true); });
  if (fields.length === 0 && !children) return null;

  return (
    <form
      className="grid min-w-0 gap-1"
      aria-label={`${applyLoad ? "Settings" : "Sampling"} for ${model.displayName}`}
      onSubmit={(event) => {
        event.preventDefault();
        void save();
      }}
    >
      <div className="grid grid-cols-3 items-start gap-1.5">
        {fields.map((field, index) => {
          const inputId = `${baseId}-${field.name}`;
          const hintId = `${inputId}-range`;
          if (field.kind === "choice") {
            const choices = field.choices ?? [];
            const fixed = choices.length < 2;
            return (
              <div key={field.name} className="grid min-w-0 content-start gap-0.5 text-[10.5px] text-muted">
                <span className="flex items-center gap-1">
                  <label htmlFor={inputId}>{field.label}</label>
                  <FieldHelp
                    label={field.label}
                    what={field.description}
                    enter={choices.join(" or ")}
                    align={index % COLUMNS === COLUMNS - 1 ? "right" : "left"}
                  />
                </span>
                <select
                  id={inputId}
                  className={FIELD}
                  value={text(field)}
                  disabled={saving || fixed}
                  aria-describedby={hintId}
                  onChange={(event) =>
                    setEdits((current) => ({ ...current, [field.name]: event.target.value }))
                  }
                >
                  {choices.map((choice) => (
                    <option key={choice} value={choice}>
                      {choice}
                    </option>
                  ))}
                </select>
                <span id={hintId} className="text-[10px] leading-snug text-faint">
                  {fixed ? "fixed by this model" : choices.join(" or ")}
                </span>
              </div>
            );
          }
          return (
            <div key={field.name} className="grid min-w-0 content-start gap-0.5 text-[10.5px] text-muted">
              <span className="flex items-center gap-1">
                <label htmlFor={inputId}>{field.label}</label>
                <FieldHelp
                  label={field.label}
                  what={field.description}
                  enter={enterText(field)}
                  note={field.protocols.includes(ANTHROPIC) ? undefined : ANTHROPIC_NOTE}
                  align={index % COLUMNS === COLUMNS - 1 ? "right" : "left"}
                />
              </span>
              <input
                id={inputId}
                className={FIELD}
                inputMode="decimal"
                placeholder="server default"
                value={text(field)}
                disabled={saving}
                aria-describedby={hintId}
                onChange={(event) =>
                  setEdits((current) => ({ ...current, [field.name]: event.target.value }))
                }
              />
              <span id={hintId} className="text-[10px] leading-snug text-faint">
                {rangeText(field)}
              </span>
            </div>
          );
        })}
      </div>
      <fieldset disabled={saving} className="min-w-0">{children}</fieldset>
      <div className="flex min-w-0 items-center gap-2">
        {/* A real button, accented once there is an edit: as plain text it went unfound. */}
        <Button
          type="submit"
          variant={dirty ? "primary" : "default"}
          size="sm"
          disabled={saving || !dirty || loadInvalid || firstError !== undefined}
        >
          {saving ? "Saving…" : applyLoad ? "Save settings" : "Save sampling"}
        </Button>
        <p
          className={cn(
            "min-w-0 text-[10.5px]",
            firstError || failure ? "text-err" : "text-faint",
          )}
          role="status"
        >
          {firstError && "error" in firstError
            ? firstError.error
            : failure ??
              (applyLoad ? "Saves sampling and applies model load settings. Run also applies pending changes." : "Sent on every request of a run that does not set its own. Blank uses the server default.")}
        </p>
      </div>
    </form>
  );
}
