"use client";

import { useQuery } from "@tanstack/react-query";
import { useEffect, useMemo, useState } from "react";

import { Markdown } from "@/components/ui/markdown";
import {
  fetchTrialOutput,
  fetchTrialOutputDownload,
  fetchTrialTrace,
  fetchTrialTraceDownload,
  type TrialOutputMember,
  type TrialTrace,
} from "@/data/trial-stream";
import { saveBlob } from "@/lib/download";
import { cn } from "@/lib/utils";

interface SelectedOutput {
  readonly archive: string | null;
  readonly member: TrialOutputMember;
}

function outputAnchor(archive: string | null, member: string): string {
  return `output-${archive ?? "direct"}-${member}`.replace(
    /[^A-Za-z0-9_-]+/g,
    "-",
  );
}

function outputItems(rows: readonly TrialTrace[] | undefined): SelectedOutput[] {
  return (rows ?? []).flatMap<SelectedOutput>((row) => {
    if (row.kind === "output-archive") {
      return (row.members ?? []).map((member) => ({ archive: row.name, member }));
    }
    if (row.kind === "output-file") {
      return [
        {
          archive: null,
          member: {
            name: row.name,
            mediaType: row.mediaType,
            sizeBytes: row.sizeBytes,
          },
        },
      ];
    }
    return [];
  });
}

export function resolveOutputHref(
  href: string,
  rows: readonly TrialTrace[] | undefined,
): string {
  if (!href || href.startsWith("#") || href.startsWith("/") || href.includes(":")) {
    return href;
  }
  const relative = href.replace(/^\.\//, "").split(/[?#]/, 1)[0] ?? href;
  const matches = outputItems(rows).filter(
    ({ member }) =>
      member.name === relative || member.name.endsWith(`/${relative}`),
  );
  return matches.length === 1
    ? `#${outputAnchor(matches[0]!.archive, matches[0]!.member.name)}`
    : href;
}

function OutputDownload({
  trialId,
  devUserId,
  archive,
  member,
}: {
  trialId: string;
  devUserId: string;
  archive: string | null;
  member: string;
}) {
  const [state, setState] = useState<"idle" | "busy" | "failed">("idle");
  return (
    <button
      type="button"
      disabled={state === "busy"}
      onClick={async () => {
        setState("busy");
        try {
          const file = archive
            ? await fetchTrialOutputDownload(trialId, archive, member, devUserId)
            : await fetchTrialTraceDownload(trialId, member, devUserId);
          saveBlob(file.filename, file.blob);
          setState("idle");
        } catch {
          setState("failed");
        }
      }}
      className={cn(
        "font-mono text-[10.5px] uppercase tracking-wide",
        state === "failed" ? "text-err" : "text-faint hover:text-muted",
      )}
    >
      {state === "busy" ? "downloading…" : state === "failed" ? "failed" : "download"}
    </button>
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
  const [open, setOpen] = useState<SelectedOutput | null>(null);
  useEffect(() => {
    const openLinkedOutput = () => {
      const target = window.location.hash.slice(1);
      const linked = items.find(
        ({ archive, member }) =>
          member.mediaType === "text/markdown" &&
          outputAnchor(archive, member.name) === target,
      );
      if (linked) setOpen(linked);
    };
    openLinkedOutput();
    window.addEventListener("hashchange", openLinkedOutput);
    return () => window.removeEventListener("hashchange", openLinkedOutput);
  }, [items]);
  const content = useQuery({
    queryKey: ["trial", trialId, "output", open?.archive, open?.member.name, devUserId],
    queryFn: () =>
      open!.archive
        ? fetchTrialOutput(
            trialId,
            open!.archive,
            open!.member.name,
            devUserId,
          )
        : fetchTrialTrace(trialId, open!.member.name, devUserId),
    enabled: open !== null,
  });
  if (items.length === 0) return null;

  return (
    <section className="border-b border-border">
      <h3 className="section-label px-3 py-2.5">outputs</h3>
      {items.map(({ archive, member }) => {
          const selected = open?.archive === archive && open.member.name === member.name;
          const markdown = member.mediaType === "text/markdown";
          return (
            <div
              id={outputAnchor(archive, member.name)}
              key={`${archive ?? "direct"}:${member.name}`}
              className="scroll-mt-2 border-t border-border-soft"
            >
              <div className="flex items-baseline gap-2.5 px-3 py-2 hover:bg-elev">
                {markdown ? (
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
                <OutputDownload
                  trialId={trialId}
                  devUserId={devUserId}
                  archive={archive}
                  member={member.name}
                />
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
                    <Markdown>{content.data.text}</Markdown>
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
