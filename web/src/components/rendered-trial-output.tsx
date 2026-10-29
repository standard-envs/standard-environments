"use client";

import { useQuery } from "@tanstack/react-query";
import { useMemo, useState } from "react";
import { z } from "zod";

import {
  createOutputComment,
  fetchOutputComments,
  type CommentTarget,
} from "@/data/trial-output-comments";
import {
  fetchTrialOutput,
  fetchTrialTrace,
  type TrialOutputContent,
} from "@/data/trial-stream";
import { renderedOutputDocument } from "@/lib/rendered-output";

export interface RenderedOutputItem {
  readonly archive: string | null;
  readonly finalStepName?: string | null;
  readonly member: {
    readonly name: string;
    readonly mediaType: string;
    readonly sizeBytes: number;
  };
}

interface ReviewBundle {
  original: RenderedOutputItem;
  revised: RenderedOutputItem;
  changes: RenderedOutputItem;
  provenance: RenderedOutputItem;
  workflow: RenderedOutputItem;
}

const sha256 = z.string().regex(/^[a-f0-9]{64}$/);
const changeSchema = z.object({
  id: z.string().regex(/^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$/),
  title: z.string().optional(),
  original_anchor: z.string(),
  revised_anchor: z.string(),
  original_quote: z.string(),
  revised_quote: z.string(),
  reason: z.string(),
  source_references: z.array(z.string()),
});
const workflowSchema = z.object({
  completion_reason: z.enum(["source_gate_met", "round_cap", "invalid_handoff"]),
  round: z.number().int().positive(),
  round_cap: z.number().int().positive(),
  source_reason: z.string().optional(),
});
const provenanceSchema = z.object({
  baseline_sha256: sha256,
  output_sha256: z.record(z.string(), sha256),
});
const changesSchema = z.object({
  changes: z.array(changeSchema).refine(
    (changes) => new Set(changes.map((change) => change.id)).size === changes.length,
    "Change IDs must be unique",
  ),
});

/** Parse retained metadata without substituting incomplete or invalid JSON. */
function parseDocument(text: string): unknown {
  try {
    return JSON.parse(text);
  } catch {
    return null;
  }
}

/** Read retained text through the existing scrubbed preview authority. */
async function readOutput(
  trialId: string,
  item: RenderedOutputItem,
): Promise<TrialOutputContent | null> {
  return item.archive
    ? fetchTrialOutput(trialId, item.archive, item.member.name)
    : fetchTrialTrace(trialId, item.member.name);
}

/** Preserve native fragment navigation without executing any document scripts. */
export function HtmlOutput({
  content,
  anchor,
}: {
  content: TrialOutputContent;
  anchor?: string;
}) {
  const [source, setSource] = useState(false);
  const document = useMemo(
    () => content.truncated || typeof window === "undefined"
      ? null
      : renderedOutputDocument(content.text, anchor),
    [content, anchor],
  );
  if (content.truncated) {
    return (
      <p role="status">
        This HTML exceeds the complete preview limit. Download the complete file to review it.
      </p>
    );
  }
  if (document === null) return <p role="status">Preparing rendered output…</p>;
  return (
    <div className="space-y-2">
      <button
        type="button"
        aria-pressed={source}
        onClick={() => setSource((value) => !value)}
        className="text-sm underline"
      >
        {source ? "Rendered view" : "View source"}
      </button>
      {source ? (
        <pre className="max-h-[65vh] overflow-auto whitespace-pre-wrap text-xs">
          {content.text}
        </pre>
      ) : (
        <iframe
          title="Rendered output"
          sandbox=""
          referrerPolicy="no-referrer"
          srcDoc={document}
          className="h-[65vh] w-full border border-border bg-white"
        />
      )}
    </div>
  );
}

