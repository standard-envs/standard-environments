"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useMemo, useRef, useState } from "react";
import { parse, stringify } from "yaml";

import { Button } from "@/components/ui/button";
import type { JsonValue } from "@/contracts";
import {
  AuthoringRequestError,
  type AuthoringConfigOperation,
  type AuthoringDiagnostic,
  type AuthoringFileMutation,
  type AuthoringTaskSchema,
  type DraftAuthoringWorkspace,
  compileDraftAuthoring,
  loadAuthoringTaskSchema,
  loadDraftTextFile,
  previewDraftAuthoring,
} from "@/data/authoring-client";
import { draftMutationKeys, queryKeys } from "@/data/hooks";

type JsonObject = Record<string, JsonValue>;
type SchemaNode = Record<string, JsonValue>;

const MAX_YAML_BYTES = 1_048_576;

function parseAuthoringYaml(source: string): JsonObject {
  const parsed: unknown = parse(source, { maxAliasCount: 100, strict: true });
  if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
    throw new Error("The YAML document must contain a top-level mapping.");
  }
  const normalized = JSON.parse(JSON.stringify(parsed)) as unknown;
  if (!normalized || typeof normalized !== "object" || Array.isArray(normalized)) {
    throw new Error("The YAML document must contain JSON-compatible values.");
  }
  return normalized as JsonObject;
}

function objectValue(value: JsonValue | undefined): JsonObject | undefined {
  return value && typeof value === "object" && !Array.isArray(value)
    ? (value as JsonObject)
    : undefined;
}

function resolveSchema(schema: AuthoringTaskSchema, node: SchemaNode): SchemaNode {
  const ref = typeof node.$ref === "string" ? node.$ref : undefined;
  if (!ref?.startsWith("#/$defs/")) return node;
  const defs = objectValue(schema.root.$defs);
  return objectValue(defs?.[ref.slice(8)]) ?? node;
}

function nonNullSchema(schema: AuthoringTaskSchema, node: SchemaNode): SchemaNode {
  const variants = Array.isArray(node.anyOf) ? node.anyOf : undefined;
  const selected = variants?.find(
    (variant) => objectValue(variant)?.type !== "null",
  );
  return resolveSchema(schema, objectValue(selected) ?? node);
}

function labelFor(key: string, node: SchemaNode) {
  return typeof node.title === "string"
    ? node.title
    : key.replaceAll("_", " ").replace(/^./, (letter) => letter.toUpperCase());
}

function hintFor(node: SchemaNode) {
  const pieces = [
    typeof node.description === "string" ? node.description : undefined,
    "default" in node ? `Default: ${JSON.stringify(node.default)}.` : undefined,
    typeof node.minimum === "number" ? `Minimum: ${node.minimum}.` : undefined,
    typeof node.maximum === "number" ? `Maximum: ${node.maximum}.` : undefined,
  ];
  return pieces.filter(Boolean).join(" ");
}

function ScalarField({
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
  path: readonly string[];
  value: JsonValue | undefined;
  required: boolean;
  onOperation: (operation: AuthoringConfigOperation) => void;
}) {
  const resolved = nonNullSchema(schema, node);
  const immutable = path.join(".") === "task.name";
  const nullable = Array.isArray(node.anyOf);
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
  const beginEditing = () => {
    setDraftState({ source: formattedValue, value: formattedValue });
    setEditing(true);
  };
  const updateDraft = (next: string) => setDraftState((current) => ({ ...current, value: next }));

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

  if (!present && nullable) {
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
        {!required && !immutable ? (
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
          onBlur={() => { commit(draft); setEditing(false); }}
          aria-label={labelFor(fieldKey, node)}
        />
      ) : options ? (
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
          onBlur={() => { commit(draft); setEditing(false); }}
          aria-label={labelFor(fieldKey, node)}
        />
      )}
      {jsonError ? <span role="alert" className="text-[11px] text-err">Invalid JSON: {jsonError}</span> : null}
    </label>
  );
}

