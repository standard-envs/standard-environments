"use client";

import type { ThreadMessageLike } from "@assistant-ui/react";
import ReactMarkdown, { type Components } from "react-markdown";
import remarkGfm from "remark-gfm";
import { isTerminalFence, TerminalFence } from "@/components/ui/terminal-block";
import type { QaTurn } from "@/data/task-qa-client";

const MARKDOWN_COMPONENTS: Components = {
  img: () => <span>[image]</span>,
  pre: ({ children, node }) => isTerminalFence(node) ? <TerminalFence>{children}</TerminalFence> : <pre>{children}</pre>,
};

/** Render model text as Markdown, including evidence links, without raw HTML. */
export function MarkdownText({ text }: { text: string }) {
  return (
    <div className="prose prose-sm max-w-none break-words text-text">
      <ReactMarkdown
        remarkPlugins={[remarkGfm]}
        components={MARKDOWN_COMPONENTS}
      >
        {text}
      </ReactMarkdown>
    </div>
  );
}

/** What a running turn says when its plugin reads evidence. */
export const READING_EVIDENCE = "Reading selected evidence…";

/** The assistant text a turn shows, including a failed turn's reason and pending states. */
export function answerText(turn: QaTurn, evidence = true): string {
  return turn.status === "failed" && turn.error
    ? [turn.answer, turn.error].filter(Boolean).join("\n\n")
    : turn.answer ||
      (turn.status === "queued"
        ? "Waiting for the conversation runtime…"
        : turn.status === "running"
          ? (evidence ? READING_EVIDENCE : "Working…")
          : `Turn ${turn.status}.`);
}

/** Translate durable turns into the external store runtime's presentation messages. */
export function messages(turns: QaTurn[], evidence = true): ThreadMessageLike[] {
  return turns.flatMap((turn): ThreadMessageLike[] => [
    {
      id: `${turn.turn_id}:user`,
      role: "user",
      content: [{ type: "text", text: turn.message }],
    },
    {
      id: turn.turn_id,
      role: "assistant",
      content: [{ type: "text", text: answerText(turn, evidence) }],
      status:
        turn.status === "running" || turn.status === "queued"
          ? { type: "running" }
          : turn.status === "completed"
            ? { type: "complete", reason: "stop" }
            : {
                type: "incomplete",
                reason: turn.status === "interrupted" ? "cancelled" : "error",
              },
    },
  ]);
}
