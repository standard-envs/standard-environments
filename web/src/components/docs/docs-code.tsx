"use client";

import { useEffect, useId, useMemo, useRef, useState, type KeyboardEvent, type ReactNode } from "react";
import { Check, Copy } from "lucide-react";
import { codeLanguage, highlightCode } from "@/lib/code-languages";
import styles from "./docs-code.module.css";

const FILE_TITLE = /^(?:#|\/\/)\s*file:\s*(.+)$/;
const COPIED_MS = 1500;

/** Split an optional `# file: name` first line from the code it titles. */
export function docsCodeParts(source: string): { title?: string; titleLine: string; body: string } {
  const newline = source.indexOf("\n");
  const first = newline < 0 ? source : source.slice(0, newline);
  const title = FILE_TITLE.exec(first)?.[1]?.trim();
  if (!title) return { titleLine: "", body: source };
  return { title, titleLine: newline < 0 ? source : source.slice(0, newline + 1), body: newline < 0 ? "" : source.slice(newline + 1) };
}

/** Name a code window: its file title, else its language. */
export function docsCodeLabel(source: string, language: unknown): string {
  const known = codeLanguage(language);
  return docsCodeParts(source).title ?? (known?.chrome === "terminal" ? "Terminal" : known?.name ?? (String(language ?? "") || "Text"));
}

type TerminalLine = { kind: "command" | "comment" | "output"; text: string };

/** Classify shell text by line; with no `$ ` prompts, every non-comment line is a command. */
export function docsTerminalLines(body: string): TerminalLine[] {
  const raw = body.split("\n");
  const prompted = raw.some(/** Detect a prompt anywhere in the block. */ (line) => line.startsWith("$ "));
  let continued = false;
  return raw.map(/** Give one line its role, following backslash continuations. */ (text) => {
    const kind = continued ? "command" : text.trimStart().startsWith("#") ? "comment" : !prompted || text.startsWith("$ ") ? "command" : "output";
    continued = kind === "command" && text.trimEnd().endsWith("\\");
    return { kind, text };
  });
}

/** Tell whether a code window is a terminal: untitled, in a shell language. */
function terminalWindow(title: string | undefined, language: unknown): boolean {
  return !title && codeLanguage(language)?.chrome === "terminal";
}

/** The text Copy pastes for a stored code block: a terminal's commands without prompts, else the code. */
export function docsCopyText(source: string, language: unknown): string {
  const { title, body } = docsCodeParts(source);
  if (!terminalWindow(title, language)) return body;
  return docsTerminalLines(body).filter(/** Keep non-empty commands. */ (line) => line.kind === "command" && line.text).map(/** Drop the prompt. */ (line) => line.text.replace(/^\$ /, "")).join("\n");
}

/** Copy a code window's text and confirm briefly. */
function CopyButton({ text }: { text: string }) {
  const [state, setState] = useState<"idle" | "copied" | "failed">("idle");
  const timer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);
  useEffect(/** Cancel the one-shot reset on unmount. */ () => /** Clear any pending reset. */ () => { if (timer.current) clearTimeout(timer.current); }, []);
  /** Write to the clipboard and show the outcome for a moment. */
  async function copy() {
    let next: "copied" | "failed" = "copied";
    try { await navigator.clipboard.writeText(text); } catch { next = "failed"; }
    setState(next);
    if (timer.current) clearTimeout(timer.current);
    timer.current = setTimeout(/** Return to the resting label. */ () => setState("idle"), COPIED_MS);
  }
  const label = state === "copied" ? "Copied" : state === "failed" ? "Copy failed" : "Copy";
  return <button type="button" className={styles.copy} aria-label={label} title={label} onClick={copy}>{state === "copied" ? <Check aria-hidden="true" size={14} /> : <Copy aria-hidden="true" size={14} />}</button>;
}

