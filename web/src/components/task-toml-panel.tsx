"use client";

import Link from "next/link";
import { useMemo, useState } from "react";

import {
  ConfigSection,
  applyConfigOperations,
  objectValue,
  setOperation,
  stageOperation,
  valueAt,
} from "@/components/harbor-config-fields";
import { Button } from "@/components/ui/button";
import type { JsonValue, VerifierModes } from "@/contracts";
import {
  AuthoringRequestError,
  DraftHasChangesError,
  type AuthoringConfigOperation,
} from "@/data/authoring-client";
import { useAuthoringTaskSchema } from "@/data/hooks";

/**
 * A task's task.toml: every section of the pinned Harbor schema with its value, then
 * the raw file. When `onSave` is given, fields can be edited and saved as a new version.
 */
export function TaskTomlPanel({
  taskToml,
  config,
  verifierModes,
  devUserId,
  onSave,
  onClose,
}: {
  taskToml: string;
  /** Null when the stored file no longer parses; the raw file is still shown. */
  config: Readonly<Record<string, JsonValue>> | null;
  /** Null when the pinned Harbor no longer accepts the file. */
  verifierModes: VerifierModes | null;
  devUserId: string;
  onSave?: (schemaDigest: string, operations: readonly AuthoringConfigOperation[]) => Promise<unknown>;
  onClose?: () => void;
}) {
  const schema = useAuthoringTaskSchema(devUserId);
  // One edit per field the user touched, in order; the compiler's operations derive from them.
  const [edits, setEdits] = useState<AuthoringConfigOperation[]>([]);
  const [saving, setSaving] = useState(false);
  const [saveError, setSaveError] = useState<unknown>(null);
  const { operations, staged } = useMemo(() => compileEdits(config ?? {}, edits), [config, edits]);
  const editedPaths = useMemo(() => new Set(edits.map((item) => item.path.join("."))), [edits]);
  const properties = config ? objectValue(schema.data?.root.properties) : undefined;
  // Harbor's resolution describes the saved file, so it is hidden while edits are staged.
  const annotations = useMemo(
    () => (operations.length > 0 || !config || !verifierModes ? {} : verifierModeNotes(config, verifierModes)),
    [config, operations.length, verifierModes],
  );

  /** Keeps the latest edit of each field; unsetting an added field drops its edit. */
  const stage = (_operation: AuthoringConfigOperation, fieldEdit: AuthoringConfigOperation) => {
    setEdits((current) => {
      const others = current.filter((item) => item.path.join(".") !== fieldEdit.path.join("."));
      // An edit that leaves the field as saved (unsetting an absent one, or setting it back) drops out.
      const saved = valueAt(config ?? {}, fieldEdit.path);
      const restoresSaved =
        fieldEdit.op === "remove"
          ? saved === undefined
          : saved !== undefined && JSON.stringify(saved) === JSON.stringify(fieldEdit.value ?? null);
      return restoresSaved ? others : [...others, fieldEdit];
    });
    setSaveError(null);
  };
  /** Drops every staged edit and any save error. */
  const discard = () => {
    setEdits([]);
    setSaveError(null);
  };
  /** Saves the staged operations as the next version, then clears them. */
  const save = () => {
    if (!onSave || !schema.data) return;
    setSaving(true);
    setSaveError(null);
    onSave(schema.data.schemaDigest, operations)
      .then(discard)
      .catch((error: unknown) => setSaveError(error))
      .finally(() => setSaving(false));
  };

  return (
    <section aria-label="task.toml" className="flex min-h-0 flex-col">
      <div className="workspace-header flex h-[40px] shrink-0 items-center gap-2 overflow-x-auto px-3">
        <span className="section-label">task.toml</span>
        {schema.data ? (
          <span className="font-mono text-[10px] text-faint">
            Harbor {schema.data.harborVersion} · schema {schema.data.schemaVersion}
          </span>
        ) : null}
        <div className="flex-1" />
        {onClose ? (
          <Button size="sm" variant="ghost" aria-label="Close task.toml" onClick={onClose}>
            ×
          </Button>
        ) : null}
      </div>
      {edits.length > 0 ? (
        <div className="flex shrink-0 items-center gap-2 border-b border-border bg-panel px-3 py-1.5">
          <span className="font-mono text-[11px] text-warn">
            {edits.length} change{edits.length === 1 ? "" : "s"} staged
          </span>
          <div className="flex-1" />
          <Button size="sm" variant="ghost" disabled={saving} onClick={discard}>
            Discard
          </Button>
          <Button size="sm" variant="primary" disabled={saving || !schema.data} onClick={save}>
            {saving ? "Saving…" : "Save as new version"}
          </Button>
        </div>
      ) : null}
      {saveError ? <SaveError error={saveError} /> : null}
      <div className="min-h-0 flex-1 overflow-y-auto">
        {schema.error ? (
          <p role="alert" className="px-3.5 py-2 text-[11px] text-err">
            Schema unavailable: {schema.error.message}
          </p>
        ) : null}
        {schema.data && properties
          ? Object.entries(properties).map(([fieldKey, node]) => (
              <ConfigSection
                key={fieldKey}
                schema={schema.data}
                fieldKey={fieldKey}
                node={objectValue(node) ?? {}}
                config={staged}
                onOperation={stage}
                mode="read"
                editable={Boolean(onSave) && !saving}
                stagedPaths={editedPaths}
                annotations={annotations}
                defaultOpen={staged[fieldKey] !== undefined}
              />
            ))
          : null}
        {config === null ? (
          <p className="px-3.5 py-2 text-[11px] text-warn">
            This task.toml does not parse, so only the raw file is shown.
          </p>
        ) : null}
        {schema.isPending ? (
          <p className="px-3.5 py-2 font-mono text-[11px] text-faint">loading the Harbor schema…</p>
        ) : null}
        <details open={config === null} className="px-3.5 py-2">
          <summary className="cursor-pointer font-mono text-[11.5px] text-faint">
            Raw task.toml{operations.length > 0 ? " (as saved; staged changes are not in it yet)" : ""}
          </summary>
          <pre
            data-testid="task-toml-source"
            className="mt-1.5 overflow-auto rounded-[var(--radius)] border border-border bg-elev p-2.5 font-mono text-[11.5px] leading-relaxed"
          >
            {taskToml}
          </pre>
        </details>
      </div>
    </section>
  );
}

