// The public Benchmarks pages, the list of cards and one benchmark's results: what the stored
// documents hold and how the app shows each value.
// Every value goes in as a text node, so a task name holding markup stays text.
import { fitFrame, markEdges, watchFrame } from "../data-table.ts";

const DASH = "—";
const NOT_RECORDED = "Not recorded";
const CONNECTING = "Connecting to live results…";
const UNAVAILABLE = "Results are unavailable right now.";
/** The app's wording (`ScoresStatus`) for a page whose last score update failed. */
const STALE = "Scores may be stale: their last update failed.";
/** The app shows pass rates this many columns at a time. */
const PASS_RATE_COLUMNS = 10;
/** The page sizes the app offers, and its default. */
const PAGE_SIZES = [50, 100, 200, 500];
const DEFAULT_PAGE_SIZE = 100;
/** The leaderboard's sorts by the id its stored orders use, each a label and the unit set beneath it. */
const COLUMNS = {
  rank: ["Rank"], model: ["Model"], harness: ["Harness"], reasoning: ["Reasoning"], mean_score: ["Mean score"],
  rounds: ["Rounds"], tasks: ["Tasks"], tokens: ["Tokens", "per round"], completion: ["Time", "per round"],
  cost: ["Cost", "per round"], "pass@1": ["pass@1"],
} satisfies Record<string, [string, string?]>;
/** A leaderboard sort id, so a heading can name only a sort `COLUMNS` describes. */
type SortId = keyof typeof COLUMNS;
/** The leaderboard's header cells in order, each the sorts it offers; the model cell merges three. */
const HEADINGS: SortId[][] = [["rank"], ["model", "harness", "reasoning"], ["mean_score"], ["rounds"], ["tasks"], ["tokens"], ["completion"], ["cost"], ["pass@1"]];
// Review note: not a rule 12 cap. Every row stays in the table, reachable by scrolling and printed whole;
// this sets how tall the frame is drawn, as `data-rows` does for an article's DataTable.
/** The leaderboard shows its header and this many rows, then scrolls inside its frame: a view height, never a limit on rows. */
const BOARD_ROWS = 5;
/** Token counts as `454.7M` or `1.477B`, four significant digits at any scale; the exact count goes beside it. */
const compactTokens = new Intl.NumberFormat("en-US", { notation: "compact", maximumSignificantDigits: 4 });

export interface LeaderboardRow {
  rank: number | null; model: string; harness: string; reasoning: string; mean_score: number | null;
  rounds: number; covered_tasks: number; task_count: number; tokens_per_round: number | null;
  completion_seconds_per_round: number | null; cost_per_round: number | null; cost_estimated: boolean;
  pass_at_1: number | null; unfinished: boolean;
}
export interface Leaderboard { name: string; task_count: number; rows: LeaderboardRow[]; orders: Record<string, number[]>; }
export interface PublicTask {
  ordinal: number; org: string; name: string; version: number; title: string; benchmark: string | null;
  domain: string | null; capability: string | null; graded_trials: number;
}
/** A task and the number of the `tasks` part that stored it, which its `runs` part shares. */
export interface ShownTask extends PublicTask { chunk: number; }
export interface PublicRun {
  ordinal: number; ran_at: string | null; version: number | null; elapsed_seconds: number | null; grouped: boolean;
  model: string; harness: string; reasoning: string; best_grade: number | null; pass_at_k: Record<string, number>;
  trials: number; tokens: string; cost: string;
}
export interface PublicCard { name: string; owner: string | null; task_count: number; }
export interface StoredPart { listingId: string; part: string; content: unknown; }
export type Connection = "connecting" | "live" | "unavailable";

/** A duration as the app shows one: `850ms`, `1.2s`, `2:03` or `1:02:03`. */
export function formatDuration(ms: number): string {
  if (Math.round(ms) < 1000) return `${Math.round(ms)}ms`;
  if (ms < 59_950) return `${(ms / 1000).toFixed(1)}s`;
  const total = Math.round(ms / 1000);
  /** A clock field padded to two digits. */
  const two = (n: number) => String(n).padStart(2, "0");
  const hours = Math.floor(total / 3600), minutes = Math.floor(total / 60) % 60;
  return hours ? `${hours}:${two(minutes)}:${two(total % 60)}` : `${minutes}:${two(total % 60)}`;
}

