"use client";

import { useState } from "react";

import { Button } from "@/components/ui/button";
import type { JsonValue } from "@/contracts";
import type { AuthoringConfigOperation, AuthoringTaskSchema } from "@/data/authoring-client";

export type JsonObject = Record<string, JsonValue>;
type SchemaNode = Record<string, JsonValue>;
type ConfigPath = readonly (string | number)[];
type FieldMode = "edit" | "read";

/** The value as an object, or undefined when it is anything else. */
export function objectValue(value: JsonValue | undefined): JsonObject | undefined {
  return value && typeof value === "object" && !Array.isArray(value)
    ? (value as JsonObject)
    : undefined;
}

/** Follows a local `#/$defs/` reference; any other node is returned as is. */
function resolveSchema(schema: AuthoringTaskSchema, node: SchemaNode): SchemaNode {
  const ref = typeof node.$ref === "string" ? node.$ref : undefined;
  if (!ref?.startsWith("#/$defs/")) return node;
  const defs = objectValue(schema.root.$defs);
  return objectValue(defs?.[ref.slice(8)]) ?? node;
}

/** The first non-null `anyOf` variant, resolved, or the node itself. */
function nonNullSchema(schema: AuthoringTaskSchema, node: SchemaNode): SchemaNode {
  const variants = Array.isArray(node.anyOf) ? node.anyOf : undefined;
  const selected = variants?.find(
    (variant) => objectValue(variant)?.type !== "null",
  );
  return resolveSchema(schema, objectValue(selected) ?? node);
}

/** Whether the schema lets this field be absent or null. */
function isNullable(node: SchemaNode): boolean {
  return Array.isArray(node.anyOf);
}

/** The schema title, or the key spelled as words. */
function labelFor(key: string, node: SchemaNode) {
  return typeof node.title === "string"
    ? node.title
    : key.replaceAll("_", " ").replace(/^./, (letter) => letter.toUpperCase());
}

/** The schema description and bounds as one sentence for the field hint. */
function hintFor(node: SchemaNode) {
  const pieces = [
    typeof node.description === "string" ? node.description : undefined,
    "default" in node ? `Default: ${JSON.stringify(node.default)}.` : undefined,
    typeof node.minimum === "number" ? `Minimum: ${node.minimum}.` : undefined,
    typeof node.maximum === "number" ? `Maximum: ${node.maximum}.` : undefined,
  ];
  return pieces.filter(Boolean).join(" ");
}

/** Whether a config edit cannot change the field: the task's name, or a step's, which names its folder. */
function isImmutablePath(path: ConfigPath): boolean {
  return path.join(".") === "task.name" || (path.length === 3 && path[0] === "steps" && path[2] === "name");
}

/** The value at a path, or undefined when any part of the path is missing. */
export function valueAt(config: JsonValue | undefined, path: ConfigPath): JsonValue | undefined {
  let node = config;
  for (const part of path) {
    if (node === null || typeof node !== "object") return undefined;
    node = (node as Record<string | number, JsonValue>)[part];
  }
  return node;
}

/**
 * A set the compiler can apply: it refuses a path whose parent is missing, so the
 * value is nested under the deepest table that exists (`steps[1].verifier = {…}`).
 */
export function setOperation(
  config: JsonObject,
  path: ConfigPath,
  value: JsonValue,
): AuthoringConfigOperation {
  let depth = path.length - 1;
  while (depth > 0 && objectValue(valueAt(config, path.slice(0, depth))) === undefined) {
    depth -= 1;
  }
  if (depth === path.length - 1 || path.slice(depth + 1).some((part) => typeof part !== "string")) {
    return { op: "set", path, value };
  }
  const nested = path
    .slice(depth + 1)
    .reduceRight<JsonValue>((inner, part) => ({ [part as string]: inner }), value);
  return { op: "set", path: path.slice(0, depth + 1), value: nested };
}

/**
 * Adds one operation to the staged list without overlapping paths, which the compiler
 * refuses: an edit beneath a staged set of its table joins that set's value.
 */