/** The compiler's operations for the field edits, each built on the file the earlier ones leave. */
function compileEdits(
  config: Readonly<Record<string, JsonValue>>,
  edits: readonly AuthoringConfigOperation[],
): { operations: AuthoringConfigOperation[]; staged: Record<string, JsonValue> } {
  let staged = config as Record<string, JsonValue>;
  let operations: AuthoringConfigOperation[] = [];
  for (const fieldEdit of edits) {
    if (fieldEdit.op === "remove" && valueAt(staged, fieldEdit.path) === undefined) continue;
    const operation =
      fieldEdit.op === "set" ? setOperation(staged, fieldEdit.path, fieldEdit.value ?? null) : fieldEdit;
    operations = stageOperation(operations, operation);
    staged = applyConfigOperations(staged, [operation]);
  }
  return { operations, staged };
}

/** "runs separate" beside each verifier mode, saying when a step inherits the task's. */
function verifierModeNotes(
  config: Readonly<Record<string, JsonValue>>,
  modes: VerifierModes,
): Record<string, string> {
  const steps = Array.isArray(config.steps) ? config.steps : [];
  const notes: Record<string, string> = { "verifier.environment_mode": `runs ${modes.task}` };
  modes.steps.forEach((mode, index) => {
    const own = objectValue(objectValue(steps[index] as JsonValue)?.verifier);
    const inherited = own?.environment_mode == null && own?.environment == null;
    notes[`steps.${index}.verifier.environment_mode`] =
      `runs ${mode}${inherited ? " · inherited from [verifier]" : ""}`;
  });
  return notes;
}

/** Why a save failed, with a link to the draft when its own edits are in the way. */
function SaveError({ error }: { error: unknown }) {
  if (error instanceof DraftHasChangesError) {
    return (
      <p role="alert" className="border-b border-border px-3 py-2 text-[11px] text-err">
        {error.message}{" "}
        <Link className="underline" href={`/tasks/drafts/${error.draftId}`}>
          Open the draft
        </Link>
      </p>
    );
  }
  const message =
    error instanceof AuthoringRequestError && error.status === 409
      ? "The task changed while you were editing. Reload and reapply your changes."
      : error instanceof Error
        ? error.message
        : "Save failed";
  return (
    <p role="alert" className="border-b border-border px-3 py-2 text-[11px] text-err">
      Save failed: {message}
    </p>
  );
}