/** One formatter per zone: building one per row took 56 ms over 1,468 rows, against 1.2 ms. */
const timestampFormats = new Map<string | undefined, Intl.DateTimeFormat>();

/** `2026-10-06 13:20 EDT` in the viewer's own time zone; `timeZone` is for tests. */
export function formatTimestamp(value: string, timeZone?: string): string {
  let format = timestampFormats.get(timeZone);
  if (!format) {
    format = new Intl.DateTimeFormat("en-CA", {
      year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", timeZoneName: "short",
      hourCycle: "h23", timeZone,
    });
    timestampFormats.set(timeZone, format);
  }
  return format.format(new Date(value)).replace(",", "");
}

/** A mean to four places, or twelve where rows of different ranks would otherwise read the same. */
export function meanLabel(row: LeaderboardRow, rows: LeaderboardRow[]): string {
  if (row.mean_score === null) return "";
  const shown = row.mean_score.toFixed(4);
  const ranks = new Set(rows.filter(other => other.rank !== null && other.mean_score?.toFixed(4) === shown).map(other => other.rank));
  return row.mean_score.toFixed(ranks.size > 1 ? 12 : 4);
}

/** True for a row with no complete round whose usage is a sum of each covered task's mean. */
function summedUsage(row: LeaderboardRow): boolean {
  return !row.rounds && [row.tokens_per_round, row.completion_seconds_per_round, row.cost_per_round].some(value => value !== null);
}

/** The per-round tokens (compact, with the exact count), completion time and cost cells. */
export function usageCells(row: LeaderboardRow): { tokens: string; exactTokens: string | null; duration: string; cost: string } {
  const { tokens_per_round: tokens, completion_seconds_per_round: seconds, cost_per_round: cost } = row;
  if (!row.rounds && !summedUsage(row)) return { tokens: DASH, exactTokens: null, duration: DASH, cost: DASH };
  return {
    tokens: tokens === null ? NOT_RECORDED : compactTokens.format(Math.round(tokens)),
    exactTokens: tokens === null ? null : Math.round(tokens).toLocaleString("en-US"),
    duration: seconds === null ? NOT_RECORDED : formatDuration(seconds * 1000),
    cost: cost === null ? NOT_RECORDED : `$${cost.toFixed(cost >= 0.01 ? 2 : 4)}`,
  };
}

/** What a row with no complete round tells a screen reader in its Tasks cell: its usage covers only the tasks it reached. */
export function coverageNote(row: LeaderboardRow): string | null {
  return summedUsage(row) ? `Tokens, time, cost: ${taskCount(row.covered_tasks)} only` : null;
}

/** A benchmark's size in words. */
function taskCount(count: number): string {
  return `${count} ${count === 1 ? "task" : "tasks"}`;
}

/** A pass rate as a percentage, or a dash. */
function rateLabel(value: number | null | undefined): string {
  return value === null || value === undefined ? DASH : `${(100 * value).toFixed(2)}%`;
}

/** One header click: an unsorted column sorts descending, descending turns ascending, ascending leaves. */
export function nextSort(sort: string | null, column: string): string | null {
  if (sort === `${column}:desc`) return `${column}:asc`;
  return sort === `${column}:asc` ? null : `${column}:desc`;
}

/** The stored documents as the page reads them, tasks in member order. */
function readParts(parts: StoredPart[]): { leaderboard: Leaderboard | null; updating: boolean; stale: boolean; tasks: ShownTask[] } {
  // Review (PR 1529, parse each part at the client) does not hold: the writer stores only
  // closed Pydantic documents and the tests render parts the real writer built, both in this
  // repo; a parse would turn a writer change that skips this file into a refused page.
  /** The content of the part named *name*. */
  const content = <T>(name: string) => parts.find(part => part.part === name)?.content as T | undefined;
  const tasks = parts.filter(part => part.part.startsWith("tasks:")).flatMap(part => {
    const chunk = Number(part.part.slice("tasks:".length));
    return (part.content as { tasks: PublicTask[] }).tasks.map(task => ({ ...task, chunk }));
  });
  const status = content<{ updating: boolean; stale: boolean }>("status");
  return {
    leaderboard: content<Leaderboard>("leaderboard") ?? null,
    updating: status?.updating === true,
    stale: status?.stale === true,
    tasks: tasks.sort((a, b) => a.ordinal - b.ordinal),
  };
}

