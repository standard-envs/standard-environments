/** Structured inline text or link span stored inside a documentation block. */
export interface DocsInline {
  type: string;
  text?: string;
  href?: string;
  styles?: Record<string, string | boolean>;
  content?: DocsInline[];
}

/** Inline or structured cell stored inside a documentation table. */
export type DocsTableCell = DocsInline[] | { type?: string; content: DocsInline[]; props?: Record<string, unknown> };

/** Table geometry and cells stored inside a documentation table block. */
export interface DocsTableContent {
  type: string;
  columnWidths?: (number | null)[];
  headerRows?: number;
  headerCols?: number;
  rows: { cells: DocsTableCell[] }[];
}

/** One persisted BlockNote documentation block. */
export interface DocsBlock {
  id: string;
  type: string;
  props?: Record<string, unknown>;
  content?: DocsInline[] | DocsTableContent;
  children?: DocsBlock[];
}
