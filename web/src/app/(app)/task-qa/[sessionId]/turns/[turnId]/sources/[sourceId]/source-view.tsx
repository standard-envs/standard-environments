"use client";

import { useInfiniteQuery } from "@tanstack/react-query";
import { qaRequest } from "@/data/task-qa-client";
import { useIdentity } from "@/lib/identity";

type SourceFile = {
  content: string;
  next_offset: number | null;
  source: { path: string; revision_id?: string | null; manifest_digest?: string; digest: string; job_id?: string | null; namespace?: string; kind?: string; commit?: string };
};

/** Display immutable cited bytes without opening the mutable draft editor. */
export function QaSourceView({ sessionId, turnId, sourceId }: {
  sessionId: string; turnId: string; sourceId: string;
}) {
  const { identity } = useIdentity();
  const file = useInfiniteQuery({
    queryKey: ["task-qa-source", identity.userId, sessionId, turnId, sourceId],
    initialPageParam: 0,
    queryFn: ({ signal, pageParam }) => qaRequest<SourceFile>(
      `/sessions/${sessionId}/turns/${turnId}/sources/${sourceId}?offset=${pageParam}`, "GET", undefined, signal,
    ),
    getNextPageParam: (page) => page.next_offset ?? undefined,
  });
  const source = file.data?.pages[0].source;
  return <section className="h-full space-y-4 overflow-auto p-6">
    <h1 className="text-lg font-semibold">Task QA source · read only</h1>
    {file.error ? <p role="alert">{file.error.message}</p> : null}
    {file.isPending ? <p>Loading cited file…</p> : null}
    {source ? <>
      <h2 className="font-mono">{source.path}</h2>
      <dl className="grid grid-cols-[auto_1fr] gap-x-4 gap-y-1 break-all text-sm">
        {source.revision_id ? <><dt>Draft revision</dt><dd>{source.revision_id}</dd></> : null}
        {source.job_id ? <><dt>Run</dt><dd>{source.job_id}</dd></> : null}
        {source.namespace === "prompt_snapshot" ? <><dt>Source</dt><dd>Prompt snapshot</dd></> : null}
        {source.kind ? <><dt>Prompt kind</dt><dd>{source.kind}</dd></> : null}
        {source.commit ? <><dt>Repository commit</dt><dd>{source.commit}</dd></> : null}
        {source.manifest_digest ? <><dt>Manifest</dt><dd>{source.manifest_digest}</dd></> : null}
        <dt>File digest</dt><dd>{source.digest}</dd>
      </dl>
      <pre className="whitespace-pre-wrap rounded border border-border-soft p-4 text-sm">{file.data?.pages.map((page) => page.content).join("")}</pre>
      {file.hasNextPage ? <button className="button-secondary" disabled={file.isFetchingNextPage} onClick={() => void file.fetchNextPage()}>Load more of this file</button> : null}
    </> : null}
  </section>;
}
