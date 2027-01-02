"use client";

/**
 * Agent prose, rendered (ticket 140.A/B).
 *
 * Compact by construction: no prose plugin, no card, no rounded chrome — the
 * element map below is the whole style layer, sized to sit inside a dense
 * timeline row without pushing it around. Raw HTML stays off (react-markdown's
 * default), so a model that emits a `<script>` tag renders it as text.
 */

import type { ComponentPropsWithoutRef } from "react";
import ReactMarkdown, { type Components } from "react-markdown";
import rehypeSlug from "rehype-slug";
import remarkGfm from "remark-gfm";

import { cn } from "@/lib/utils";
import { isTerminalFence, TerminalFence } from "./terminal-block";

/** Preserve ordinary links when a report does not handle their destination. */
export function MarkdownLink({ children, href }: ComponentPropsWithoutRef<"a">) {
  return (
    <a href={href} target="_blank" rel="noopener noreferrer" className="text-accent underline underline-offset-2">
      {children}
    </a>
  );
}

const COMPONENTS: Components = {
  p: ({ children }) => <p className="my-1.5 first:mt-0 last:mb-0">{children}</p>,
  a: MarkdownLink,
  ul: ({ children }) => (
    <ul className="my-1.5 list-disc pl-4 marker:text-faint">{children}</ul>
  ),
  ol: ({ children }) => (
    <ol className="my-1.5 list-decimal pl-4 marker:text-faint">{children}</ol>
  ),
  li: ({ children }) => <li className="my-0.5">{children}</li>,
  h1: ({ children, id }) => <h1 id={id} className="markdown-heading text-text">{children}</h1>,
  h2: ({ children, id }) => <h2 id={id} className="markdown-heading text-text">{children}</h2>,
  h3: ({ children, id }) => <h3 id={id} className="markdown-heading text-text">{children}</h3>,
  h4: ({ children, id }) => <h4 id={id} className="markdown-heading text-text">{children}</h4>,
  blockquote: ({ children }) => (
    <blockquote className="my-1.5 border-l border-border pl-2.5 text-faint">
      {children}
    </blockquote>
  ),
  hr: () => <hr className="my-2.5 border-border-soft" />,
  // `[&>code]` resets the inline-code chrome for a fenced block, which is the
  // only way to tell the two apart without react-markdown's retired `inline`.
  pre: ({ children, node }) => isTerminalFence(node) ? <TerminalFence>{children}</TerminalFence> : (
    <pre className="my-2 overflow-x-auto border-l border-border bg-panel px-2.5 py-2 font-mono text-[12.5px] leading-[1.6] text-muted [&>code]:bg-transparent [&>code]:p-0 [&>code]:text-[12.5px]">
      {children}
    </pre>
  ),
  code: ({ children, className }) => (
    <code className={cn("bg-elev px-1 py-px font-mono text-xs", className)}>
      {children}
    </code>
  ),
  table: ({ children }) => (
    <div className="my-2 overflow-x-auto">
      <table className="w-full border-collapse text-left">{children}</table>
    </div>
  ),
  th: ({ children }) => (
    <th className="border-b border-border px-2 py-1 font-mono text-xs font-medium text-faint">
      {children}
    </th>
  ),
  td: ({ children }) => (
    <td className="border-b border-border-soft px-2 py-1 align-top">{children}</td>
  ),
};

/** An image shown as its alt text: nothing is fetched from where the text points. */
const NO_IMAGES: Components = {
  ...COMPONENTS,
  img: ({ alt }) => <span className="text-faint">[image: {alt || "untitled"}]</span>,
};

/** Render readable task and agent prose without enabling raw HTML; with `images`
 * false, text another user published cannot make the reader's browser fetch a URL. */
export function Markdown({
  children,
  className,
  images = true,
  components,
  headingPrefix,
}: {
  children: string;
  className?: string;
  images?: boolean;
  components?: Components;
  headingPrefix?: string;
}) {
  return (
    <div className={cn("text-sm leading-[1.7] break-words", className)}>
      <ReactMarkdown rehypePlugins={headingPrefix ? [[rehypeSlug, { prefix: headingPrefix }]] : []} remarkPlugins={[remarkGfm]} components={{ ...(images ? COMPONENTS : NO_IMAGES), ...components }}>
        {children}
      </ReactMarkdown>
    </div>
  );
}
