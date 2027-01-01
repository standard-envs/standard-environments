"use client";

import type { Components } from "react-markdown";

import { Markdown } from "@/components/ui/markdown";

/** Paper-surface markdown elements honoring `DESIGN.md` with dark fenced code blocks. */
const PAPER_MARKDOWN: Components = {
  p: ({ children }) => <p className="my-2 first:mt-0 last:mb-0 text-text">{children}</p>,
  h1: ({ children }) => <h1 className="mt-4 mb-2 first:mt-0 text-lg font-semibold text-text">{children}</h1>,
  h2: ({ children }) => <h2 className="mt-4 mb-1.5 first:mt-0 text-base font-semibold text-text">{children}</h2>,
  h3: ({ children }) => <h3 className="mt-3 mb-1 first:mt-0 text-sm font-semibold text-text">{children}</h3>,
  ul: ({ children }) => <ul className="my-2 list-disc pl-5 text-text">{children}</ul>,
  ol: ({ children }) => <ol className="my-2 list-decimal pl-5 text-text">{children}</ol>,
  li: ({ children }) => <li className="my-0.5">{children}</li>,
  blockquote: ({ children }) => <blockquote className="my-2 border-l border-border pl-3 text-muted">{children}</blockquote>,
  pre: ({ children }) => (
    <pre data-theme="dark" className="my-2 overflow-x-auto rounded-lg bg-bg px-3 py-2.5 font-mono text-[12px] leading-[1.55] text-text [&>code]:bg-transparent [&>code]:p-0">
      {children}
    </pre>
  ),
  code: ({ children }) => <code className="rounded bg-elev px-1 py-px font-mono text-[12px] text-text">{children}</code>,
  a: ({ children, href }) => (
    <a href={href} target="_blank" rel="noopener noreferrer" className="text-accent underline underline-offset-2">
      {children}
    </a>
  ),
};

/** Render brief or prompt Markdown on white paper without fetching external images. */
export function EddPaperMarkdown({ markdown }: { markdown: string }) {
  return (
    <div data-theme="light" className="paper min-w-0 rounded-xl border border-border bg-white p-5 text-text">
      <Markdown images={false} components={PAPER_MARKDOWN}>{markdown}</Markdown>
    </div>
  );
}
