"use client";

import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useRef, useState } from "react";

import { CreditRefusalText } from "@/components/credit-refusal-text";
import { Button } from "@/components/ui/button";
import { JudgePicker } from "@/components/trial-grading-retry-control";
import { addJudgeToRunGroup, type AddJudgeResult } from "@/data/run-groups-client";

export const ADD_JUDGE_HELP =
  "Grades the group's completed trials again with the judge you pick, without rerunning agents and without changing the counted score.";

type Judge = { env: Record<string, string>; judgeCredentialId?: string };

/** Each group's answer, or the error that group's request ended with. */
type Outcome = { groupId: string; result?: AddJudgeResult; error?: string };

/** Summed counts over the groups that answered. */
function totals(outcomes: readonly Outcome[]) {
  const answered = outcomes.flatMap((o) => (o.result ? [o.result] : []));
  /** One count summed over every group that answered. */
  const sum = (pick: (r: AddJudgeResult) => number) => answered.reduce((n, r) => n + pick(r), 0);
  return {
    toGrade: sum((r) => r.toGradeCount), queued: sum((r) => r.queuedCount), skipped: sum((r) => r.skippedCount),
    refused: sum((r) => r.refusedCount), usd: sum((r) => Number(r.estimatedUsd)),
  };
}

/** Every refusal or skip reason across the groups, with its trial count. */
function reasons(outcomes: readonly Outcome[], pick: (r: AddJudgeResult) => Record<string, number>): [string, number][] {
  const all = new Map<string, number>();
  for (const o of outcomes) for (const [reason, n] of Object.entries(o.result ? pick(o.result) : {})) all.set(reason, (all.get(reason) ?? 0) + n);
  return [...all];
}

/** Add a judge to the given run groups: pick a judge, preview what it would grade, then queue it. */
export function AddJudgePanel({
  devUserId,
  groupIds,
  onDone,
  onCancel,
}: {
  devUserId: string;
  groupIds: readonly string[];
  onDone?: () => void | Promise<void>;
  onCancel: () => void;
}) {
  const queryClient = useQueryClient();
  const [judge, setJudge] = useState<Judge | null>(null);
  // One key per group, kept until that group's request succeeds, so a resend after a lost
  // response replays the stored request instead of queueing it twice.
  const keys = useRef(new Map<string, string>());
  const [queued, setQueued] = useState<Outcome[] | null>(null);
  /** Ask each group, in parallel; one group's error never hides the others' answers. */
  const ask = (dryRun: boolean, picked: Judge, ids: readonly string[]) =>
    Promise.all(ids.map(async (groupId): Promise<Outcome> => {
      const key = dryRun ? crypto.randomUUID() : keys.current.get(groupId) ?? crypto.randomUUID();
      if (!dryRun) keys.current.set(groupId, key);
      try {
        const result = await addJudgeToRunGroup(groupId, { idempotencyKey: key, env: picked.env, judgeCredentialId: picked.judgeCredentialId, dryRun });
        if (!dryRun) keys.current.delete(groupId);
        return { groupId, result };
      } catch (error) {
        return { groupId, error: error instanceof Error ? error.message : String(error) };
      }
    }));
  const preview = useMutation({ mutationFn: (picked: Judge) => ask(true, picked, groupIds) });
  const queue = useMutation({
    mutationFn: ({ picked, ids }: { picked: Judge; ids: readonly string[] }) => ask(false, picked, ids),
    onSuccess: async (outcomes) => {
      // A resend answers only the groups that failed; the others keep their first answer.
      setQueued((before) => [...(before ?? []).filter((o) => !outcomes.some((n) => n.groupId === o.groupId)), ...outcomes]);
      // Analyze's cached snapshots refetch, then poll while these gradings run (`gradings_active`).
      void queryClient.invalidateQueries({ queryKey: ["indexed-observability"] });
      await onDone?.();
    },
  });
  const groups = `${groupIds.length} group${groupIds.length === 1 ? "" : "s"}`;
  const shown = queued ?? preview.data;
  const sum = shown ? totals(shown) : null;
  const failed = queued?.filter((o) => o.error).map((o) => o.groupId) ?? [];
  return (
    <div className="grid gap-2" role="region" aria-label="Add a judge">
      <p className="text-[11px] text-muted">{ADD_JUDGE_HELP}</p>
      {judge === null ? (
        <JudgePicker
          devUserId={devUserId}
          pending={preview.isPending}
          label="Judge to add"
          submitLabel={`Preview for ${groups}`}
          pendingLabel="Counting…"
          className="w-full max-w-[560px]"
          onSubmit={(picked) => { setJudge(picked); preview.mutate(picked); }}
          onCancel={onCancel}
        />
      ) : (
        <div className="grid gap-1.5 rounded border border-border-soft p-2 text-[11.5px]">
          <span className="font-mono">judge {Object.entries(judge.env).map(([k, v]) => `${k}=${v}`).join(" · ")}</span>
          {preview.isPending ? <span>Counting…</span> : null}
          {sum ? (
            <span role="status">
              {queued
                ? `Queued ${sum.queued} gradings across ${groups}; ${sum.skipped} skipped, ${sum.refused} refused. Results appear in Analyze as each finishes.`
                : `${groups} · ${sum.toGrade} trials to grade · ${sum.skipped} skipped · ${sum.refused} refused · estimated $${sum.usd.toFixed(2)}`}
            </span>
          ) : null}
          {shown ? reasons(shown, (r) => r.skippedReasons).map(([reason, n]) => <span key={`s:${reason}`} className="text-muted">{n} × {reason}</span>) : null}
          {shown ? reasons(shown, (r) => r.refusedReasons).map(([reason, n]) => <span key={`r:${reason}`} className="text-warn">{n} × <CreditRefusalText text={reason} /></span>) : null}
          {shown?.filter((o) => o.error).map((o) => (
            <span key={o.groupId} role="alert" className="text-err">group {o.groupId.slice(0, 8)}: <CreditRefusalText text={o.error!} /></span>
          ))}
          <div className="flex flex-wrap gap-2">
            {queued === null ? (
              <Button disabled={queue.isPending || preview.isPending || !sum || sum.toGrade === 0} onClick={() => queue.mutate({ picked: judge, ids: groupIds })}>
                {queue.isPending ? "Queueing…" : `Queue ${sum?.toGrade ?? 0} gradings`}
              </Button>
            ) : failed.length ? (
              <Button disabled={queue.isPending} onClick={() => queue.mutate({ picked: judge, ids: failed })}>
                {queue.isPending ? "Sending…" : `Send again to ${failed.length} group${failed.length === 1 ? "" : "s"}`}
              </Button>
            ) : null}
            <Button variant="ghost" disabled={queue.isPending} onClick={() => { setJudge(null); setQueued(null); keys.current.clear(); preview.reset(); queue.reset(); }}>
              {queued ? "Add another judge" : "Change judge"}
            </Button>
            <Button variant="ghost" disabled={queue.isPending} onClick={onCancel}>Close</Button>
          </div>
        </div>
      )}
    </div>
  );
}