export function stageOperation(
  staged: readonly AuthoringConfigOperation[],
  operation: AuthoringConfigOperation,
): AuthoringConfigOperation[] {
  const within = (inner: ConfigPath, outer: ConfigPath) =>
    inner.length >= outer.length && outer.every((part, index) => inner[index] === part);
  const ancestor = staged.find(
    (item) => item.op === "set" && item.path.length < operation.path.length && within(operation.path, item.path),
  );
  if (ancestor) {
    const value = applyConfigOperations({ value: ancestor.value ?? null } as JsonObject, [
      { ...operation, path: ["value", ...operation.path.slice(ancestor.path.length)] },
    ]).value;
    return staged.map((item) => (item === ancestor ? { ...ancestor, value } : item));
  }
  return [...staged.filter((item) => !within(item.path, operation.path)), operation];
}

/** The staged operations applied locally, so a panel shows what Save will write. */
export function applyConfigOperations(
  config: JsonObject,
  operations: readonly AuthoringConfigOperation[],
): JsonObject {
  const next = structuredClone(config);
  for (const operation of operations) {
    const parent = valueAt(next, operation.path.slice(0, -1));
    if (parent === null || typeof parent !== "object") continue;
    const key = operation.path.at(-1) as string | number;
    const target = parent as Record<string | number, JsonValue>;
    if (operation.op === "set") target[key] = operation.value ?? null;
    else if (operation.op === "remove") delete target[key];
  }
  return next;
}

/** One value as a short line of text for read mode. */
function formatValue(value: JsonValue): string {
  return typeof value === "string" ? value : JSON.stringify(value);
}

