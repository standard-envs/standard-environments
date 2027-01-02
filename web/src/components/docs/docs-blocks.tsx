"use client";

import { Fragment, useEffect, useRef, useState, type ReactNode } from "react";
import Image from "next/image";
import { Info, Lightbulb, MessageSquare, OctagonAlert, TriangleAlert, type LucideIcon } from "lucide-react";
import { Button } from "@/components/ui/button";
import type { DocsBlock, DocsInline } from "@/lib/docs-block-types";
import { API_BASE_URL } from "@/lib/api-base";
import { DocsCode, DocsCodeTabs, docsCodeLabel } from "./docs-code";
import { DocsDiagram } from "./docs-diagram";
import styles from "./docs-blocks.module.css";

const colors: Record<string, string> = { gray: "#666562", brown: "#8e5c45", red: "#c73631", orange: "#9c4e08", yellow: "#856400", green: "#337b54", blue: "#2874ad", purple: "#8053a8", pink: "#b54b82" };

/** A quote given one of these backgrounds is a callout; any other quote stays a quote. */
const CALLOUTS: Record<string, { label: string; Icon: LucideIcon }> = {
  blue: { label: "Note", Icon: Info },
  green: { label: "Tip", Icon: Lightbulb },
  yellow: { label: "Warning", Icon: TriangleAlert },
  red: { label: "Danger", Icon: OctagonAlert },
};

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
      return href ? <a key={index} href={href} className={styles.link}>{inlineContent(item.content)}</a> : <Fragment key={index}>{inlineContent(item.content)}</Fragment>;
    }
    let text: ReactNode = item.text ?? "";
    if (item.styles?.code) text = <code className={styles.inlineCode}>{text}</code>;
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

/** Accept a documentation asset only from its own authenticated upload route. */
function docsMediaUrl(route: "images" | "videos", value: unknown): string | undefined {
  if (typeof value !== "string") return undefined;
  const match = new RegExp(`^(?:/api/ge)?/docs/${route}/([a-f0-9]{64})$`).exec(value);
  return match ? `${API_BASE_URL}/docs/${route}/${match[1]}` : undefined;
}

/** Accept documentation images only from the authenticated image route. */
export function docsImageUrl(value: unknown): string | undefined {
  return docsMediaUrl("images", value);
}

/** Accept documentation videos only from the authenticated video route. */
export function docsVideoUrl(value: unknown): string | undefined {
  return docsMediaUrl("videos", value);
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

/** Notice for an image or video that cannot be shown, in the error status color (UI rule 1). */
function MediaUnavailable({ kind, retry }: { kind: "Image" | "Video"; retry?: ReactNode }) {
  return retry ? <p role="alert" className="text-err">{kind} unavailable. {retry}</p> : <p className="text-err">{kind} unavailable</p>;
}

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
  if (failed) return <MediaUnavailable kind="Image" retry={<Button type="button" onClick={/** Restart attempts after an explicit retry. */ () => { setFailed(false); setAttempt(0); setRound(/** Start a fresh manual retry round. */ (previous) => previous + 1); }}>Retry {name}</Button>} />;
  if (!ready) return <p className="text-sm text-muted">Loading image…</p>;
  return <Image key={`${round}-${attempt}`} unoptimized loading="eager" src={attempt || round ? `${src}?docsRetry=${round}-${attempt}` : src} width={width} height={800} alt={name} onLoad={loaded} onError={failedLoad} className={`h-auto max-h-[36rem] max-w-full rounded-lg object-contain ${alignment}`} />;
}

/** Reveal a link-only image through the same admission and retry queue as previews. */
function DocsImageLink({ src, name, width, alignment }: { src: string; name: string; width: number; alignment: string }) {
  const [open, setOpen] = useState(false);
  return open ? <DocsImage src={src} name={name} width={width} alignment={alignment} /> : <Button type="button" onClick={/** Reveal the image in the guide. */ () => setOpen(true)}>{name}</Button>;
}

/** Play an uploaded video at its saved width, or a button that reveals it when the
 *  block hides its preview, as image blocks do. */
function DocsVideo({ src, name, width, alignment, preview }: { src: string; name: string; width?: number; alignment: string; preview: boolean }) {
  const [open, setOpen] = useState(preview);
  if (!open) return <Button type="button" onClick={/** Reveal the video in the guide. */ () => setOpen(true)}>{name}</Button>;
  return <video src={src} controls playsInline preload="metadata" aria-label={name} style={width ? { width } : undefined} className={`block max-w-full rounded-md border border-border ${width ? "" : "w-full"} ${alignment}`} />;
}