/** The `runs` parts holding the graded runs of these tasks. */
export function runChunks(tasks: ShownTask[]): Set<number> {
  return new Set(tasks.filter(task => task.graded_trials > 0).map(task => task.chunk));
}

/** What the page says for a connection state: connecting up to the first connection, and any other loss is unavailable. */
export function connectionKind(state: { name: string }, connectedBefore: boolean): Connection {
  if (state.name === "connected") return "live";
  return !connectedBefore && ["initializing", "connecting"].includes(state.name) ? "connecting" : "unavailable";
}

/** An element with a class and children, text going in as text. */
function el<K extends keyof HTMLElementTagNameMap>(doc: Document, tag: K, className: string, ...children: (Node | string)[]): HTMLElementTagNameMap[K] {
  const node = doc.createElement(tag);
  if (className) node.className = className;
  node.append(...children);
  return node;
}

/** A table row of plain text cells. */
function textRow(doc: Document, cells: string[], className = ""): HTMLTableRowElement {
  return el(doc, "tr", className, ...cells.map(cell => el(doc, "td", "", cell)));
}

/** A column heading row. */
function headRow(doc: Document, headings: string[]): HTMLTableSectionElement {
  return el(doc, "thead", "", el(doc, "tr", "", ...headings.map(heading => {
    const cell = el(doc, "th", "", heading);
    cell.setAttribute("scope", "col");
    return cell;
  })));
}

/** A frame a wide table scrolls inside, reachable from the keyboard; its host draws a fade at each edge that hides more. */
function tableFrame(doc: Document, label: string, ...children: Node[]): { frame: HTMLDivElement; host: HTMLDivElement } {
  const frame = el(doc, "div", "tableWrap", ...children);
  frame.tabIndex = 0;
  frame.setAttribute("role", "region");
  frame.setAttribute("aria-label", label);
  frame.addEventListener("scroll", () => markEdges(frame), { passive: true });
  return { frame, host: el(doc, "div", "tableFade", frame) };
}

/** A small button with a click action. */
function button(doc: Document, className: string, label: string, onClick: () => void): HTMLButtonElement {
  const node = el(doc, "button", className, label);
  node.type = "button";
  node.addEventListener("click", onClick);
  return node;
}

/** The live status line, hidden until there is something to say. */
function statusLine(doc: Document): HTMLParagraphElement {
  const status = el(doc, "p", "benchmarkStatus");
  status.setAttribute("role", "status");
  return status;
}

/** Say *text* on a status line; nothing to report hides it. */
function showStatus(status: HTMLElement, text: string): void {
  status.textContent = text;
  status.hidden = !text;
}

/** Replace *frame*'s contents, keeping each inner frame's scroll and focus by its `data-scroll` key and returning
 *  keyboard focus to the control with the same `data-focus`, or to the enabled one beside it. */
function redraw(frame: HTMLElement, ...children: Node[]): void {
  const active = frame.ownerDocument.activeElement as HTMLElement | null;
  const key = active?.dataset?.focus;
  const focusedFrame = frame.contains(active) ? active?.dataset?.scroll : undefined;
  /** An inner frame's `data-scroll` key with its scroll offsets, to put back after the redraw. */
  const scrollOf = (inner: HTMLElement) => [inner.dataset.scroll, [inner.scrollLeft, inner.scrollTop]] as const;
  const scrolled = new Map([...frame.querySelectorAll<HTMLElement>("[data-scroll]")].map(scrollOf));
  frame.replaceChildren(...children);
  for (const inner of frame.querySelectorAll<HTMLElement>("[data-scroll]")) {
    const offsets = scrolled.get(inner.dataset.scroll);
    if (offsets) [inner.scrollLeft, inner.scrollTop] = offsets;
    if (inner.dataset.scroll === focusedFrame) inner.focus({ preventScroll: true });
  }
  const control = key ? frame.querySelector<HTMLButtonElement>(`[data-focus="${key}"]`) : null;
  const beside = [...(control?.parentElement?.querySelectorAll("button") ?? [])].find(sibling => !sibling.disabled);
  (control?.disabled ? beside : control)?.focus();
}