/** One schema field as an input; a choice lists "unset" when the schema lets it be absent. */
export function ScalarField({
  schema,
  node,
  fieldKey,
  path,
  value,
  required,
  onOperation,
}: {
  schema: AuthoringTaskSchema;
  node: SchemaNode;
  fieldKey: string;
  path: ConfigPath;
  value: JsonValue | undefined;
  required: boolean;
  onOperation: (operation: AuthoringConfigOperation) => void;
}) {
  const resolved = nonNullSchema(schema, node);
  const immutable = isImmutablePath(path);
  const nullable = isNullable(node);
  const present = value !== undefined && value !== null;
  const options = Array.isArray(resolved.enum) ? resolved.enum : undefined;
  const type = typeof resolved.type === "string" ? resolved.type : "object";
  const complex = type === "object" || type === "array" || !["string", "number", "integer", "boolean"].includes(type);
  const formattedValue = complex
    ? JSON.stringify(value ?? resolved.default ?? (type === "array" ? [] : {}), null, 2)
    : String(value ?? resolved.default ?? "");
  const [draftState, setDraftState] = useState({ source: formattedValue, value: formattedValue });
  const [editing, setEditing] = useState(false);
  const [jsonError, setJsonError] = useState<string>();
  const draft = !editing && draftState.source !== formattedValue ? formattedValue : draftState.value;
  /** Starts an edit from the value the field shows now. */
  const beginEditing = () => {
    setDraftState({ source: formattedValue, value: formattedValue });
    setEditing(true);
  };
  /** Keeps the typed text without staging it. */
  const updateDraft = (next: string) => setDraftState((current) => ({ ...current, value: next }));

  /** Parses the text by the field's type and stages it as a set. */
  const commit = (raw: string) => {
    let next: JsonValue;
    try {
      if (complex) next = JSON.parse(raw) as JsonValue;
      else if (type === "boolean") next = raw === "true";
      else if (type === "number" || type === "integer") next = Number(raw);
      else next = raw;
    } catch (error) {
      setJsonError(error instanceof Error ? error.message : "Invalid JSON");
      return;
    }
    setJsonError(undefined);
    onOperation({ op: "set", path, value: next });
  };

  // A nullable choice offers "unset" in its own list, so it needs no Add step.
  if (!present && nullable && !options) {
    return (
      <div className="rounded border border-border-soft bg-panel p-2">
        <div className="flex items-center gap-2">
          <span className="text-[12px] font-medium">{labelFor(fieldKey, node)}</span>
          <span className="font-mono text-[10px] text-faint">optional</span>
          <Button size="sm" className="ml-auto" onClick={() => commit(draft)}>
            Add
          </Button>
        </div>
        {hintFor(node) ? <p className="mt-1 text-[11px] text-muted">{hintFor(node)}</p> : null}
      </div>
    );
  }

  return (
    <label className="grid gap-1 rounded border border-border-soft bg-panel p-2">
      <span className="flex items-center gap-2">
        <span className="text-[12px] font-medium">{labelFor(fieldKey, node)}</span>
        <code className="text-[10px] text-faint">{path.join(".")}</code>
        {!required ? <span className="text-[10px] text-faint">optional</span> : null}
        {!required && !immutable && present ? (
          <Button
            type="button"
            size="sm"
            variant="ghost"
            className="ml-auto"
            onClick={() => onOperation({ op: "remove", path })}
          >
            Remove
          </Button>
        ) : null}
      </span>
      {hintFor(node) || immutable ? (
        <span className="text-[11px] leading-4 text-muted">
          {immutable ? "Task identity is fixed when the draft is created. " : ""}
          {hintFor(node)}
        </span>
      ) : null}
      {complex ? (
        <textarea
          className="input min-h-24 resize-y font-mono text-[11px]"
          value={draft}
          disabled={immutable}
          onFocus={beginEditing}
          onChange={(event) => updateDraft(event.target.value)}
          onBlur={() => { if (draft !== formattedValue) commit(draft); setEditing(false); }}
          aria-label={labelFor(fieldKey, node)}
        />
      ) : options ? (
        <select
          className="input"
          value={present ? draft : ""}
          disabled={immutable}
          onChange={(event) => {
            const next = event.target.value;
            updateDraft(next);
            if (next === "") onOperation({ op: "remove", path });
            else commit(next);
          }}
          aria-label={labelFor(fieldKey, node)}
        >
          {nullable || !present ? <option value="">unset</option> : null}
          {options.map((option) => (
            <option key={String(option)} value={String(option)}>{String(option)}</option>
          ))}
        </select>
      ) : type === "boolean" ? (
        <select
          className="input"
          value={draft}
          disabled={immutable}
          onChange={(event) => {
            updateDraft(event.target.value);
            commit(event.target.value);
          }}
          aria-label={labelFor(fieldKey, node)}
        >
          <option value="true">true</option>
          <option value="false">false</option>
        </select>
      ) : (
        <input
          className="input"
          type={type === "number" || type === "integer" ? "number" : "text"}
          value={draft}
          disabled={immutable}
          onFocus={beginEditing}
          onChange={(event) => updateDraft(event.target.value)}
          onBlur={() => { if (draft !== formattedValue) commit(draft); setEditing(false); }}
          aria-label={labelFor(fieldKey, node)}
        />
      )}
      {jsonError ? <span role="alert" className="text-[11px] text-err">Invalid JSON: {jsonError}</span> : null}
    </label>
  );
}

/** A leaf in read mode: its value or default, and an Edit that opens the input. */
function ReadField({
  schema,
  node,
  fieldKey,
  path,
  value,
  required,
  editable,
  staged,
  annotation,
  onOperation,
}: {
  schema: AuthoringTaskSchema;
  node: SchemaNode;
  fieldKey: string;
  path: ConfigPath;
  value: JsonValue | undefined;
  required: boolean;
  editable: boolean;
  staged: boolean;
  annotation?: string;
  onOperation: (operation: AuthoringConfigOperation) => void;
}) {
  const [editing, setEditing] = useState(false);
  const label = labelFor(fieldKey, node);
  if (editing) {
    return (
      <div className="grid gap-1">
        <ScalarField
          schema={schema}
          node={node}
          fieldKey={fieldKey}
          path={path}
          value={value}
          required={required}
          onOperation={(operation) => {
            onOperation(operation);
            setEditing(false);
          }}
        />
        <Button size="sm" variant="ghost" className="justify-self-end" onClick={() => setEditing(false)}>
          Done
        </Button>
      </div>
    );
  }
  const present = value !== undefined && value !== null;
  const fallback = node.default ?? nonNullSchema(schema, node).default;
  return (
    <div className="flex items-baseline gap-2 py-0.5 text-[11.5px]" title={hintFor(node) || undefined}>
      <span className="w-[170px] shrink-0 truncate text-muted">{label}</span>
      {present ? (
        <span className="min-w-0 flex-1 break-all font-mono">{formatValue(value)}</span>
      ) : (
        <span className="min-w-0 flex-1 font-mono text-faint">
          unset{fallback == null ? "" : ` · default ${formatValue(fallback)}`}
        </span>
      )}
      {annotation ? <span className="shrink-0 font-mono text-[10.5px] text-accent">{annotation}</span> : null}
      {staged ? <span className="font-mono text-[10px] text-warn">staged</span> : null}
      {editable && !isImmutablePath(path) ? (
        <Button size="sm" variant="ghost" aria-label={`Edit ${path.join(".")}`} onClick={() => setEditing(true)}>
          Edit
        </Button>
      ) : null}
    </div>
  );
}

