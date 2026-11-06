"use client";

import { Fragment, useEffect, useRef, useState, type ReactNode } from "react";
import Image from "next/image";
import { MessageSquare } from "lucide-react";
import type { DocsBlock, DocsInline } from "@/data/docs-client";
import { API_BASE_URL } from "@/lib/api-base";
import { DocsDiagram } from "./docs-diagram";

const colors: Record<string, string> = { gray: "#787774", brown: "#9f6b53", red: "#c73631", orange: "#bc6b21", yellow: "#a98116", green: "#337b54", blue: "#2874ad", purple: "#8053a8", pink: "#b54b82" };

/** Admit ordinary web and local links while excluding executable protocols. */
export function docsSafeHref(value: string): string | undefined {
  if (/[\\\u0000-\u001f]/.test(value)) return undefined;
  return /^(https?:\/\/|mailto:|\/(?!\/)|#)/i.test(value) ? value : undefined;
}

/** Render structured inline text without injecting persisted HTML. */
function inlineContent(items: DocsInline[] = []): ReactNode {
  return items.map(/** Render one persisted inline span. */ (item, index) => {
    if (item.type === "link") {
      const href = docsSafeHref(item.href ?? "");
      return href ? <a key={index} href={href} className="text-accent underline">{inlineContent(item.content)}</a> : <Fragment key={index}>{inlineContent(item.content)}</Fragment>;
    }
    let text: ReactNode = item.text ?? "";
    if (item.styles?.code) text = <code className="rounded bg-panel px-1 font-mono text-sm">{text}</code>;
    if (item.styles?.bold) text = <strong>{text}</strong>;
    if (item.styles?.italic) text = <em>{text}</em>;
    if (item.styles?.underline) text = <u>{text}</u>;
    if (item.styles?.strike) text = <s>{text}</s>;
    const color = colors[String(item.styles?.textColor)];
    const backgroundColor = colors[String(item.styles?.backgroundColor)];
    return <Fragment key={index}>{color || backgroundColor ? <span style={{ color, backgroundColor: backgroundColor ? `${backgroundColor}24` : undefined }}>{text}</span> : text}</Fragment>;
  });
}

/** Read the stored diagram source without generated rendering labels. */
export function docsInlineText(items: DocsInline[]): string {
  return items.map(/** Collect text from this inline span. */ (item) => item.text ?? docsInlineText(item.content ?? [])).join("");
}

/** Accept documentation images only from the authenticated image route. */
export function docsImageUrl(value: unknown): string | undefined {
  if (typeof value !== "string") return undefined;
  const match = /^(?:\/api\/ge)?\/docs\/images\/([a-f0-9]{64})$/.exec(value);
  return match ? `${API_BASE_URL}/docs/images/${match[1]}` : undefined;
}

type ImageWaiter = { start: () => void; active: boolean; released: boolean };
const IMAGE_LOAD_LIMIT = 2;
const imageWaiters: ImageWaiter[] = [];
let activeImageLoads = 0;

/** Start queued image loads while admission capacity is available. */
function startWaitingImages() {
  while (activeImageLoads < IMAGE_LOAD_LIMIT && imageWaiters.length) {
    const waiter = imageWaiters.shift()!;
    if (waiter.released) continue;
    waiter.active = true; activeImageLoads += 1; waiter.start();
  }
}

/** Reserve a load slot until it completes or its block unmounts. */
export function reserveImageLoad(start: () => void): () => void {
  const waiter: ImageWaiter = { start, active: false, released: false };
  imageWaiters.push(waiter); startWaitingImages();
  return /** Release this reservation once. */ () => {
    if (waiter.released) return;
    waiter.released = true;
    if (waiter.active) activeImageLoads -= 1;
    else { const index = imageWaiters.indexOf(waiter); if (index >= 0) imageWaiters.splice(index, 1); }
    startWaitingImages();
  };
}

/** Use the same bounded backoff for editor and reader image loads. */
export function docsImageRetryDelay(attempt: number): number { return 1000 * 2 ** attempt + Math.floor(Math.random() * 250); }

/** Load one authenticated image with bounded admission and failure-only retries. */
function DocsImage({ src, name, width, alignment }: { src: string; name: string; width: number; alignment: string }) {
  const [attempt, setAttempt] = useState(0);
  const [round, setRound] = useState(0);
  const [ready, setReady] = useState(false);
  const [failed, setFailed] = useState(false);
  const release = useRef<(() => void) | undefined>(undefined);
  const timer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);
  useEffect(/** Reserve a slot for this attempt and release it on cleanup. */ () => {
    let alive = true;
    const cancel = reserveImageLoad(/** Begin loading when a slot is granted. */ () => { if (alive) setReady(true); });
    release.current = cancel;
    return /** Cancel this attempt if the block unmounts or changes. */ () => { alive = false; cancel(); if (release.current === cancel) release.current = undefined; };
  }, [attempt, round, src]);
  useEffect(/** Cancel failure-only backoff when the image unmounts. */ () => /** Clear any pending retry. */ () => { if (timer.current) clearTimeout(timer.current); }, []);
  /** Release the slot after the browser receives the image. */
  function loaded() { release.current?.(); release.current = undefined; }
  /** Retry transient failures finitely, then offer a manual retry. */
  function failedLoad() {
    if (!release.current) return;
    loaded(); setReady(false);
    if (attempt >= 3) { setFailed(true); return; }
    const delay = docsImageRetryDelay(attempt);
    timer.current = setTimeout(/** Start the next attempt after a failure. */ () => { timer.current = undefined; setAttempt(/** Advance the retry count. */ (previous) => previous + 1); }, delay);
  }
  if (failed) return <p role="alert">Image unavailable. <button type="button" className="text-accent underline" onClick={/** Restart attempts after an explicit retry. */ () => { setFailed(false); setAttempt(0); setRound(/** Start a fresh manual retry round. */ (previous) => previous + 1); }}>Retry {name}</button></p>;
  if (!ready) return <p className="text-sm text-muted">Loading image…</p>;
  return <Image key={`${round}-${attempt}`} unoptimized loading="eager" src={attempt || round ? `${src}?docsRetry=${round}-${attempt}` : src} width={width} height={800} alt={name} onLoad={loaded} onError={failedLoad} className={`h-auto max-h-[36rem] max-w-full rounded-lg object-contain ${alignment}`} />;
}