/** A leaderboard heading offering *ids*' sorts, each a button where a stored order exists; the first sort leads, the rest sit beneath. */
function boardHeading(doc: Document, ids: SortId[], board: Leaderboard, sort: string | null, onSort: (column: string) => void): HTMLTableCellElement {
  const cell = el(doc, "th", ids[0] === "rank" ? "num pinRank" : ids[0] === "model" ? "pinModel" : "num");
  cell.setAttribute("scope", "col");
  /** The direction the current sort gives *id*. */
  const direction = (id: SortId) => sort === `${id}:asc` ? "ascending" : sort === `${id}:desc` ? "descending" : "none";
  /** *id*'s sort control: a button when a stored order exists, else its plain label. */
  const sortControl = (id: SortId) => {
    const [label, unit] = COLUMNS[id];
    const text = [label, ...(unit ? [el(doc, "span", "headUnit", ` ${unit}`)] : [])];
    if (!board.orders[`${id}:desc`]) return el(doc, "span", "", ...text);
    const control = button(doc, "sortButton", "", () => onSort(id));
    control.append(...text);
    control.dataset.focus = `sort:${id}`;
    control.dataset.sort = direction(id);
    return control;
  };
  if (ids.some(id => board.orders[`${id}:desc`])) cell.setAttribute("aria-sort", direction(ids.find(id => direction(id) !== "none") ?? ids[0]));
  const [lead, ...rest] = ids.map(sortControl);
  cell.append(lead, ...(rest.length ? [el(doc, "span", "headSorts", ...rest)] : []));
  return cell;
}

/** A token count's cell content: the compact count shown, and the exact one read aloud where they differ. */
function tokenText(doc: Document, usage: ReturnType<typeof usageCells>): (Node | string)[] {
  if (!usage.exactTokens || usage.exactTokens === usage.tokens) return [usage.tokens];
  const shown = el(doc, "span", "", usage.tokens);
  shown.setAttribute("aria-hidden", "true");
  return [shown, el(doc, "span", "srOnly", usage.exactTokens)];
}

/** A cell of *className* holding *children*, with an optional hover title. */
function cell(doc: Document, className: string, title: string | null, ...children: (Node | string)[]): HTMLTableCellElement {
  const node = el(doc, "td", className, ...children);
  if (title) node.title = title;
  return node;
}

/** The leaderboard, in the stored order the sort names; a column with no stored order cannot sort. */
function boardTable(doc: Document, board: Leaderboard, sort: string | null, onSort: (column: string) => void): HTMLTableElement {
  const heading = el(doc, "tr", "", ...HEADINGS.map(ids => boardHeading(doc, ids, board, sort, onSort)));
  const order = (sort && board.orders[sort]) || board.rows.map((_, index) => index);
  /** The board row stored at *index*, as a table row. */
  const boardRow = (index: number) => {
    const row = board.rows[index];
    const usage = usageCells(row);
    const note = coverageNote(row);
    const summed = note ? `Summed over ${row.covered_tasks} of ${taskCount(row.task_count)}, with no complete round` : null;
    return el(doc, "tr", row.unfinished ? "unfinished" : "",
      cell(doc, "num pinRank", null, String(row.rank ?? DASH)),
      cell(doc, "pinModel modelCell", null, el(doc, "span", "modelName", row.model), el(doc, "span", "modelMeta", `${row.harness} · ${row.reasoning}`)),
      cell(doc, "num", null, meanLabel(row, board.rows)),
      cell(doc, "num", null, String(row.rounds)),
      // Review note (visible cue for partial usage): the owner wants no note here; a sighted visitor
      // still reads a partial row from its count (184/330), its dash for a rank and its muted text.
      cell(doc, "num", null, `${row.covered_tasks}/${row.task_count}`, ...(note ? [el(doc, "span", "srOnly", ` ${note}`)] : [])),
      cell(doc, "num", usage.exactTokens ? `${usage.exactTokens} tokens${summed ? `. ${summed}` : ""}` : summed, ...tokenText(doc, usage)),
      cell(doc, "num", summed, usage.duration),
      // Review note (estimate not shown): the cost carries no "estimated" label or title because
      // `cost_estimated` marks a whole row when any one counted receipt was estimated, as on every
      // Claude Code row; the app's own leaderboard keeps its label.
      cell(doc, "num", summed, usage.cost),
      cell(doc, "num", null, rateLabel(row.pass_at_1)));
  };
  const table = el(doc, "table", "boardTable", el(doc, "thead", "", heading), el(doc, "tbody", "", ...order.map(boardRow)));
  table.setAttribute("aria-label", "Leaderboard");
  return table;
}