interface NodeContext {
  readonly schema: AuthoringTaskSchema;
  readonly mode: FieldMode;
  readonly editable: boolean;
  readonly stagedPaths: ReadonlySet<string>;
  readonly annotations: Readonly<Record<string, string>>;
  readonly onOperation: (operation: AuthoringConfigOperation) => void;
}

/** The item schema of an array of tables, when it has named fields. */
function tableItems(context: NodeContext, resolved: SchemaNode): SchemaNode | undefined {
  if (resolved.type !== "array") return undefined;
  const items = objectValue(resolved.items);
  if (!items) return undefined;
  const item = nonNullSchema(context.schema, items);
  return objectValue(item.properties) ? item : undefined;
}

/** One field: a group for a table, one group per row of an array of tables, else a leaf. */
function ConfigNode({
  context,
  node,
  fieldKey,
  path,
  value,
  required,
}: {
  context: NodeContext;
  node: SchemaNode;
  fieldKey: string;
  path: ConfigPath;
  value: JsonValue | undefined;
  required: boolean;
}) {
  const resolved = nonNullSchema(context.schema, node);
  const properties = objectValue(resolved.properties);
  const label = labelFor(fieldKey, node);
  // An absent optional table stays one field, so it is added whole rather than key by key.
  if (properties && (objectValue(value) || !isNullable(node))) {
    return (
      <details open={context.mode === "edit"} className="rounded border border-border-soft">
        <summary className="cursor-pointer px-2 py-1 text-[11.5px] font-medium">
          {label} <code className="text-[10px] text-faint">{path.join(".")}</code>
        </summary>
        <div className="grid gap-1 px-2 pb-2">
          <ConfigFields
            context={context}
            node={resolved}
            path={path}
            value={objectValue(value)}
          />
        </div>
      </details>
    );
  }
  const items = tableItems(context, resolved);
  if (items && Array.isArray(value) && value.length > 0) {
    return (
      <div className="grid gap-1">
        {value.map((row, index) => {
          const name = objectValue(row)?.name;
          return (
            <details key={index} open className="rounded border border-border-soft">
              <summary className="cursor-pointer px-2 py-1 text-[11.5px] font-medium">
                {label} {index + 1}
                {typeof name === "string" ? ` · ${name}` : ""}{" "}
                <code className="text-[10px] text-faint">{[...path, index].join(".")}</code>
              </summary>
              <div className="grid gap-1 px-2 pb-2">
                <ConfigFields
                  context={context}
                  node={items}
                  path={[...path, index]}
                  value={objectValue(row)}
                />
              </div>
            </details>
          );
        })}
        {context.mode === "edit" ? (
          <details className="rounded border border-border-soft">
            <summary className="cursor-pointer px-2 py-1 text-[11px] text-muted">Edit {label} as JSON</summary>
            <div className="p-2">
              <ConfigLeaf context={context} node={node} fieldKey={fieldKey} path={path} value={value} required={required} />
            </div>
          </details>
        ) : null}
      </div>
    );
  }
  return <ConfigLeaf context={context} node={node} fieldKey={fieldKey} path={path} value={value} required={required} />;
}

