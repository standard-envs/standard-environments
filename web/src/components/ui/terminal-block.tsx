import type { ExtraProps } from "react-markdown";
import type { ReactNode } from "react";
import { codeLanguage } from "@/lib/code-languages";
import { cn } from "@/lib/utils";

const TERMINAL = "overflow-x-auto rounded-lg border border-border bg-bg px-3 py-2 font-mono text-[12px] text-text";

/** Display command text without owning its clipboard action. */
export function TerminalBlock({ children, label, prompt = false, action, className }: {
  children: ReactNode; label?: string; prompt?: boolean; action?: ReactNode; className?: string;
}) {
  return (
    <div className="min-w-0">
      <pre data-theme="dark" aria-label={label} className={cn(TERMINAL, className)}>{prompt ? <span aria-hidden="true" className="select-none text-ok">$ </span> : null}<code>{children}</code></pre>
      {action}
    </div>
  );
}

/** Recognize explicitly tagged shell and console fences through the language registry. */
export function isTerminalFence(node: ExtraProps["node"]): boolean {
  const child = node?.children.find((item) => item.type === "element" && item.tagName === "code");
  if (!child || child.type !== "element") return false;
  const classes = child.properties.className;
  if (!Array.isArray(classes)) return false;
  return classes.some((name) => typeof name === "string" && name.startsWith("language-") && codeLanguage(name.slice(9))?.chrome === "terminal");
}

/** Render a recognized shell fence without modifying its original code contents. */
export function TerminalFence({ children }: { children: ReactNode }) {
  return <pre data-theme="dark" className={cn(TERMINAL, "my-2 [&>code]:bg-transparent [&>code]:p-0 [&>code]:text-inherit")}>{children}</pre>;
}