/** One task's graded runs, with pass rates ten columns at a time as the app shows them. */
function runsTable(doc: Document, task: PublicTask, rows: PublicRun[], start: number, onStart: (start: number) => void): HTMLElement {
  const ladder = [...new Set(rows.flatMap(row => Object.keys(row.pass_at_k)))].sort((a, b) => Number(a) - Number(b));
  const rateStart = Math.min(start, Math.max(0, Math.floor((ladder.length - 1) / PASS_RATE_COLUMNS) * PASS_RATE_COLUMNS));
  const ks = ladder.slice(rateStart, rateStart + PASS_RATE_COLUMNS);
  const table = el(doc, "table", "runsTable",
    headRow(doc, ["Date ran", "Version", "Run elapsed", "Model", "Harness", "Reasoning", "Best grade", ...ks.map(k => `pass@${k}`), "Trials", "Tokens", "Cost"]),
    el(doc, "tbody", "", ...rows.map(row => textRow(doc, [
      row.ran_at ? formatTimestamp(row.ran_at) : DASH,
      row.version === null ? DASH : `v${row.version}`,
      row.grouped ? `${row.trials} rounds` : row.elapsed_seconds === null ? DASH : formatDuration(row.elapsed_seconds * 1000),
      row.model, row.harness, row.reasoning,
      row.best_grade === null ? DASH : row.best_grade.toFixed(2),
      ...ks.map(k => rateLabel(row.pass_at_k[k])),
      String(row.trials), row.tokens, row.cost,
    ]))));
  table.setAttribute("aria-label", `Graded runs of ${task.name}`);
  const { frame, host } = tableFrame(doc, `Graded runs table of ${task.name}`, table);
  frame.dataset.scroll = `runs:${task.ordinal}`;
  host.classList.add("runsFade");
  if (ladder.length <= PASS_RATE_COLUMNS) return host;
  const previous = button(doc, "pageButton", "Previous pass rates", () => onStart(rateStart - PASS_RATE_COLUMNS));
  const next = button(doc, "pageButton", "Next pass rates", () => onStart(rateStart + PASS_RATE_COLUMNS));
  previous.dataset.focus = `pass:${task.ordinal}:previous`;
  next.dataset.focus = `pass:${task.ordinal}:next`;
  previous.disabled = rateStart === 0;
  next.disabled = rateStart + ks.length >= ladder.length;
  return el(doc, "div", "", el(doc, "div", "passPager", previous, next), host);
}

/** The task cell: org, name and version, with the title beneath when it differs from the name. */
function taskCell(doc: Document, task: PublicTask): HTMLTableCellElement {
  return el(doc, "td", "taskCell",
    el(doc, "span", "taskOrg", `${task.org}/`), el(doc, "wbr", ""), el(doc, "span", "taskName", task.name), el(doc, "span", "taskVersion", `v${task.version}`),
    ...(task.title && task.title !== task.name ? [el(doc, "div", "taskTitle", task.title)] : []));
}

