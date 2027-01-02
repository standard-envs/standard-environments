import type { ExtraProps } from "react-markdown";
import type { ReactNode } from "react";
import { cn } from "@/lib/utils";
import { codeLanguageMetadata } from "@/lib/code-language-metadata";

const TERMINAL = "overflow-x-auto rounded-lg border border-border bg-bg px-3 py-2 font-mono text-[12px] text-text";

/** Display command text without owning its clipboard action. */
export function TerminalBlock({ children, label = "Terminal command", prompt = false, action, className, wrap = false }: {
  children: ReactNode; label?: string; prompt?: boolean; action?: ReactNode; className?: string; wrap?: boolean;
}) {
  return (
    <div className="min-w-0">
      <pre data-theme="dark" role="region" tabIndex={0} aria-label={label} className={cn(TERMINAL, wrap && "whitespace-pre-wrap [overflow-wrap:anywhere]", className)}>{prompt ? <span aria-hidden="true" className="select-none text-ok">$ </span> : null}<code>{children}</code></pre>
      {action}
    </div>
  );
}

/** Recognize explicitly tagged shell and console fences. */
export function isTerminalFence(node: ExtraProps["node"]): boolean {
  const child = node?.children.find((item) => item.type === "element" && item.tagName === "code");
  if (!child || child.type !== "element") return false;
  const classes = child.properties.className;
  if (!Array.isArray(classes)) return false;
  return classes.some((name) => typeof name === "string" && name.startsWith("language-") && codeLanguageMetadata(name.slice(9))?.chrome === "terminal");
}

/** Render a recognized shell fence without modifying its original code contents. */
export function TerminalFence({ children }: { children: ReactNode }) {
  return <pre data-theme="dark" role="region" tabIndex={0} aria-label="Terminal output" className={cn(TERMINAL, "my-2 [&>code]:bg-transparent [&>code]:p-0 [&>code]:text-inherit")}>{children}</pre>;
}