/** Reveal a link-only image through the same admission and retry queue as previews. */
function DocsImageLink({ src, name, width, alignment }: { src: string; name: string; width: number; alignment: string }) {
  const [open, setOpen] = useState(false);
  return open ? <DocsImage src={src} name={name} width={width} alignment={alignment} /> : <button type="button" className="text-accent underline" onClick={/** Reveal the image in the guide. */ () => setOpen(true)}>{name}</button>;
}

/** Bound unvalidated local preview spans before allocating table geometry. */
function boundedSpan(value: unknown): number {
  return typeof value === "number" && Number.isInteger(value) && value >= 1 && value <= 100 ? value : 1;
}

/** Preserve BlockNote table geometry, header relationships, and supported cell styles. */
function Table({ content }: { content: Exclude<DocsBlock["content"], DocsInline[] | undefined> }) {
  const widths = content.columnWidths?.map(/** Discard invalid preview widths. */ (width) => typeof width === "number" && width > 0 && width <= 4096 ? width : undefined);
  const occupiedUntil: number[] = [];
  return <div className="overflow-auto"><table className={`border-collapse text-left ${widths?.some(/** Detect any explicit column width. */ (width) => width !== undefined) ? "" : "w-full"}`}>
    {widths?.length ? <colgroup>{widths.map(/** Apply each retained width to its column. */ (width, index) => <col key={index} style={width === undefined ? undefined : { width }} />)}</colgroup> : null}
    <tbody>{content.rows.map(/** Render a row while tracking spans from previous rows. */ (row, index) => {
      let column = 0;
      return <tr key={index}>{row.cells.map(/** Place this cell at its displayed column. */ (cell, cellIndex) => {
      const props = Array.isArray(cell) ? undefined : cell.props;
      while (occupiedUntil[column] > index) column++;
      const cellColumn = column;
      const colspan = boundedSpan(props?.colspan);
      const rowspan = boundedSpan(props?.rowspan);
      // Crossing rowspans are HTML table-model errors; retain both occupied lifetimes.
      for (let offset = 0; offset < colspan; offset++) occupiedUntil[column + offset] = Math.max(occupiedUntil[column + offset] ?? 0, index + rowspan);
      column += colspan;
      const headerRow = index < (content.headerRows ?? 0);
      const headerColumn = cellColumn < (content.headerCols ?? 0);
      const Cell = headerRow || headerColumn ? "th" : "td";
      const alignment = props?.textAlignment;
      const backgroundColor = colors[String(props?.backgroundColor)];
      return <Cell key={cellIndex} scope={headerRow ? "col" : headerColumn ? "row" : undefined} colSpan={colspan} rowSpan={rowspan} className={`border border-border p-2 ${headerRow || headerColumn ? "bg-panel font-semibold" : ""}`} style={{ textAlign: alignment === "left" || alignment === "center" || alignment === "right" || alignment === "justify" ? alignment : undefined, color: colors[String(props?.textColor)], backgroundColor: backgroundColor ? `${backgroundColor}24` : undefined }}>{inlineContent(Array.isArray(cell) ? cell : cell.content)}</Cell>;
    })}</tr>;
    })}</tbody>
  </table></div>;
}