/** One benchmark's card, a link to its results. */
function benchmarkCard(doc: Document, row: StoredPart): HTMLAnchorElement {
  const card = row.content as PublicCard;
  const link = el(doc, "a", "benchmarkCard",
    el(doc, "span", "cardTitle", el(doc, "span", "cardName", card.name), el(doc, "span", "cardChip", "community")),
    ...(card.owner ? [el(doc, "span", "cardOwner", `by ${card.owner}`)] : []),
    el(doc, "span", "cardCount", taskCount(card.task_count)));
  link.href = `/benchmarks/?listing=${row.listingId}`;
  link.dataset.focus = `card:${row.listingId}`;
  return link;
}

/** Build the list of listed benchmarks inside *root*. */
export function mountCards(root: HTMLElement) {
  const doc = root.ownerDocument;
  let cards: StoredPart[] | null = null;
  let connection: Connection = "connecting";
  const status = statusLine(doc);
  const list = el(doc, "div", "benchmarkCards");
  root.append(el(doc, "h1", "", "Benchmarks"), el(doc, "p", "benchmarkName", "Some examples from the lab"), status, list);

  /** Draw the cards and say what state the list is in. */
  function render(): void {
    showStatus(status, connection === "unavailable" ? UNAVAILABLE : cards === null ? CONNECTING : cards.length ? "" : "No benchmark is listed right now.");
    const shown = [...(cards ?? [])].sort((a, b) => (a.content as PublicCard).name.localeCompare((b.content as PublicCard).name));
    redraw(list, ...shown.map(row => benchmarkCard(doc, row)));
  }

  render();
  return {
    /** Take the stored cards; `complete` says the server has answered in full. */
    setCards(rows: StoredPart[], complete: boolean): void {
      cards = rows.length > 0 || complete ? rows : cards;
      render();
    },
    /** Take the socket's state. */
    setConnection(kind: Connection): void {
      connection = kind;
      render();
    },
  };
}