function ConfigSection({
  schema,
  fieldKey,
  node,
  config,
  onOperation,
}: {
  schema: AuthoringTaskSchema;
  fieldKey: string;
  node: SchemaNode;
  config: Readonly<Record<string, JsonValue>>;
  onOperation: (operation: AuthoringConfigOperation) => void;
}) {
  const resolved = nonNullSchema(schema, node);
  const properties = objectValue(resolved.properties);
  const sectionValue = config[fieldKey];
  const required = new Set(Array.isArray(resolved.required) ? resolved.required.filter((value): value is string => typeof value === "string") : []);
  return (
    <details open={fieldKey === "task" || fieldKey === "environment"} className="border-b border-border">
      <summary className="cursor-pointer bg-panel px-3.5 py-2 text-[11px] font-semibold uppercase tracking-[0.1em] text-muted">
        {labelFor(fieldKey, node)}
      </summary>
      <div className="grid gap-2 p-3">
        {properties ? Object.entries(properties).map(([childKey, child]) => (
          <ScalarField
            key={`${fieldKey}.${childKey}`}
            schema={schema}
            node={objectValue(child) ?? {}}
            fieldKey={childKey}
            path={[fieldKey, childKey]}
            value={objectValue(sectionValue)?.[childKey]}
            required={required.has(childKey)}
            onOperation={onOperation}
          />
        )) : (
          <ScalarField
            schema={schema}
            node={node}
            fieldKey={fieldKey}
            path={[fieldKey]}
            value={sectionValue}
            required={false}
            onOperation={onOperation}
          />
        )}
      </div>
    </details>
  );
}

function Diagnostics({ diagnostics }: { diagnostics: readonly AuthoringDiagnostic[] }) {
  return (
    <section className="border-t border-border p-3" aria-label="Validation diagnostics">
      <h2 className="section-label mb-2">Validation</h2>
      {diagnostics.length === 0 ? (
        <p className="text-[11px] text-muted">No diagnostics from the current server preview.</p>
      ) : diagnostics.map((diagnostic, index) => (
        <p key={`${diagnostic.code}:${index}`} className={diagnostic.severity === "error" ? "text-[11px] text-err" : "text-[11px] text-muted"}>
          <code>{diagnostic.source}:{diagnostic.code}</code> — {diagnostic.message}
        </p>
      ))}
    </section>
  );
}