/** Render a single read-only block using its persisted ID as its deep-link anchor. */
function Block({ block, onBlockClick, selectedBlockId, idPrefix, listNumber }: { block: DocsBlock; onBlockClick?: (id: string) => void; selectedBlockId?: string | null; idPrefix: string; listNumber?: number }) {
  const content = Array.isArray(block.content) ? inlineContent(block.content) : null;
  let body: ReactNode;
  if (block.type === "heading") {
    const level = Number(block.props?.level ?? 1);
    body = level === 1 ? <h2 className="text-xl font-semibold leading-snug mt-2">{content}</h2> : level === 2 ? <h3 className="text-lg font-semibold leading-snug mt-2">{content}</h3> : <h4 className="text-base font-semibold leading-snug mt-2">{content}</h4>;
  } else if (block.type === "image") {
    const src = docsImageUrl(block.props?.url);
    const width = Number(block.props?.previewWidth);
    const imageAlignment = block.props?.textAlignment === "center" ? "mx-auto" : block.props?.textAlignment === "right" ? "ml-auto" : "";
    const name = String(block.props?.name ?? "") || "Documentation image";
    body = <figure>{src ? block.props?.showPreview === false ? <DocsImageLink key={src} src={src} width={width > 0 && width <= 4096 ? width : 1200} name={name} alignment={imageAlignment} /> : <DocsImage key={src} src={src} width={width > 0 && width <= 4096 ? width : 1200} name={name} alignment={imageAlignment} /> : <p>Image unavailable</p>}{Boolean(block.props?.caption) && <figcaption data-doc-block-content={block.id} className="mt-2 text-sm text-muted">{String(block.props?.caption)}</figcaption>}</figure>;
  } else if (block.type === "codeBlock") {
    body = block.props?.language === "mermaid" ? <DocsDiagram code={Array.isArray(block.content) ? docsInlineText(block.content) : ""} /> : <pre className="overflow-auto rounded-lg border border-border-soft bg-panel p-4 text-sm"><code>{content}</code></pre>;
  } else if (block.type === "quote") {
    body = <blockquote className="border-l-2 border-border pl-4 italic">{content}</blockquote>;
  } else if (block.type === "divider") {
    body = <hr className="border-border" />;
  } else if (block.type === "table" && block.content && !Array.isArray(block.content)) {
    body = <Table content={block.content} />;
  } else if (block.type === "checkListItem") {
    body = <div className="flex gap-3"><input type="checkbox" disabled checked={Boolean(block.props?.checked)} aria-label={Array.isArray(block.content) ? docsInlineText(block.content) : "Checklist item"} /><p data-doc-block-content={block.id} className="min-w-0">{content}</p></div>;
  } else if (block.type === "bulletListItem" || block.type === "numberedListItem") {
    body = <div className="flex gap-3"><span aria-hidden={block.type === "bulletListItem" ? true : undefined}>{block.type === "numberedListItem" ? `${listNumber}.` : "•"}</span><p data-doc-block-content={block.id} className="min-w-0">{content}</p></div>;
  } else {
    body = <p className="min-h-5 whitespace-pre-wrap">{content}</p>;
  }
  const alignment = block.props?.textAlignment;
  const blockStyle = { textAlign: alignment === "center" || alignment === "right" || alignment === "justify" ? alignment : undefined, color: colors[String(block.props?.textColor)], backgroundColor: colors[String(block.props?.backgroundColor)] ? `${colors[String(block.props?.backgroundColor)]}24` : undefined } as const;
  return <div id={`${idPrefix}${block.id}`} data-doc-block-id={block.id} data-docs-block-id={block.id}  className={`group/doc-block relative scroll-mt-20 rounded py-1 pr-7 ${selectedBlockId === block.id ? "bg-accent/10 ring-1 ring-accent" : ""}`}>
    {onBlockClick && <button type="button" className="absolute right-0 top-1 rounded p-1.5 text-muted opacity-0 transition-opacity hover:bg-elev hover:text-accent focus:opacity-100 group-hover/doc-block:opacity-100 group-focus-within/doc-block:opacity-100" aria-label={`Discuss this ${block.type} block`} title="Comment on this section" onClick={/** Open discussion for this block. */ () => onBlockClick(block.id)}><MessageSquare aria-hidden="true" size={14} /></button>}
    {block.type === "heading" && block.props?.isToggleable === true && block.children?.length ? <details open>
      <summary className="cursor-pointer"><div data-doc-block-content={block.id} style={blockStyle}>{body}</div></summary>
      <div className="ml-5"><DocsBlocks blocks={block.children} onBlockClick={onBlockClick} selectedBlockId={selectedBlockId} idPrefix={idPrefix} /></div>
    </details> : <>
      <div data-doc-block-content={["bulletListItem", "numberedListItem", "checkListItem", "image", "table"].includes(block.type) || block.type === "codeBlock" && block.props?.language === "mermaid" ? undefined : block.id} style={blockStyle}>{body}</div>
      {!!block.children?.length && <div className="ml-5"><DocsBlocks blocks={block.children} onBlockClick={onBlockClick} selectedBlockId={selectedBlockId} idPrefix={idPrefix} /></div>}
    </>}
  </div>;
}

