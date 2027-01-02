"use client";

import { useCallback } from "react";
import Link from "next/link";
import type { QaBenchmarkList, QaProposal, QaTurn } from "@/data/task-qa-client";
import { Button } from "@/components/ui/button";
import { MarkdownText, answerText } from "./transcript";
import styles from "./conversation.module.css";

/** Where a retained skill revision sits in the conversation. */
export type RevisionAnchor = { refinement_id: string; created_at?: string };

export type TimelineItem =
  | { kind: "turn"; turn: QaTurn }
  | { kind: "revision"; id: string }
  | { kind: "proposal"; proposal: QaProposal | QaBenchmarkList };

/** Index of the last turn saved at or before *at*; unsaved turns are always newer. */
function lastTurnBefore(turns: QaTurn[], at: number) {
  let index = -1;
  turns.forEach((turn, position) => {
    if (turn.created_at && Date.parse(turn.created_at) <= at) index = position;
  });
  return index;
}

/** Order turns, revisions, and prompt and benchmark lists as they happened on the server. */
export function timeline(turns: QaTurn[], revisions: RevisionAnchor[], proposals: (QaProposal | QaBenchmarkList)[]): TimelineItem[] {
  const after = new Map<number, TimelineItem[]>();
  /** Queue *item* to render after the turn at *index* (-1 is before every turn). */
  const place = (index: number, item: TimelineItem) => after.set(index, [...(after.get(index) ?? []), item]);
  for (const proposal of proposals) {
    const index = turns.findIndex((turn) => turn.turn_id === proposal.turn_id);
    place(index === -1 ? turns.length - 1 : index, { kind: "proposal", proposal });
  }
  const oldestFirst = [...revisions].sort((a, b) =>
    (a.created_at ? Date.parse(a.created_at) : Infinity) - (b.created_at ? Date.parse(b.created_at) : Infinity));
  for (const revision of oldestFirst) {
    // A revision returned before its record was saved has no timestamp and is the newest item.
    const index = revision.created_at ? lastTurnBefore(turns, Date.parse(revision.created_at)) : turns.length - 1;
    place(index, { kind: "revision", id: revision.refinement_id });
  }
  return [-1, ...turns.keys()].flatMap((index) => [
    ...(index >= 0 ? [{ kind: "turn" as const, turn: turns[index] }] : []),
    ...(after.get(index) ?? []),
  ]);
}

/** The transcript place a revision's card is rendered into; registers once per element. */
export function RevisionSlot({ id, onSlot }: { id: string; onSlot: (id: string, element: HTMLElement | null) => void }) {
  const ref = useCallback((element: HTMLDivElement | null) => {
    if (!element) return;
    onSlot(id, element);
    return () => onSlot(id, null);
  }, [id, onSlot]);
  return <div ref={ref} />;
}

/** One question with its answer, and the sources and feedback for that answer. */
export function TurnView({ turn, onFeedback, title = "Task QA", sources = true }: {
  turn: QaTurn;
  onFeedback: (value: "positive" | "negative") => void;
  title?: string;
  /** Off for a plugin that reads no evidence, which has nothing to cite. */
  sources?: boolean;
}) {
  const running = ["queued", "running"].includes(turn.status);
  const feedback = (
    <div className={styles.turnActions}>
      <Button type="button" variant="ghost" size="sm" aria-pressed={turn.feedback === "positive"} onClick={() => onFeedback("positive")}>Useful</Button>
      <Button type="button" variant="ghost" size="sm" aria-pressed={turn.feedback === "negative"} onClick={() => onFeedback("negative")}>Needs work</Button>
    </div>
  );
  return (
    <div className={styles.turn}>
      <div className={styles.userMessage}>
        <div className="sr-only">You</div>
        <MarkdownText text={turn.message} />
      </div>
      <div className={styles.assistantMessage} aria-busy={running || undefined}>
        <div className={`${styles.agentRole} mb-1 text-xs`}>{title}</div>
        <MarkdownText text={answerText(turn, sources)} />
        {running ? null : (
          <>
            {sources ? (
              <details className={styles.sources}>
                <summary>Sources · {turn.evidence.length}</summary>
                <div className="space-y-2 py-2">
                  <p>Evidence revision {turn.context_revision} · {turn.status}</p>
                  {turn.evidence.map((source, index) => (
                    <div key={index}>
                      {typeof source.url === "string" ? (
                        <Link className="text-accent underline underline-offset-2" href={source.url}>
                          {String(source.path ?? source.group_id ?? "Source")}
                        </Link>
                      ) : String(source.path ?? "Source")}{" "}
                      {typeof source.digest === "string" ? <code title={source.digest}>{source.digest.slice(0, 20)}…</code> : null}
                      {source.step_ids ? <span> · steps {String(source.step_ids)}</span> : null}
                    </div>
                  ))}
                  <pre className="overflow-auto">{JSON.stringify(turn.usage, null, 2)}</pre>
                </div>
              </details>
            ) : null}
            {feedback}
          </>
        )}
      </div>
    </div>
  );
}