/** Store overall and per-change feedback against the displayed immutable digest. */
function OutputComments({
  trialId,
  target,
  changeId,
  devUserId,
}: {
  trialId: string;
  target: CommentTarget;
  changeId: string | null;
  devUserId: string;
}) {
  const comments = useQuery({
    queryKey: ["output-comments", trialId, target, devUserId],
    queryFn: () => fetchOutputComments(trialId, target),
  });
  const [body, setBody] = useState("");
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const visible = comments.data?.filter((comment) => comment.change_id === changeId);
  return (
    <div className="space-y-3 py-3">
      <h4 className="text-sm font-medium">
        {changeId ? `Comments on ${changeId}` : "Overall comments"}
      </h4>
      {comments.isPending ? (
        <p>Loading comments…</p>
      ) : comments.error ? (
        <p role="alert">Failed to load comments: {comments.error.message}</p>
      ) : visible?.length ? (
        visible.map((comment) => (
          <article key={comment.id} className="border-l border-border pl-3 text-sm">
            <p className="text-faint">
              {comment.author} · {" "}
              <time dateTime={comment.created_at}>
                {new Date(comment.created_at).toLocaleString()}
              </time>
            </p>
            <p className="whitespace-pre-wrap">{comment.body}</p>
          </article>
        ))
      ) : (
        <p className="text-sm text-faint">No comments yet.</p>
      )}
      <form
        onSubmit={async (event) => {
          event.preventDefault();
          setSaving(true);
          setError(null);
          try {
            await createOutputComment(trialId, target, body, changeId);
            setBody("");
            await comments.refetch();
          } catch (failure) {
            setError(failure instanceof Error ? failure.message : "Comment could not be saved");
          } finally {
            setSaving(false);
          }
        }}
        className="space-y-2"
      >
        <label className="block text-sm">
          Add comment
          <textarea
            value={body}
            onChange={(event) => setBody(event.target.value)}
            maxLength={4000}
            required
            className="block min-h-24 w-full border border-border bg-panel p-2"
          />
        </label>
        <button
          type="submit"
          disabled={saving || !body.trim()}
          className="border border-border px-3 py-1 text-sm"
        >
          {saving ? "Saving…" : "Save comment"}
        </button>
        {error ? <p role="alert" className="text-err">{error}</p> : null}
      </form>
    </div>
  );
}

/** An archive or member can identify its step; conflicting scopes are ambiguous. */
function outputStep(item: RenderedOutputItem): string | null | undefined {
  const names = new Set(
    [item.archive, item.member.name].flatMap((path) => {
      const step = path?.match(/(?:^|\/)steps\/([^/]+)\/artifacts(?:\/|$)/)?.[1];
      return step ? [step] : [];
    }),
  );
  return names.size > 1 ? undefined : [...names][0] ?? null;
}