/** Bound unvalidated local preview spans before allocating table geometry. */
function boundedSpan(value: unknown): number {
  return typeof value === "number" && Number.isInteger(value) && value >= 1 && value <= 100 ? value : 1;
}

/** Preserve BlockNote table geometry, header relationships, and supported cell styles. */
function Table({ content }: { content: Exclude<DocsBlock["content"], DocsInline[] | undefined> }) {
  const widths = content.columnWidths?.map(/** Discard invalid preview widths. */ (width) => typeof width === "number" && width > 0 && width <= 4096 ? width : undefined);
  const occupiedUntil: number[] = [];
  return <div className={styles.tableFrame}><table className={`${styles.table} ${widths?.some(/** Detect any explicit column width. */ (width) => width !== undefined) ? "" : "w-full"}`}>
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
      return <Cell key={cellIndex} scope={headerRow ? "col" : headerColumn ? "row" : undefined} colSpan={colspan} rowSpan={rowspan} data-header={headerRow || headerColumn || undefined} style={{ textAlign: alignment === "left" || alignment === "center" || alignment === "right" || alignment === "justify" ? alignment : undefined, color: colors[String(props?.textColor)], backgroundColor: backgroundColor ? `${backgroundColor}24` : undefined }}>{inlineContent(Array.isArray(cell) ? cell : cell.content)}</Cell>;
    })}</tr>;
    })}</tbody>
  </table></div>;
}

/** Options the block list hands one block because of its neighbours. */
type BlockPlacement = { listNumber?: number; step?: boolean; codeHeader?: ReactNode };
type BlockContext = { onBlockClick?: (id: string) => void; selectedBlockId?: string | null; idPrefix: string; revealBlockId?: string; headingRanks: Map<number, 2 | 3 | 4> };

/** Map distinct authored heading levels to consecutive h2-h4 tags so guides never skip a rank. */
function headingRanks(blocks: DocsBlock[]): Map<number, 2 | 3 | 4> {
  const levels = new Set<number>();
  /** Walk blocks recursively to collect distinct authored heading levels. */
  const walk = (list: DocsBlock[]) => {
    for (const block of list) {
      if (block.type === "heading") {
        const raw = Number(block.props?.level ?? 1);
        levels.add(Number.isFinite(raw) && raw >= 1 ? raw : 1);
      }
      if (block.children?.length) walk(block.children);
    }
  };
  walk(blocks);
  const sorted = [...levels].sort(/** Order heading levels from outermost to deepest. */ (a, b) => a - b);
  return new Map(sorted.map(/** Assign consecutive h2-h4 ranks. */ (level, index) => [level, Math.min(4, 2 + index) as 2 | 3 | 4]));
}

/** Read the stored source of a code block. */
function codeSource(block: DocsBlock): string {
  return Array.isArray(block.content) ? docsInlineText(block.content) : "";
}

/** Tell whether a block renders in a code window rather than as a diagram. */
function isCodeWindow(block: DocsBlock): boolean {
  return block.type === "codeBlock" && block.props?.language !== "mermaid";
}