/** Render shell text line by line, keeping every stored character in the DOM. */
function TerminalBody({ body }: { body: string }) {
  return docsTerminalLines(body).map(/** Render one line with its newline. */ (line, index) => <span key={index}>{index ? "\n" : null}<span data-line={line.kind} className={styles[line.kind]}>{line.kind === "command" && line.text.startsWith("$ ") ? <><span className={styles.prompt}>$ </span>{line.text.slice(2)}</> : line.text}</span></span>);
}

/** A dark terminal or file window around one stored code block. */
export function DocsCode({ blockId, source, language, header }: { blockId: string; source: string; language: unknown; header?: ReactNode }) {
  const { title, titleLine, body } = docsCodeParts(source);
  const terminal = terminalWindow(title, language);
  const label = docsCodeLabel(source, language);
  const highlighted = useMemo(/** Color a file's code once per change. */ () => terminal ? null : highlightCode(body, language), [body, language, terminal]);
  return <figure aria-label={label} className={styles.window} data-chrome={terminal ? "terminal" : "file"}>
    <div className={styles.bar}>
      {terminal && <span aria-hidden="true" className={styles.lights}><i /><i /><i /></span>}
      {header ?? <span className={styles.title}>{title ?? label}</span>}
      <CopyButton text={docsCopyText(source, language)} />
    </div>
    <pre className={styles.pre}><code data-doc-block-content={blockId} className={styles.code}><span hidden>{titleLine}</span>{terminal ? <TerminalBody body={body} /> : highlighted === null ? <span>{body}</span> : <span dangerouslySetInnerHTML={{ __html: highlighted }} />}</code></pre>
  </figure>;
}

/** Show adjacent code blocks as tabs; a revealed block brings its own tab forward. */
export function DocsCodeTabs({ items, revealBlockId, renderPanel }: { items: { id: string; label: string }[]; revealBlockId?: string; renderPanel: (id: string, tabs?: ReactNode) => ReactNode }) {
  const group = useId();
  const [chosen, setChosen] = useState(items[0]!.id);
  const [lastReveal, setLastReveal] = useState<string>();
  if (revealBlockId !== lastReveal) {
    setLastReveal(revealBlockId);
    if (items.some(/** Check that this group holds the revealed block. */ (item) => item.id === revealBlockId)) setChosen(revealBlockId!);
  }
  const active = items.some(/** Keep the choice while the block exists. */ (item) => item.id === chosen) ? chosen : items[0]!.id;
  const refocus = useRef(false);
  useEffect(/** Focus the tab the arrow keys chose, once its panel's strip has mounted. */ () => {
    if (!refocus.current) return;
    refocus.current = false;
    document.getElementById(`${group}-tab-${active}`)?.focus();
  }, [active, group]);
  /** Open another sample and say whether it changed: a same-value update can replay over a later reveal. */
  function choose(id: string) {
    if (id === active) return false;
    setChosen(id);
    return true;
  }
  /** Move between tabs with the arrow, Home and End keys. */
  function move(event: KeyboardEvent<HTMLButtonElement>, index: number) {
    const next = { ArrowLeft: index - 1 + items.length, ArrowRight: index + 1, Home: 0, End: items.length - 1 }[event.key];
    if (next === undefined || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
    event.preventDefault();
    refocus.current = choose(items[next % items.length]!.id);
  }
  const tabs = <div role="tablist" className={styles.tabs}>{items.map(/** Render one tab. */ (item, index) => <button key={item.id} id={`${group}-tab-${item.id}`} type="button" role="tab" aria-selected={item.id === active} aria-controls={`${group}-panel-${item.id}`} tabIndex={item.id === active ? 0 : -1} className={styles.tab} onClick={/** Show this sample. */ () => choose(item.id)} onKeyDown={/** Handle arrow keys on this tab. */ (event) => move(event, index)}>{item.label}</button>)}</div>;
  return <div>{items.map(/** Render one panel, with the tab strip when it is showing. */ (item) => <div key={item.id} id={`${group}-panel-${item.id}`} role="tabpanel" aria-labelledby={`${group}-tab-${item.id}`} hidden={item.id !== active}>{renderPanel(item.id, item.id === active ? tabs : undefined)}</div>)}</div>;
}
