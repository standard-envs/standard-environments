"use client";

/**
 * Agent prose, rendered (ticket 140.A/B).
 *
 * Compact by construction: no prose plugin, no card, no rounded chrome — the
 * element map below is the whole style layer, sized to sit inside a dense
 * timeline row without pushing it around. Raw HTML stays off (react-markdown's
 * default), so a model that emits a `<script>` tag renders it as text.
 */

import ReactMarkdown, { type Components } from "react-markdown";
import remarkGfm from "remark-gfm";

import { cn } from "@/lib/utils";

const COMPONENTS: Components = {
  p: ({ children }) => <p className="my-1.5 first:mt-0 last:mb-0">{children}</p>,
  a: ({ children, href }) => (
    <a
      href={href}
      target="_blank"
      rel="noopener noreferrer"
      className="text-accent underline underline-offset-2"
    >
      {children}
    </a>
  ),
  ul: ({ children }) => (
    <ul className="my-1.5 list-disc pl-4 marker:text-faint">{children}</ul>
  ),
  ol: ({ children }) => (
    <ol className="my-1.5 list-decimal pl-4 marker:text-faint">{children}</ol>
  ),
  li: ({ children }) => <li className="my-0.5">{children}</li>,
  h1: ({ children }) => <h1 className="section-label mt-3 first:mt-0">{children}</h1>,
  h2: ({ children }) => <h2 className="section-label mt-3 first:mt-0">{children}</h2>,
  h3: ({ children }) => <h3 className="section-label mt-3 first:mt-0">{children}</h3>,
  h4: ({ children }) => <h4 className="section-label mt-3 first:mt-0">{children}</h4>,
  blockquote: ({ children }) => (
    <blockquote className="my-1.5 border-l border-border pl-2.5 text-faint">
      {children}
    </blockquote>
  ),
  hr: () => <hr className="my-2.5 border-border-soft" />,
  // `[&>code]` resets the inline-code chrome for a fenced block, which is the
  // only way to tell the two apart without react-markdown's retired `inline`.
  pre: ({ children }) => (
    <pre className="my-2 overflow-x-auto border-l border-border bg-panel px-2.5 py-2 font-mono text-[11.5px] leading-[1.6] text-muted [&>code]:bg-transparent [&>code]:p-0 [&>code]:text-[11.5px]">
      {children}
    </pre>
  ),
  code: ({ children, className }) => (
    <code className={cn("bg-elev px-1 py-px font-mono text-[11px]", className)}>
      {children}
    </code>
  ),
  table: ({ children }) => (
    <div className="my-2 overflow-x-auto">
      <table className="w-full border-collapse text-left">{children}</table>
    </div>
  ),
  th: ({ children }) => (
    <th className="border-b border-border px-2 py-1 font-mono text-[11px] font-medium text-faint">
      {children}
    </th>
  ),
  td: ({ children }) => (
    <td className="border-b border-border-soft px-2 py-1 align-top">{children}</td>
  ),
};

function componentsWithLinks(resolveHref?: (href: string) => string): Components {
  if (!resolveHref) return COMPONENTS;
  return {
    ...COMPONENTS,
    a: ({ children, href }) => {
      const resolved = resolveHref(href ?? "");
      const local = resolved.startsWith("#");
      return (
        <a
          href={resolved}
          target={local ? undefined : "_blank"}
          rel={local ? undefined : "noopener noreferrer"}
          className="text-accent underline underline-offset-2"
        >
          {children}
        </a>
      );
    },
  };
}

export function Markdown({
  children,
  className,
  resolveHref,
}: {
  children: string;
  className?: string;
  resolveHref?: (href: string) => string;
}) {
  return (
    <div className={cn("text-[12.5px] leading-[1.6] break-words", className)}>
      <ReactMarkdown
        remarkPlugins={[remarkGfm]}
        components={componentsWithLinks(resolveHref)}
      >
        {children}
      </ReactMarkdown>
    </div>
  );
}