/** A leaf in the context's mode. */
function ConfigLeaf({
  context,
  node,
  fieldKey,
  path,
  value,
  required,
}: {
  context: NodeContext;
  node: SchemaNode;
  fieldKey: string;
  path: ConfigPath;
  value: JsonValue | undefined;
  required: boolean;
}) {
  return context.mode === "read" ? (
    <ReadField
      schema={context.schema}
      node={node}
      fieldKey={fieldKey}
      path={path}
      value={value}
      required={required}
      editable={context.editable}
      staged={context.stagedPaths.has(path.join("."))}
      annotation={context.annotations[path.join(".")]}
      onOperation={context.onOperation}
    />
  ) : (
    <ScalarField
      schema={context.schema}
      node={node}
      fieldKey={fieldKey}
      path={path}
      value={value}
      required={required}
      onOperation={context.onOperation}
    />
  );
}

/** Every property of a resolved table schema, each as its own node. */
function ConfigFields({
  context,
  node,
  path,
  value,
}: {
  context: NodeContext;
  node: SchemaNode;
  path: ConfigPath;
  value: JsonObject | undefined;
}) {
  const properties = objectValue(node.properties) ?? {};
  const required = new Set(Array.isArray(node.required) ? node.required.filter((key): key is string => typeof key === "string") : []);
  return (
    <>
      {Object.entries(properties).map(([childKey, child]) => (
        <ConfigNode
          key={childKey}
          context={context}
          node={objectValue(child) ?? {}}
          fieldKey={childKey}
          path={[...path, childKey]}
          value={value?.[childKey]}
          required={required.has(childKey)}
        />
      ))}
    </>
  );
}

/**
 * One top-level task.toml section, from the pinned Harbor schema. Edit mode shows
 * inputs; read mode shows values with an Edit per field when `editable`.
 */
export function ConfigSection({
  schema,
  fieldKey,
  node,
  config,
  baseConfig = config,
  onOperation,
  mode = "edit",
  editable = true,
  stagedPaths = new Set(),
  annotations = {},
  defaultOpen,
}: {
  schema: AuthoringTaskSchema;
  fieldKey: string;
  node: SchemaNode;
  config: Readonly<Record<string, JsonValue>>;
  /** The config the next operation applies to: the saved one plus earlier staged operations. */
  baseConfig?: Readonly<Record<string, JsonValue>>;
  /** Told the operation to stage and the field edit it came from, at the field's own path. */
  onOperation: (operation: AuthoringConfigOperation, fieldEdit: AuthoringConfigOperation) => void;
  mode?: FieldMode;
  editable?: boolean;
  stagedPaths?: ReadonlySet<string>;
  /** Read mode: a note shown beside the field at each dotted path. */
  annotations?: Readonly<Record<string, string>>;
  defaultOpen?: boolean;
}) {
  const resolved = nonNullSchema(schema, node);
  const properties = objectValue(resolved.properties);
  const sectionValue = config[fieldKey];
  const context: NodeContext = {
    schema,
    mode,
    editable,
    stagedPaths,
    annotations,
    onOperation: (operation) => {
      if (operation.op === "set") {
        onOperation(setOperation(baseConfig as JsonObject, operation.path, operation.value ?? null), operation);
      } else if (valueAt(baseConfig as JsonObject, operation.path) !== undefined) {
        onOperation(operation, operation);
      }
    },
  };
  return (
    <details open={defaultOpen ?? (fieldKey === "task" || fieldKey === "environment")} className="border-b border-border">
      <summary className="cursor-pointer bg-panel px-3.5 py-2 text-[11px] font-semibold uppercase tracking-[0.1em] text-muted">
        {labelFor(fieldKey, node)}
      </summary>
      <div className={mode === "read" ? "grid gap-1 px-3.5 py-2" : "grid gap-2 p-3"}>
        {properties ? (
          <ConfigFields context={context} node={resolved} path={[fieldKey]} value={objectValue(sectionValue)} />
        ) : (
          <ConfigNode
            context={context}
            node={node}
            fieldKey={fieldKey}
            path={[fieldKey]}
            value={sectionValue}
            required={false}
          />
        )}
      </div>
    </details>
  );
}