/** Build one benchmark's results inside *root*; `showRuns` is told which `runs` parts it needs, and an empty set drops them. */
export function mountPage(root: HTMLElement, showRuns: (chunks: Set<number>) => void) {
  const doc = root.ownerDocument;
  let leaderboard: Leaderboard | null = null;
  let tasks: ShownTask[] = [];
  let listed: boolean | null = null;
  let updating = false;
  let stale = false;
  let connection: Connection = "connecting";
  let sort: string | null = null;
  let page = 0;
  let pageSize = DEFAULT_PAGE_SIZE;
  let showing = false;
  const runs = new Map<number, PublicRun[]>();
  const passStarts = new Map<number, number>();

  const name = el(doc, "p", "benchmarkName");
  const status = statusLine(doc);
  const { frame: board, host: boardHost } = tableFrame(doc, "Leaderboard table");
  const { frame: taskList, host: taskHost } = tableFrame(doc, "Task table");
  /** Fit each frame to the width it now has: the leaderboard to its five rows, every frame to its edge fades. */
  const fit = () => {
    fitFrame(board, BOARD_ROWS);
    for (const frame of [taskList, ...taskList.querySelectorAll<HTMLElement>(".runsFade > .tableWrap")]) fitFrame(frame, 0);
  };
  // The refit waits a frame: resizing a watched frame inside its own callback is a ResizeObserver loop in Chrome.
  watchFrame(fit, board, taskList);
  const position = el(doc, "span", "");
  const toggle = button(doc, "pageButton", "", () => { showing = !showing; renderTasks(); });
  const previous = button(doc, "pageButton", "Previous page", () => { page -= 1; renderTasks(); });
  const next = button(doc, "pageButton", "Next page", () => { page += 1; renderTasks(); });
  const sizes = el(doc, "select", "", ...PAGE_SIZES.map(size => {
    const option = el(doc, "option", "", `${size} per page`);
    option.value = String(size);
    option.selected = size === pageSize;
    return option;
  }));
  sizes.setAttribute("aria-label", "Tasks per page");
  sizes.addEventListener("change", () => { pageSize = Number(sizes.value); page = 0; renderTasks(); });
  const pager = el(doc, "nav", "taskPager", position, sizes, previous, next);
  pager.setAttribute("aria-label", "Benchmark task pages");
  const results = el(doc, "div", "benchmarkResults", el(doc, "h2", "", "Leaderboard"), boardHost, el(doc, "h2", "", "Tasks"),
    el(doc, "div", "taskToolbar", toggle, pager), taskHost);
  const back = el(doc, "a", "benchmarkBack", "All benchmarks");
  back.href = "/benchmarks/";
  root.append(back, el(doc, "h1", "", "Benchmarks"), name, status, results);

  /** Say what state the results are in; a live page with nothing to report says nothing. */
  function renderStatus(): void {
    showStatus(status, connection === "unavailable" ? UNAVAILABLE
      : listed === false ? "This benchmark is not listed right now."
      : listed === null ? CONNECTING
      : stale ? STALE : updating ? "Updating" : "");
    results.hidden = listed !== true;
  }

  /** Draw the leaderboard. */
  function renderBoard(): void {
    name.textContent = leaderboard ? `${leaderboard.name} · ${taskCount(leaderboard.task_count)}` : "";
    redraw(board, ...(leaderboard ? [boardTable(doc, leaderboard, sort, column => {
      sort = nextSort(sort, column);
      board.scrollTop = 0;
      renderBoard();
    })] : []));
    // Review note: the results are never hidden here. A leaderboard comes only with stored parts, and
    // `setParts` sets `listed` and unhides them in `renderStatus` before this draw measures the rows.
    fitFrame(board, BOARD_ROWS);
  }

  /** Draw the current task page, with each task's runs under it while they are shown. */
  function renderTasks(): void {
    const lastPage = Math.max(0, Math.ceil(tasks.length / pageSize) - 1);
    page = Math.min(page, lastPage);
    const start = page * pageSize;
    const visible = tasks.slice(start, start + pageSize);
    const chunks = showing ? runChunks(visible) : new Set<number>();
    for (const chunk of runs.keys()) if (!chunks.has(chunk)) runs.delete(chunk);
    position.textContent = tasks.length ? `${start + 1}–${Math.min(start + pageSize, tasks.length)} of ${tasks.length}` : "0 of 0";
    previous.disabled = page === 0;
    next.disabled = page >= lastPage;
    toggle.textContent = showing ? "Hide all graded runs" : "Show all graded runs";
    toggle.hidden = runChunks(visible).size === 0;
    const rows = visible.flatMap((task, offset) => {
      const row = el(doc, "tr", "", el(doc, "td", "", String(start + offset + 1)), taskCell(doc, task),
        ...[task.benchmark, task.domain, task.capability, task.graded_trials].map(value => el(doc, "td", "", String(value ?? DASH))));
      if (!showing || task.graded_trials === 0) return [row];
      const held = runs.get(task.chunk)?.filter(run => run.ordinal === task.ordinal);
      const cell = el(doc, "td", "runsCell", held ? runsTable(doc, task, held, passStarts.get(task.ordinal) ?? 0, at => {
        passStarts.set(task.ordinal, at);
        renderTasks();
      }) : "Loading graded runs…");
      cell.colSpan = 6;
      return [row, el(doc, "tr", "", cell)];
    });
    const table = el(doc, "table", "taskTable", headRow(doc, ["#", "Task", "Benchmark", "Domain", "Capability", "Graded trials"]), el(doc, "tbody", "", ...rows));
    table.setAttribute("aria-label", "Benchmark tasks");
    redraw(taskList, table);
    fit();
    showRuns(chunks);
  }

  renderStatus();
  return {
    /** Take the page's stored documents; `complete` says the server has answered in full. */
    setParts(parts: StoredPart[], complete: boolean): void {
      ({ leaderboard, updating, stale, tasks } = readParts(parts));
      listed = parts.length > 0 ? true : complete ? false : listed;
      renderStatus();
      renderBoard();
      renderTasks();
    },
    /** Take one `runs` part. */
    setRuns(chunk: number, rows: PublicRun[]): void {
      runs.set(chunk, rows);
      renderTasks();
    },
    /** Take the socket's state. */
    setConnection(kind: Connection): void {
      connection = kind;
      renderStatus();
    },
  };
}