/** Render a single read-only block using its persisted ID as its deep-link anchor. */
function Block({ block, context, placement = {} }: { block: DocsBlock; context: BlockContext; placement?: BlockPlacement }) {
  const { onBlockClick, selectedBlockId, idPrefix } = context;
  const { listNumber, step, codeHeader } = placement;
  const content = Array.isArray(block.content) ? inlineContent(block.content) : null;
  const callout = block.type === "quote" ? CALLOUTS[String(block.props?.backgroundColor)] : undefined;
  let body: ReactNode;
  if (block.type === "heading") {
    const raw = Number(block.props?.level ?? 1);
    const level = Number.isFinite(raw) && raw >= 1 ? raw : 1;
    const tagLevel = context.headingRanks.get(level) ?? 2;
    body = tagLevel === 2 ? <h2 className={styles.h2}>{content}</h2> : tagLevel === 3 ? <h3 className={styles.h3}>{content}</h3> : <h4 className={styles.h3}>{content}</h4>;
  } else if (block.type === "image") {
    const src = docsImageUrl(block.props?.url);
    const width = Number(block.props?.previewWidth);
    const imageAlignment = block.props?.textAlignment === "center" ? "mx-auto" : block.props?.textAlignment === "right" ? "ml-auto" : "";
    const name = String(block.props?.name ?? "") || "Documentation image";
    body = <figure>{src ? block.props?.showPreview === false ? <DocsImageLink key={src} src={src} width={width > 0 && width <= 4096 ? width : 1200} name={name} alignment={imageAlignment} /> : <DocsImage key={src} src={src} width={width > 0 && width <= 4096 ? width : 1200} name={name} alignment={imageAlignment} /> : <MediaUnavailable kind="Image" />}{Boolean(block.props?.caption) && <figcaption data-doc-block-content={block.id} className="mt-2 text-sm text-muted">{String(block.props?.caption)}</figcaption>}</figure>;
  } else if (block.type === "video") {
    const src = docsVideoUrl(block.props?.url);
    const width = Number(block.props?.previewWidth);
    const videoAlignment = block.props?.textAlignment === "center" ? "mx-auto" : block.props?.textAlignment === "right" ? "ml-auto" : "";
    const name = String(block.props?.name ?? "") || "Documentation video";
    body = <figure>{src ? <DocsVideo key={`${src}:${block.props?.showPreview !== false}`} src={src} name={name} width={width > 0 && width <= 4096 ? width : undefined} alignment={videoAlignment} preview={block.props?.showPreview !== false} /> : <MediaUnavailable kind="Video" />}{Boolean(block.props?.caption) && <figcaption data-doc-block-content={block.id} className="mt-2 text-sm text-muted">{String(block.props?.caption)}</figcaption>}</figure>;
  } else if (block.type === "codeBlock") {
    body = isCodeWindow(block) ? <DocsCode blockId={block.id} source={codeSource(block)} language={block.props?.language} header={codeHeader} /> : <DocsDiagram code={codeSource(block)} />;
  } else if (callout) {
    body = <aside role="note" aria-label={callout.label} className={styles.callout} data-kind={callout.label.toLowerCase()}><callout.Icon aria-hidden="true" size={16} className={styles.calloutIcon} /><div data-doc-block-content={block.id} className="min-w-0">{content}</div></aside>;
  } else if (block.type === "quote") {
    body = <blockquote className={styles.quote}>{content}</blockquote>;
  } else if (block.type === "divider") {
    body = <hr className={styles.divider} />;
  } else if (block.type === "table" && block.content && !Array.isArray(block.content)) {
    body = <Table content={block.content} />;
  } else if (block.type === "checkListItem") {
    body = <div className="flex gap-3"><input type="checkbox" disabled checked={Boolean(block.props?.checked)} aria-label={Array.isArray(block.content) ? docsInlineText(block.content) : "Checklist item"} /><p data-doc-block-content={block.id} className="min-w-0">{content}</p></div>;
  } else if (step) {
    body = <div className={styles.stepHead}><span data-step-number className={styles.stepNumber}>{listNumber}<span className="sr-only">.</span></span><p data-doc-block-content={block.id} className={styles.stepTitle}>{content}</p></div>;
  } else if (block.type === "bulletListItem" || block.type === "numberedListItem") {
    body = <div className={styles.listItem}><span aria-hidden={block.type === "bulletListItem" ? true : undefined} className={styles.marker}>{block.type === "numberedListItem" ? `${listNumber}.` : "•"}</span><p data-doc-block-content={block.id} className="min-w-0">{content}</p></div>;
  } else {
    body = <p className="min-h-5">{content}</p>;
  }
  const alignment = block.props?.textAlignment;
  const backgroundColor = callout ? undefined : colors[String(block.props?.backgroundColor)];
  const blockStyle = { textAlign: alignment === "center" || alignment === "right" || alignment === "justify" ? alignment : undefined, color: colors[String(block.props?.textColor)], backgroundColor: backgroundColor ? `${backgroundColor}24` : undefined } as const;
  const childContext = <BlockList blocks={block.children ?? []} context={context} />;
  const contentOnInner = ["bulletListItem", "numberedListItem", "checkListItem", "image", "video", "table", "codeBlock"].includes(block.type) || Boolean(callout);
  return <div id={`${idPrefix}${block.id}`} data-doc-block-id={block.id} data-docs-block-id={block.id} data-block-type={block.type} className={`group/doc-block relative scroll-mt-20 rounded pr-7 ${selectedBlockId === block.id ? styles.selected : ""}`}>
    {onBlockClick && <button type="button" className="absolute right-0 top-1 rounded p-1.5 text-muted opacity-0 transition-opacity hover:bg-elev hover:text-accent focus:opacity-100 group-hover/doc-block:opacity-100 group-focus-within/doc-block:opacity-100 [@media(hover:none)]:opacity-70" aria-label={`Discuss this ${block.type} block`} title="Comment on this section" onClick={/** Open discussion for this block. */ () => onBlockClick(block.id)}><MessageSquare aria-hidden="true" size={14} /></button>}
    {block.type === "heading" && block.props?.isToggleable === true && block.children?.length ? <details open>
      <summary className="cursor-pointer"><div data-doc-block-content={block.id} style={blockStyle}>{body}</div></summary>
      <div className="ml-5">{childContext}</div>
    </details> : <>
      <div data-doc-block-content={contentOnInner ? undefined : block.id} style={blockStyle}>{body}</div>
      {!!block.children?.length && <div className={step ? styles.stepBody : "ml-5"}>{childContext}</div>}
    </>}
  </div>;
}