/** Read-only rendering shared by published pages, previews, and revision history. */
export function DocsBlocks({ blocks, onBlockClick, selectedBlockId, idPrefix = "" }: { blocks: DocsBlock[]; onBlockClick?: (id: string) => void; selectedBlockId?: string | null; idPrefix?: string }) {
  const rendered: ReactNode[] = [];
  let listItems: ReactNode[] = [];
  let listKind: "numbered" | "bullet" | undefined;
  let listKey = "";
  let listNumber = 0;
  /** Close a contiguous run without merging different list kinds. */
  function flushList() {
    if (!listKind || !listItems.length) return;
    const List = listKind === "numbered" ? "ol" : "ul";
    rendered.push(<List key={`list-${listKey}`} role="list" className="list-none space-y-1">{listItems}</List>);
    listItems = [];
    listKind = undefined;
    listNumber = 0;
  }
  for (const block of blocks) {
    const kind = block.type === "numberedListItem" ? "numbered" : block.type === "bulletListItem" ? "bullet" : undefined;
    if (kind !== listKind) flushList();
    if (kind) {
      if (!listKind) { listKind = kind; listKey = block.id; }
      const start = block.props?.start;
      listNumber = kind === "numbered" ? typeof start === "number" && Number.isInteger(start) && start >= 1 && start <= 100_000 ? start : listNumber + 1 : 0;
      listItems.push(<li key={block.id} value={kind === "numbered" ? listNumber : undefined}><Block block={block} onBlockClick={onBlockClick} selectedBlockId={selectedBlockId} idPrefix={idPrefix} listNumber={listNumber} /></li>);
    } else rendered.push(<Block key={block.id} block={block} onBlockClick={onBlockClick} selectedBlockId={selectedBlockId} idPrefix={idPrefix} />);
  }
  flushList();
  return <div className="docs-blocks space-y-1 whitespace-pre-wrap break-words text-sm leading-[1.6]">{rendered}</div>;
}
