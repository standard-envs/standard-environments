"use client";

import type { ComponentPropsWithoutRef } from "react";

import { Chip } from "@/components/ui/chip";
import { Markdown, MarkdownLink } from "@/components/ui/markdown";
import type { PlanComment, PlanVersion } from "@/data/refinement-client";
import type { TypedComments } from "@/lib/plan-draft";
import { comparePlans, planBlocks, WHOLE_PLAN } from "@/lib/plan-text";

import { type CommentMode, type CommentPlace, PointComments } from "./plan-comment";

/** A plan's links come from a model: one whose address the renderer dropped is shown as its words. */
const LINKS = {
  /** A link, or its words alone where it has no address. */
  a: ({ children, href }: ComponentPropsWithoutRef<"a">) =>
    href ? <MarkdownLink href={href}>{children}</MarkdownLink> : <span>{children}</span>,
};

/** A model's words, with no image fetched and no HTML run. */
function PlanMarkdown({ children }: { children: string }) {
  return (
    <Markdown images={false} components={LINKS}>
      {children}
    </Markdown>
  );
}

/** One part of the paper: the plan's text on the left, the comments on it beside or under it. */
const ROW = "grid gap-x-6 gap-y-2 border-b border-border-soft py-3 last:border-0 lg:grid-cols-[minmax(0,1fr)_17rem]";

/**
 * One version of a plan as points, each with its comments. *older* marks what differs since that version,
 * and *newest* lists what belongs to points this text no longer has.
 */
export function PlanPoints({
  place,
  shown,
  older,
  comments,
  mode,
  newest,
  typed,
}: {
  place: CommentPlace;
  shown: PlanVersion & { readonly text: string };
  older: PlanVersion | undefined;
  comments: readonly PlanComment[];
  mode: CommentMode;
  newest: boolean;
  typed: TypedComments;
}) {
  const blocks = planBlocks(shown.text, shown.points);
  const comparison = older && older.text !== null ? comparePlans(blocks, planBlocks(older.text, older.points)) : null;
  const here = new Set(blocks.map((block) => block.item));
  const gone = newest
    ? [...new Set([...comments.flatMap((comment) => comment.item ?? []), ...typed.items])].filter((item) => !here.has(item))
    : [];
  const unnamed = newest ? comments.filter((comment) => comment.item === null) : [];
  /** The comments on the point *item*. */
  const on = (item: string) => comments.filter((comment) => comment.item === item);

  return (
    <>
      {/* Review note: not a caption about figures (Web UI rule 2). It is what the comparison found when
          nothing differs, and the ticket's plan names this line. */}
      {comparison && comparison.changes.size === 0 && comparison.removed.length === 0 ? (
        <p className="text-[11.5px] text-muted">No text changes since version {older?.version}.</p>
      ) : null}
      <article aria-label="Plan" data-theme="light" className="paper paper-report report rounded-xl border px-4 py-3 sm:px-6">
        {blocks.map((block) => {
          const change = comparison?.changes.get(block.key);
          // Two points of one name share their comments; the first one carries them.
          const carries = block.key.endsWith("\n0");
          return (
            <section key={block.key} aria-label={block.item} className={ROW}>
              <div className="report-prose min-w-0">
                {change ? <Chip tone={change.mark === "New" ? "ok" : "accent"}>{change.mark}</Chip> : null}
                <PlanMarkdown>{block.text}</PlanMarkdown>
                {change?.before != null ? (
                  <details className="text-[12px] text-muted">
                    <summary className="cursor-pointer">What version {older?.version} said</summary>
                    <blockquote className="border-l border-border pl-2.5">
                      <PlanMarkdown>{change.before}</PlanMarkdown>
                    </blockquote>
                  </details>
                ) : null}
              </div>
              {carries ? (
                <PointComments place={place} item={block.item} comments={on(block.item)} mode={mode} bare={block.bare} typed={typed} />
              ) : null}
            </section>
          );
        })}
      </article>
      {comparison && comparison.removed.length > 0 ? (
        <p className="font-mono text-[11px] text-faint">
          Removed since version {older?.version}: {comparison.removed.map((item) => (item === WHOLE_PLAN ? "the opening text" : item)).join(", ")}
        </p>
      ) : null}
      {gone.length > 0 ? (
        <section aria-label="On points no longer in this plan" className="surface-card space-y-3 p-4">
          <h2 className="section-label">On points no longer in this plan</h2>
          {gone.map((item) => (
            <div key={item} className="space-y-1">
              <p className="font-mono text-[11px] text-faint">{item}</p>
              <PointComments place={place} item={item} comments={on(item)} mode={mode} bare typed={typed} />
            </div>
          ))}
        </section>
      ) : null}
      {unnamed.length > 0 ? (
        <section aria-label="On a point whose name isn't shown" className="surface-card space-y-2 p-4">
          <h2 className="section-label">On a point whose name isn&apos;t shown</h2>
          <PointComments place={place} item="" comments={unnamed} mode="read" typed={typed} />
        </section>
      ) : null}
    </>
  );
}