/** Render a list of blocks with a shared heading baseline and optional top-level table extension. */
function BlockList({ blocks, context, renderAfterTable }: { blocks: DocsBlock[]; context: BlockContext; renderAfterTable?: (blockId: string) => ReactNode }) {
  const { revealBlockId } = context;
  const rendered: ReactNode[] = [];
  let index = 0;
  while (index < blocks.length) {
    const block = blocks[index]!;
    const kind = block.type === "numberedListItem" ? "numbered" : block.type === "bulletListItem" ? "bullet" : undefined;
    if (kind) {
      const run: { block: DocsBlock; number: number }[] = [];
      let number = 0;
      for (; index < blocks.length && blocks[index]!.type === block.type; index++) {
        const item = blocks[index]!;
        const start = item.props?.start;
        number = kind === "numbered" ? typeof start === "number" && Number.isInteger(start) && start >= 1 && start <= 100_000 ? start : number + 1 : 0;
        run.push({ block: item, number });
      }
      const List = kind === "numbered" ? "ol" : "ul";
      const steps = kind === "numbered" && run.some(/** Detect items with nested detail. */ (item) => item.block.children?.length);
      rendered.push(<List key={`list-${block.id}`} role="list" data-steps={steps || undefined} className={steps ? styles.steps : styles.list}>{run.map(/** Render one list item. */ (item) => <li key={item.block.id} value={kind === "numbered" ? item.number : undefined} className={steps ? styles.step : undefined}><Block block={item.block} context={context} placement={{ listNumber: item.number, step: steps }} /></li>)}</List>);
    } else if (isCodeWindow(block) && index + 1 < blocks.length && isCodeWindow(blocks[index + 1]!)) {
      const group: DocsBlock[] = [];
      for (; index < blocks.length && isCodeWindow(blocks[index]!); index++) group.push(blocks[index]!);
      rendered.push(<DocsCodeTabs key={`tabs-${block.id}`} items={group.map(/** Label each sample for its tab. */ (item) => ({ id: item.id, label: docsCodeLabel(codeSource(item), item.props?.language) }))} revealBlockId={revealBlockId} renderPanel={/** Draw one sample with the shared tab strip when it is showing. */ (id, tabs) => <Block block={group.find(/** Find this panel's block. */ (item) => item.id === id)!} context={context} placement={{ codeHeader: tabs }} />} />);
    } else if (block.type === "table" && block.content && !Array.isArray(block.content) && renderAfterTable) {
      const after = renderAfterTable(block.id);
      rendered.push(
        <Fragment key={block.id}>
          <Block block={block} context={context} />
          {after !== null && after !== undefined && after !== false ? after : null}
        </Fragment>,
      );
      index++;
    } else {
      rendered.push(<Block key={block.id} block={block} context={context} />);
      index++;
    }
  }
  return <div className={`docs-blocks whitespace-pre-wrap ${styles.blocks}`}>{rendered}</div>;
}

/** Read-only rendering shared by published pages, previews, and revision history. */
export function DocsBlocks({ blocks, onBlockClick, selectedBlockId, idPrefix = "", revealBlockId, renderAfterTable }: { blocks: DocsBlock[]; onBlockClick?: (id: string) => void; selectedBlockId?: string | null; idPrefix?: string; revealBlockId?: string; renderAfterTable?: (blockId: string) => ReactNode }) {
  const ranks = headingRanks(blocks);
  return <BlockList blocks={blocks} context={{ onBlockClick, selectedBlockId, idPrefix, revealBlockId, headingRanks: ranks }} renderAfterTable={renderAfterTable} />;
}
