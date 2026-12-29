"use client";

import { useQuery } from "@tanstack/react-query";
import { useEffect, useMemo, useState } from "react";
import type { MouseEvent, ReactNode } from "react";

import { CreditRefusalText } from "@/components/credit-refusal-text";
import { NotServed, readable } from "@/components/run-folder";
import { Markdown } from "@/components/ui/markdown";
import { ApiRequestError } from "@/data/client";
import {
  fetchTrialOutput,
  fetchTrialOutputDownload,
  fetchTrialTrace,
  fetchTrialTraceDownload,
  type TrialOutputMember,
  type TrialTrace,
} from "@/data/trial-stream";
import type { DocsTargetKey } from "@/lib/docs-targets";
import { saveBlob } from "@/lib/download";
import { cn } from "@/lib/utils";

interface SelectedOutput {
  readonly archive: string | null;
  readonly member: TrialOutputMember;
}

/** The media types `/trials/{id}/outputs/content` serves as text
 *  (`trial_artifacts._readable_output`); anything else is download-only. */
export function readableOutput(mediaType: string): boolean {
  return (
    mediaType.startsWith("text/") ||
    mediaType === "application/json" ||
    mediaType === "application/xml"
  );
}

function outputAnchor(archive: string | null, member: string): string {
  return `output-${archive ?? "direct"}-${member}`.replace(
    /[^A-Za-z0-9_-]+/g,
    "-",
  );
}

/** Each output's anchor by `outputKey`; a name whose anchor an earlier output already
 *  took gets `.2`, `.3` in list order, a suffix no sanitised anchor can contain. */
function outputAnchors(items: readonly SelectedOutput[]): Map<string, string> {
  const taken = new Map<string, number>();
  const anchors = new Map<string, string>();
  for (const { archive, member } of items) {
    const base = outputAnchor(archive, member.name);
    const count = (taken.get(base) ?? 0) + 1;
    taken.set(base, count);
    anchors.set(outputKey(archive, member.name), count === 1 ? base : `${base}.${count}`);
  }
  return anchors;
}

/** One output's identity, as the list keys it. */
function outputKey(archive: string | null, member: string): string {
  return `${archive ?? "direct"}:${member}`;
}

function outputItems(rows: readonly TrialTrace[] | undefined): SelectedOutput[] {
  const items = (rows ?? []).flatMap<SelectedOutput>((row) => {
    // An archive the server will not read has no members, so it stands as itself.
    if (row.kind === "output-archive" && row.downloadable !== false) {
      return (row.members ?? []).map((member) => ({ archive: row.name, member }));
    }
    if (row.kind === "output-archive" || row.kind === "output-file") {
      return [
        {
          archive: null,
          member: {
            name: row.name,
            mediaType: row.mediaType,
            sizeBytes: row.sizeBytes,
            downloadable: row.downloadable,
            previewable: row.previewable,
          },
        },
      ];
    }
    return [];
  });
  return items.sort((left, right) => {
    const leftAnswer = left.member.name.split("/").at(-1)?.toLowerCase() === "answer.md";
    const rightAnswer =
      right.member.name.split("/").at(-1)?.toLowerCase() === "answer.md";
    if (leftAnswer !== rightAnswer) return leftAnswer ? -1 : 1;
    return left.member.name.localeCompare(right.member.name);
  });
}

/** Whether the list names any output, served or not. */
export function listsOutputs(rows: readonly TrialTrace[] | undefined): boolean {
  return outputItems(rows).length > 0;
}

/** Whether an output's text can be shown inline: served, previewable and of a readable type. */
function opensInline(member: TrialOutputMember): boolean {
  return (
    member.downloadable !== false &&
    member.previewable !== false &&
    readableOutput(member.mediaType)
  );
}