export function HarborAuthoringEditor({
  workspace,
  principalId,
  onStagedChange,
}: {
  workspace: DraftAuthoringWorkspace;
  principalId: string;
  /** Told while config operations or a file edit are staged but not yet compiled. */
  onStagedChange?: (staged: boolean) => void;
}) {
  const queryClient = useQueryClient();
  const queryKey = queryKeys.draftAuthoring(workspace.draftId, principalId);
  const schema = useQuery({
    queryKey: ["authoring-task-schema", principalId],
    queryFn: ({ signal }) => loadAuthoringTaskSchema(signal),
    staleTime: Infinity,
  });
  const [operations, setOperations] = useState<AuthoringConfigOperation[]>([]);
  const [preview, setPreview] = useState({
    taskToml: workspace.taskToml,
    config: workspace.config,
    diagnostics: workspace.diagnostics,
    valid: true,
    wouldChange: false,
  });
  const previewController = useRef<AbortController | undefined>(undefined);
  const compileController = useRef<AbortController | undefined>(undefined);
  const yamlInput = useRef<HTMLInputElement | null>(null);
  const [yamlError, setYamlError] = useState<string>();
  const firstBundleFile = workspace.tree.find(
    (entry) =>
      !entry.directory && !["task.toml", "instruction.md"].includes(entry.path),
  )?.path;
  const [selectedPath, setSelectedPath] = useState(firstBundleFile ?? "README.md");
  const [newPath, setNewPath] = useState("");
  const [fileContent, setFileContent] = useState("");
  const [fileDirty, setFileDirty] = useState(false);
  useEffect(() => {
    onStagedChange?.(operations.length > 0 || fileDirty);
  }, [operations.length, fileDirty, onStagedChange]);
  const schemaMatches = schema.data !== undefined && workspace.schemaDigest === schema.data.schemaDigest;

  const file = useQuery({
    queryKey: ["draft-text-file", workspace.draftId, workspace.revisionId, selectedPath],
    queryFn: ({ signal }) => loadDraftTextFile(workspace, selectedPath, signal),
    enabled: workspace.tree.some(
      (entry) => !entry.directory && entry.path === selectedPath,
    ),
    retry: false,
  });
  useEffect(() => {
    if (operations.length === 0 || !schemaMatches) return;
    const timer = setTimeout(() => {
      previewController.current?.abort();
      const controller = new AbortController();
      previewController.current = controller;
      void previewDraftAuthoring(workspace, schema.data.schemaDigest, operations, [], controller.signal)
        .then(setPreview)
        .catch((error: unknown) => {
          if (!controller.signal.aborted) setPreview((current) => ({ ...current, valid: false, diagnostics: [{ severity: "error", code: error instanceof AuthoringRequestError ? (error.code ?? "preview_failed") : "preview_failed", message: error instanceof Error ? error.message : "Preview failed", configPath: null, filePath: null, source: "authoring" }] }));
        });
    }, 350);
    return () => clearTimeout(timer);
  }, [operations, principalId, schema.data, schemaMatches, workspace]);

  const compile = useMutation({
    mutationKey: draftMutationKeys.write(workspace.draftId),
    mutationFn: async (fileMutations: readonly AuthoringFileMutation[] = []) => {
      compileController.current?.abort();
      const controller = new AbortController();
      compileController.current = controller;
      if (!schema.data || !schemaMatches) throw new Error("The draft schema changed. Reload before compiling.");
      return compileDraftAuthoring(workspace, schema.data.schemaDigest, operations, fileMutations, controller.signal);
    },
    onSuccess: (updated) => {
      setOperations([]);
      setFileDirty(false);
      queryClient.setQueryData(queryKey, updated);
    },
  });

  useEffect(() => () => {
    previewController.current?.abort();
    compileController.current?.abort();
  }, []);

  const properties = useMemo(() => objectValue(schema.data?.root.properties), [schema.data]);
  const stage = (operation: AuthoringConfigOperation) => {
    setOperations((current) => [...current.filter((item) => item.path.join(".") !== operation.path.join(".")), operation]);
  };
  const importYaml = async (file: File) => {
    try {
      if (file.size > MAX_YAML_BYTES) throw new Error("YAML files must be 1 MiB or smaller.");
      const imported = parseAuthoringYaml(await file.text());
      const importedTask = objectValue(imported.task);
      const currentTask = objectValue(displayConfig.task);
      if (typeof importedTask?.name === "string" && importedTask.name !== currentTask?.name) {
        throw new Error(`Task name must remain ${String(currentTask?.name ?? "the current draft name")}.`);
      }
      for (const [key, value] of Object.entries(imported)) {
        const nextValue = key === "task" && importedTask
          ? { ...importedTask, name: currentTask?.name ?? importedTask.name }
          : value;
        stage({ op: "set", path: [key], value: nextValue });
      }
      setYamlError(undefined);
    } catch (error) {
      setYamlError(error instanceof Error ? error.message : "Could not parse the YAML file.");
    } finally {
      if (yamlInput.current) yamlInput.current.value = "";
    }
  };
  const downloadYamlTemplate = () => {
    const blob = new Blob([
      `# General Environments Harbor task authoring template\n# Upload this file to merge its fields into the current draft.\n${stringify(displayConfig, { lineWidth: 100 })}`,
    ], { type: "application/yaml" });
    const url = URL.createObjectURL(blob);
    const anchor = document.createElement("a");
    anchor.href = url;
    const taskName = objectValue(displayConfig.task)?.name;
    anchor.download = `${typeof taskName === "string" ? taskName.split("/").at(-1) : "harbor-task"}.yaml`;
    anchor.click();
    URL.revokeObjectURL(url);
  };
  const activePreview = operations.length === 0
    ? {
        taskToml: workspace.taskToml,
        config: workspace.config,
        diagnostics: workspace.diagnostics,
        valid: true,
        wouldChange: false,
      }
    : preview;
  const displayConfig = activePreview.config;
  const displayedFileContent = fileDirty ? fileContent : (file.data ?? "");
  const textFiles = workspace.tree.filter(
    (entry) =>
      !entry.directory && !["task.toml", "instruction.md"].includes(entry.path),
  );

  return (
    <section className="border-t border-border" aria-label="Harbor task configuration">
      <div className="flex items-center gap-2 border-b border-border bg-panel px-3.5 py-2">
        <span className="section-label">Harbor configuration</span>
        {schema.data ? <span className="font-mono text-[10px] text-faint">Harbor {schema.data.harborVersion} · schema {schema.data.schemaVersion}</span> : null}
        <span className="flex-1" />
        <span className="font-mono text-[10px] text-muted">{operations.length ? `${operations.length} change${operations.length === 1 ? "" : "s"} staged` : "saved"}</span>
        <Button variant="primary" size="sm" disabled={!operations.length || !schemaMatches || !preview.valid || compile.isPending} onClick={() => compile.mutate([])}>
          {compile.isPending ? "Saving…" : "Save changes"}
        </Button>
      </div>
      {workspace.schemaDigest !== schema.data?.schemaDigest && schema.data ? (
        <p role="alert" className="m-3 rounded border border-err p-2 text-[11px] text-err">The draft schema changed. Reload before compiling.</p>
      ) : null}
      {compile.error ? (
        <p role="alert" className="m-3 rounded border border-err p-2 text-[11px] text-err">
          {compile.error instanceof AuthoringRequestError && compile.error.status === 409
            ? `Revision conflict. Your edits are preserved; reload revision ${compile.error.currentRevisionId ?? "shown by the server"}, then reapply them.`
            : `Compile failed: ${compile.error.message}`}
        </p>
      ) : null}
      {schema.isPending ? <p className="p-3 text-[11px] text-muted">Loading pinned Harbor schema…</p> : null}
      {schema.error ? <p role="alert" className="p-3 text-[11px] text-err">Schema unavailable: {schema.error.message}</p> : null}
      <details className="border-b border-border">
        <summary className="cursor-pointer bg-panel px-3.5 py-2 section-label">YAML import</summary>
        <div className="flex flex-wrap items-center gap-2 p-3">
          <p className="mr-auto text-[11px] text-muted">Upload a YAML mapping to stage Harbor fields, or download the current draft as a reusable template. Missing fields are left unchanged.</p>
          <input
            ref={yamlInput}
            className="sr-only"
            type="file"
            accept=".yaml,.yml,application/yaml,text/yaml"
            aria-label="Upload Harbor YAML"
            onChange={(event) => { const file = event.target.files?.[0]; if (file) void importYaml(file); }}
          />
          <Button size="sm" onClick={() => yamlInput.current?.click()}>Upload YAML</Button>
          <Button size="sm" onClick={downloadYamlTemplate}>Download template</Button>
          {yamlError ? <p role="alert" className="basis-full text-[11px] text-err">YAML import failed: {yamlError}</p> : null}
        </div>
      </details>
      {schema.data && properties ? Object.entries(properties).map(([fieldKey, node]) => (
        <ConfigSection key={fieldKey} schema={schema.data} fieldKey={fieldKey} node={objectValue(node) ?? {}} config={displayConfig} onOperation={stage} />
      )) : null}

      <details open className="border-b border-border">
        <summary className="cursor-pointer bg-panel px-3.5 py-2 section-label">Files</summary>
        <div className="grid min-h-72 grid-cols-[230px_1fr]">
          <div className="border-r border-border p-2">
            <div className="mb-2 flex gap-1">
              <input className="input min-w-0" aria-label="New text file path" placeholder="environment/Dockerfile" value={newPath} onChange={(event) => setNewPath(event.target.value)} />
              <Button size="sm" onClick={() => { if (newPath) { setSelectedPath(newPath); setFileContent(""); setFileDirty(true); setNewPath(""); } }}>Add</Button>
            </div>
            {textFiles.map((entry) => (
              <button key={entry.path} type="button" className={`block w-full truncate rounded px-2 py-1 text-left font-mono text-[11px] ${selectedPath === entry.path ? "bg-elev text-text" : "text-muted hover:bg-elev"}`} onClick={() => { setSelectedPath(entry.path); setFileDirty(false); }}>{entry.path}</button>
            ))}
          </div>
          <div className="grid grid-rows-[auto_1fr_auto]">
            <div className="border-b border-border px-3 py-2 font-mono text-[11px] text-muted">{selectedPath}</div>
            <textarea aria-label={`Edit ${selectedPath}`} className="min-h-64 resize-y bg-bg p-3 font-mono text-[12px] leading-5 outline-none" value={displayedFileContent} onChange={(event) => { setFileContent(event.target.value); setFileDirty(true); }} />
            <div className="flex justify-end gap-2 border-t border-border p-2">
              <Button variant="danger" size="sm" disabled={!schemaMatches || !textFiles.some((entry) => entry.path === selectedPath) || compile.isPending} onClick={() => compile.mutate([{ op: "delete", path: selectedPath }])}>Delete</Button>
              <Button variant="primary" size="sm" disabled={!schemaMatches || !fileDirty || compile.isPending} onClick={() => compile.mutate([{ op: "write_text", path: selectedPath, content: displayedFileContent }])}>Save file and compile</Button>
            </div>
          </div>
        </div>
      </details>

      <details open className="border-b border-border">
        <summary className="cursor-pointer bg-panel px-3.5 py-2 section-label">task.toml preview</summary>
        <pre data-testid="task-toml-preview" className="max-h-[520px] overflow-auto whitespace-pre-wrap p-3 font-mono text-[11px] leading-5 text-muted">{activePreview.taskToml}</pre>
      </details>
      <Diagnostics diagnostics={activePreview.diagnostics} />
    </section>
  );
}
