"use client";

import { MessagePrimitive, type ThreadMessageLike } from "@assistant-ui/react";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import type { QaTurn } from "@/data/task-qa-client";
import styles from "./conversation.module.css";

/** Render model text as Markdown, including evidence links, without raw HTML. */
function MarkdownText({ text }: { text: string }) {
  return (
    <div className="prose prose-sm max-w-none break-words text-text">
      <ReactMarkdown
        remarkPlugins={[remarkGfm]}
        components={{ img: () => <span>[image]</span> }}
      >
        {text}
      </ReactMarkdown>
    </div>
  );
}

/** User questions retain their own distinct surface in the transcript. */
export function UserMessage() {
  return (
    <MessagePrimitive.Root
      className={`paper ${styles.chatPaper} ml-8 max-w-[75ch] rounded-lg border border-border-soft p-3`}
    >
      <div className="mb-1 text-xs text-muted">You</div>
      <MessagePrimitive.Content components={{ Text: MarkdownText }} />
    </MessagePrimitive.Root>
  );
}

/** Assistant messages share GE typography and keep citations interactive. */
export function AssistantMessage() {
  return (
    <MessagePrimitive.Root
      className={`paper ${styles.chatPaper} mr-3 max-w-[75ch] rounded-lg border border-border-soft p-3`}
    >
      <div className="mb-1 text-xs text-muted">Task QA</div>
      <MessagePrimitive.Content components={{ Text: MarkdownText }} />
    </MessagePrimitive.Root>
  );
}

/** Translate durable turns into the external store runtime's presentation messages. */
export function messages(turns: QaTurn[]): ThreadMessageLike[] {
  return turns.flatMap((turn): ThreadMessageLike[] => [
    {
      id: `${turn.turn_id}:user`,
      role: "user",
      content: [{ type: "text", text: turn.message }],
    },
    {
      id: turn.turn_id,
      role: "assistant",
      content: [
        {
          type: "text",
          text:
            turn.status === "failed" && turn.error
              ? [turn.answer, turn.error].filter(Boolean).join("\n\n")
              : turn.answer ||
                (turn.status === "queued"
                  ? "Waiting for the conversation runtime…"
                  : turn.status === "running"
                    ? "Reading selected evidence…"
                    : `Turn ${turn.status}.`),
        },
      ],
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