/** Select one complete bundle from the final executed step, never a prior round. */
export function reviewBundle(items: readonly RenderedOutputItem[]): ReviewBundle | null {
  let candidates = items.filter((item) => item.member.name.split("/").at(-1) === "revised.html");
  const finalSteps = new Set(items.flatMap((item) => item.finalStepName ? [item.finalStepName] : []));
  if (finalSteps.size > 1) return null;
  if (finalSteps.size === 1 || candidates.some((item) => outputStep(item) !== null)) {
    const finalStep = [...finalSteps][0];
    if (!finalStep) return null;
    candidates = candidates.filter((item) => outputStep(item) === finalStep);
  }
  const finalOutputs = candidates.filter((item) => /(?:^|\/)output\/revised\.html$/.test(item.member.name));
  candidates = finalOutputs.length
    ? finalOutputs
    : candidates.filter((item) => !/(?:^|\/)rounds\//.test(item.member.name));
  if (candidates.length !== 1) return null;
  const revised = candidates[0]!;
  const prefix = revised.member.name.slice(0, -"revised.html".length);
  /** Find one sibling artifact in the selected revision's archive and directory. */
  const sibling = (name: string) => items.filter(
    (item) => item.archive === revised.archive && item.member.name === `${prefix}${name}`,
  );
  const original = sibling("original.html");
  const changes = sibling("changes.json");
  const provenance = sibling("provenance.json");
  const workflow = sibling("workflow.json");
  if ([original, changes, provenance, workflow].some((matches) => matches.length !== 1)) return null;
  return { original: original[0]!, revised, changes: changes[0]!, provenance: provenance[0]!, workflow: workflow[0]! };
}

/** Review original/revised rendering, explanations and persistent artifact comments. */
export function RenderedTrialReview({
  trialId,
  devUserId,
  items,
}: {
  trialId: string;
  devUserId: string;
  items: readonly RenderedOutputItem[];
}) {
  const bundle = useMemo(() => reviewBundle(items), [items]);
  const [tab, setTab] = useState<"Original" | "Revised" | "Changes" | "Comments">("Revised");
  const [selected, setSelected] = useState<string | null>(null);
  const documents = useQuery({
    queryKey: ["rendered-outputs", trialId, bundle, devUserId],
    enabled: bundle !== null,
    queryFn: async () => {
      const [original, revised, changes, provenance, workflow] = await Promise.all([
        readOutput(trialId, bundle!.original),
        readOutput(trialId, bundle!.revised),
        readOutput(trialId, bundle!.changes),
        readOutput(trialId, bundle!.provenance),
        readOutput(trialId, bundle!.workflow),
      ]);
      return { original, revised, changes, provenance, workflow };
    },
  });
  if (!bundle) {
    return items.some((item) => item.member.name.endsWith("/revised.html")) ? (
      <section className="border-b border-border p-3" aria-label="Rendered output review">
        <p role="status">The final complete review bundle is unavailable or ambiguous. Inspect retained outputs below.</p>
      </section>
    ) : null;
  }
  const data = documents.data;
  const workflow = data?.workflow && !data.workflow.truncated
    ? workflowSchema.safeParse(parseDocument(data.workflow.text)) : null;
  const provenance = data?.provenance && !data.provenance.truncated
    ? provenanceSchema.safeParse(parseDocument(data.provenance.text)) : null;
  const boundDocuments = [
    ["original.html", data?.original], ["revised.html", data?.revised],
    ["changes.json", data?.changes], ["workflow.json", data?.workflow],
  ] as const;
  const provenanceValid = provenance?.success && boundDocuments.every(
    ([name, content]) => content && !content.truncated && content.artifactSha256
      && provenance.data.output_sha256[name] === content.artifactSha256,
  ) && provenance.data.baseline_sha256 === data?.original?.artifactSha256;
  const parsed = data?.changes && !data.changes.truncated
    ? changesSchema.safeParse(parseDocument(data.changes.text)) : null;
  const changes = parsed?.success ? parsed.data.changes : [];
  const change = changes.find((item) => item.id === selected);
  const target: CommentTarget | null = data?.revised?.artifactSha256 ? {
    artifact_name: bundle.revised.member.name,
    ...(bundle.revised.archive ? { archive_name: bundle.revised.archive } : {}),
    artifact_sha256: data.revised.artifactSha256,
  } : null;
  return (
    <section className="space-y-3 border-b border-border p-3" aria-label="Rendered output review">
      {workflow?.success ? (
        <p role="status" className="text-sm text-muted">
          {workflow.data.completion_reason === "round_cap"
            ? `Stopped at round cap (${workflow.data.round}/${workflow.data.round_cap}); source readiness remains unresolved.`
            : workflow.data.completion_reason === "invalid_handoff"
              ? "Invalid final handoff."
              : `Source readiness gate met in round ${workflow.data.round}. Technical integrity does not measure writing quality.`}
        </p>
      ) : null}
      {documents.isPending ? (
        <p>Loading retained outputs…</p>
      ) : documents.error ? (
        <p role="alert">Failed to read outputs: {documents.error.message}</p>
      ) : !provenanceValid || !workflow?.success || !data?.original || !data.revised ? (
        <p role="alert">A complete review bundle with matching provenance is unavailable. Inspect retained outputs below.</p>
      ) : (
        <>
          {workflow.data.source_reason ? (
            <p className="text-sm text-muted"><strong>Framework note:</strong> {workflow.data.source_reason}</p>
          ) : null}
          <div role="tablist" aria-label="Output review">
            {(["Original", "Revised", "Changes", "Comments"] as const).map((name) => (
              <button
                key={name}
                type="button"
                role="tab"
                aria-selected={tab === name}
                onClick={() => setTab(name)}
                className="border border-border px-3 py-1 text-sm"
              >
                {name}
              </button>
            ))}
          </div>
          {tab === "Original" || tab === "Revised" ? (
            <HtmlOutput content={tab === "Original" ? data.original : data.revised} />
          ) : null}
          {tab === "Changes" ? (
            <div className="space-y-3">
              {!parsed?.success ? (
                <p role="alert">A complete valid change manifest is unavailable.</p>
              ) : changes.map((item) => (
                <button
                  key={item.id}
                  type="button"
                  aria-pressed={selected === item.id}
                  onClick={() => setSelected(item.id)}
                  className="block text-left text-sm underline"
                >
                  {item.title ?? item.id}
                </button>
              ))}
              {change ? (
                <article className="space-y-2 text-sm">
                  <h4>{change.title ?? change.id}</h4>
                  <p>{change.reason}</p>
                  <p>Original: <q>{change.original_quote}</q></p>
                  <p>Revised: <q>{change.revised_quote}</q></p>
                  <p>Sources: {change.source_references.join(", ")}</p>
                  <HtmlOutput content={data.revised} anchor={change.revised_anchor} />
                </article>
              ) : null}
              {change && target ? (
                <OutputComments
                  key={`${trialId}:${target.artifact_sha256}:${change.id}`}
                  trialId={trialId}
                  devUserId={devUserId}
                  target={target}
                  changeId={change.id}
                />
              ) : null}
            </div>
          ) : null}
          {tab === "Comments" && target ? (
            <OutputComments
              key={`${trialId}:${target.artifact_sha256}:overall`}
              trialId={trialId}
              devUserId={devUserId}
              target={target}
              changeId={null}
            />
          ) : null}
        </>
      )}
    </section>
  );
}