export function resolveOutputHref(
  href: string,
  rows: readonly TrialTrace[] | undefined,
): string {
  if (!href || href.startsWith("#") || href.includes(":")) {
    return href;
  }
  const relative =
    href.replace(/^\/+/, "").replace(/^\.\//, "").split(/[?#]/, 1)[0] ?? href;
  const items = outputItems(rows);
  const matches = items.filter(
    ({ member }) =>
      member.name === relative || member.name.endsWith(`/${relative}`),
  );
  return matches.length === 1
    ? `#${outputAnchors(items).get(outputKey(matches[0]!.archive, matches[0]!.member.name))}`
    : href;
}

/** What stands in for the outputs while they are still being listed. */
export function OutputsReadPending() {
  return <p className="p-3 font-mono text-[11.5px] text-faint">loading outputs…</p>;
}

/** Why the outputs could not be listed, and a Retry. */
export function OutputsReadError({ error, onRetry }: { error: Error; onRetry: () => void }) {
  return (
    <div className="p-3">
      <p role="alert" className="font-mono text-[11.5px] text-err">
        Failed to load outputs: {error.message}
      </p>
      <button
        type="button"
        onClick={onRetry}
        className="mt-2 font-mono text-[10.5px] uppercase tracking-wide text-faint hover:text-muted"
      >
        Retry
      </button>
    </div>
  );
}

/** Wrap a trial pane so output links jump to their files, and anchor its optional docs target. */
export function OutputLinkBoundary({
  rows,
  className,
  docsTarget,
  children,
}: {
  rows: readonly TrialTrace[] | undefined;
  className?: string;
  /** The documentation target this pane anchors; it takes focus when a guide reveals it. */
  docsTarget?: DocsTargetKey;
  children: ReactNode;
}) {
  const followOutput = (event: MouseEvent<HTMLDivElement>) => {
    const element = event.target instanceof Element ? event.target : null;
    const link = element?.closest("a");
    const href = link?.getAttribute("href");
    if (!href) return;
    const resolved = resolveOutputHref(href, rows);
    if (!resolved.startsWith("#") || resolved === href) return;
    event.preventDefault();
    if (window.location.hash === resolved) {
      window.dispatchEvent(new HashChangeEvent("hashchange"));
    } else {
      window.location.hash = resolved;
    }
  };
  return (
    <div className={className} onClickCapture={followOutput} data-docs-target={docsTarget} tabIndex={docsTarget ? -1 : undefined}>
      {children}
    </div>
  );
}

function OutputDownload({
  trialId,
  archive,
  member,
}: {
  trialId: string;
  archive: string | null;
  member: string;
}) {
  const [state, setState] = useState<"idle" | "busy" | "failed">("idle");
  const [error, setError] = useState<string | null>(null);
  return (
    <span className="inline-flex flex-wrap items-center gap-2">
      <button
        type="button"
        disabled={state === "busy"}
        onClick={async () => {
          setState("busy");
          setError(null);
          try {
            const file = archive
              ? await fetchTrialOutputDownload(trialId, archive, member)
              : await fetchTrialTraceDownload(trialId, member);
            saveBlob(file.filename, file.blob);
            setState("idle");
          } catch (cause) {
            setError(cause instanceof ApiRequestError && cause.status === 402 ? cause.message : null);
            setState("failed");
          }
        }}
        className={cn(
          "font-mono text-[10.5px] uppercase tracking-wide",
          state === "failed" ? "text-err" : "text-faint hover:text-muted",
        )}
      >
        {state === "busy" ? "downloading…" : state === "failed" && !error ? "failed" : "download"}
      </button>
      {error ? (
        <span role="alert" className="text-xs text-err">
          <CreditRefusalText text={error} />
        </span>
      ) : null}
    </span>
  );
}

export function TrialOutputs({
  trialId,
  devUserId,
  rows,
}: {
  trialId: string;
  devUserId: string;
  rows: readonly TrialTrace[] | undefined;
}) {
  const items = useMemo(() => outputItems(rows), [rows]);
  const anchors = useMemo(() => outputAnchors(items), [items]);
  const [open, setOpen] = useState<SelectedOutput | null>(null);
  const [expanded, setExpanded] = useState(false);
  useEffect(() => {
    const openLinkedOutput = () => {
      const target = window.location.hash.slice(1);
      const linked = items.find(
        ({ archive, member }) => anchors.get(outputKey(archive, member.name)) === target,
      );
      if (linked) {
        setOpen(linked);
      }
    };
    openLinkedOutput();
    window.addEventListener("hashchange", openLinkedOutput);
    return () => window.removeEventListener("hashchange", openLinkedOutput);
  }, [items, anchors]);
  useEffect(() => {
    if (!open) return;
    const frame = window.requestAnimationFrame(() => {
      document
        .getElementById(anchors.get(outputKey(open.archive, open.member.name)) ?? "")
        ?.scrollIntoView?.({ block: "start" });
    });
    return () => window.cancelAnimationFrame(frame);
  }, [open, anchors]);
  const content = useQuery({
    queryKey: ["trial", trialId, "output", open?.archive, open?.member.name, devUserId],
    queryFn: () =>
      open!.archive
        ? fetchTrialOutput(
            trialId,
            open!.archive,
            open!.member.name,
          )
        : fetchTrialTrace(trialId, open!.member.name),
    enabled: open !== null && opensInline(open.member),
    // A whole output leaves memory once it is closed; reopening reads it again.
    gcTime: 0,
  });
  if (items.length === 0) return null;
  const visibleItems = expanded ? items : open ? [open] : [];

  return (
    <section className="border-b border-border">
      <div className="flex items-center gap-2 px-3 py-2.5">
        <h3 className="section-label">outputs</h3>
        <span className="font-mono text-[10.5px] text-faint">{items.length}</span>
        <div className="flex-1" />
        <button
          type="button"
          aria-expanded={expanded}
          onClick={() => setExpanded((value) => !value)}
          className="font-mono text-[10.5px] uppercase tracking-wide text-faint hover:text-muted"
        >
          {expanded ? "hide" : "show"} {items.length} {items.length === 1 ? "output" : "outputs"}
        </button>
      </div>
      {visibleItems.map(({ archive, member }) => {
          const markdown = member.mediaType === "text/markdown";
          const opens = opensInline(member);
          // A link can point at a row that does not open; the collapsed list then shows it alone.
          const selected = opens && open?.archive === archive && open.member.name === member.name;
          return (
            <div
              id={anchors.get(outputKey(archive, member.name))}
              key={outputKey(archive, member.name)}
              className="scroll-mt-2 border-t border-border-soft"
            >
              <div className="flex items-baseline gap-2.5 px-3 py-2 hover:bg-elev">
                {opens ? (
                  <button
                    type="button"
                    aria-expanded={selected}
                    onClick={() =>
                      setOpen((current) =>
                        current?.archive === archive &&
                        current.member.name === member.name
                          ? null
                          : { archive, member },
                      )
                    }
                    className="min-w-0 flex-1 text-left font-mono text-[12px]"
                  >
                    {member.name}
                  </button>
                ) : (
                  <span className="min-w-0 flex-1 font-mono text-[12px]">
                    {member.name}
                  </span>
                )}
                {member.downloadable === false ? (
                  <NotServed here />
                ) : (
                  <OutputDownload
                    trialId={trialId}
                    archive={archive}
                    member={member.name}
                  />
                )}
              </div>
              {selected ? (
                <div className="mx-3 mb-2.5 max-h-[60vh] overflow-auto border-l border-border bg-panel px-3 py-2.5">
                  {content.isPending ? (
                    <p className="font-mono text-[11px] text-faint">loading…</p>
                  ) : content.error ? (
                    <p className="font-mono text-[11px] text-err">
                      Failed to read {member.name}: {(content.error as Error).message}
                    </p>
                  ) : content.data ? (
                    <>
                      {content.data.truncated ? (
                        <p className="mb-2 font-mono text-[10.5px] text-faint">
                          Showing the first 4 MB. Download for the complete file.
                        </p>
                      ) : null}
                      {markdown ? (
                        <Markdown>{content.data.text}</Markdown>
                      ) : (
                        <pre className="whitespace-pre-wrap break-words font-mono text-[11.5px] leading-relaxed">
                          {readable(
                            content.data.text,
                            content.data.mediaType,
                            content.data.truncated,
                          )}
                        </pre>
                      )}
                    </>
                  ) : (
                    <p className="text-[12px] text-faint">This output is no longer available.</p>
                  )}
                </div>
              ) : null}
            </div>
          );
          })}
    </section>
  );
}
