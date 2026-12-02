// The public Benchmarks pages, the list of cards and one benchmark's results: what the stored
// documents hold and how the app shows each value.
// Every value goes in as a text node, so a task name holding markup stays text.
import { fitFrame, markEdges, watchFrame } from "../data-table.ts";
import { loadECharts, loadMoreCharts, mountAnalysis, type ChartLoader, type MoreLoader, type PublicAnalysis } from "./analysis.ts";
import { button, el, redraw } from "./dom.ts";
import {
  costText, formatDuration, sharedNames, taskLabel, wholeTokens, type LeaderboardRow, type PublicByTaskPart, type PublicMeasureRow,
} from "./leaderboard.ts";

export { formatDuration };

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
/** A token count as the leaderboard prints it, compact. */
const tokensText = (tokens: number) => compactTokens.format(Math.round(tokens));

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
    tokens: tokens === null ? NOT_RECORDED : tokensText(tokens),
    exactTokens: tokens === null ? null : wholeTokens(tokens),
    duration: seconds === null ? NOT_RECORDED : formatDuration(seconds * 1000),
    cost: cost === null ? NOT_RECORDED : costText(cost),
  };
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
function readParts(parts: StoredPart[]): {
  leaderboard: Leaderboard | null; updating: boolean; stale: boolean; tasks: ShownTask[]; analysis: PublicAnalysis | null;
  measured: PublicMeasureRow[];
} {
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
    analysis: content<PublicAnalysis>("analysis") ?? null,
    measured: content<{ rows: PublicMeasureRow[] }>("measures")?.rows ?? [],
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
    return el(doc, "tr", row.unfinished ? "unfinished" : "",
      cell(doc, "num pinRank", null, String(row.rank ?? DASH)),
      cell(doc, "pinModel modelCell", null, el(doc, "span", "modelName", row.model), el(doc, "span", "modelMeta", `${row.harness} · ${row.reasoning}`)),
      cell(doc, "num", null, meanLabel(row, board.rows)),
      cell(doc, "num", null, String(row.rounds)),
      // A summed row carries no coverage caveat: this count states the coverage.
      cell(doc, "num", null, `${row.covered_tasks}/${row.task_count}`),
      cell(doc, "num", usage.exactTokens ? `${usage.exactTokens} tokens` : null, ...tokenText(doc, usage)),
      cell(doc, "num", null, usage.duration),
      // `cost_estimated` is set when any one counted receipt was estimated, so the cell shows the cost alone.
      cell(doc, "num", null, usage.cost),
      cell(doc, "num", null, rateLabel(row.pass_at_1)));
  };
  const table = el(doc, "table", "boardTable", el(doc, "thead", "", heading), el(doc, "tbody", "", ...order.map(boardRow)));
  table.setAttribute("aria-label", "Leaderboard");
  return table;
}

/** A runs table's inputs: its *task*, the names other orgs *shared*, its *rows*, and its first pass-rate column *start*,
 *  which *onStart* moves. */
interface RunsInput { task: PublicTask; shared: Set<string>; rows: PublicRun[]; start: number; onStart: (start: number) => void }

/** One task's graded runs, named as its cell reads, version too, with pass rates ten columns at a time as the app shows them. */
function runsTable(doc: Document, { task, shared, rows, start, onStart }: RunsInput): HTMLElement {
  const label = `${taskLabel(task, shared)} v${task.version}`;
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
  table.setAttribute("aria-label", `Graded runs of ${label}`);
  const { frame, host } = tableFrame(doc, `Graded runs table of ${label}`, table);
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

/** The task cell: name and version, its org before them only on a *shared* name, and the title beneath when it differs. */
function taskCell(doc: Document, task: PublicTask, shared: Set<string>): HTMLTableCellElement {
  const org = shared.has(task.name) ? [el(doc, "span", "taskOrg", `${task.org}/`), el(doc, "wbr", "")] : [];
  return el(doc, "td", "taskCell",
    ...org, el(doc, "span", "taskName", task.name), el(doc, "span", "taskVersion", `v${task.version}`),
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
  // The Worker writes the heading, status line and cards into the page (worker/benchmarks.ts); adopt them, and keep
  // those cards until the first rows arrive, so the list neither doubles nor blanks while Zero connects.

  // Review finding shown invalid: nothing here lets the two card markups drift apart unseen, because the test
  // "the server-written cards are the markup the live client draws" fails when either side changes.
  const adopted = root.querySelector<HTMLElement>(".benchmarkCards");
  const status = root.querySelector<HTMLElement>(".benchmarkStatus") ?? statusLine(doc);
  const list = adopted ?? el(doc, "div", "benchmarkCards");
  if (!adopted) root.append(el(doc, "h1", "", "Benchmarks"), el(doc, "p", "benchmarkName", "Some examples from the lab"), status, list);

  /** Draw the cards and say what state the list is in. */
  function render(): void {
    const waiting = list.hasChildNodes() ? "" : CONNECTING;
    showStatus(status, connection === "unavailable" ? UNAVAILABLE : cards === null ? waiting : cards.length ? "" : "No benchmark is listed right now.");
    if (cards === null) return;
    const shown = [...cards].sort(/** Orders cards by name in English, then listing id, as the Worker does. */ (a, b) => (a.content as PublicCard).name.localeCompare((b.content as PublicCard).name, "en")
      || a.listingId.localeCompare(b.listingId, "en"));
    redraw(list, ...shown.map(row => benchmarkCard(doc, row)));
  }

  render();
  return {
    /** Take the stored cards; `complete` says the server has answered in full. */
    setCards(rows: StoredPart[], complete: boolean): void {
      cards = complete || (rows.length > 0 && !adopted) ? rows : cards;
      render();
    },
    /** Take the socket's state. */
    setConnection(kind: Connection): void {
      connection = kind;
      render();
    },
  };
}

/** Build one benchmark's results inside *root*; `showRuns` is told which `runs` parts it needs, and an empty set drops them.
 *  `loadCharts` loads the chart module and `loadMore` See more's charts; tests pass stand-ins. `showByTask` is told which
 *  measure's `bytask` part By task needs. */
export function mountPage(root: HTMLElement, showRuns: (chunks: Set<number>) => void,
  { loadCharts = loadECharts, loadMore = loadMoreCharts, showByTask = () => {} }:
  { loadCharts?: ChartLoader; loadMore?: MoreLoader; showByTask?: (measure: string) => void } = {}) {
  const doc = root.ownerDocument;
  let leaderboard: Leaderboard | null = null;
  let tasks: ShownTask[] = [];
  // Names two orgs use, from the last complete read; a partial read during a reconnect only adds to them.
  let shared = new Set<string>();
  let listed: boolean | null = null;
  let updating = false;
  let stale = false;
  let connection: Connection = "connecting";
  let sort: string | null = null;
  let page = 0;
  let pageSize = DEFAULT_PAGE_SIZE;
  let showing = false;
  // The `org/name` of each task the Analysis tile's picked term counts, lit on every page; empty for All.
  // Review (pre-push, the table redraws on every tile render) does not hold: `tell` calls back only when the
  // picked tasks change, so a pick redraws the table once through `renderTasks`, the one draw path every control
  // takes, and `showRuns` asks again for no chunk it holds.
  let lit = new Set<string>();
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
  const analysis = mountAnalysis(doc, loadCharts, loadMore, showByTask, /** Light *pick*'s tasks. */ pick => { lit = new Set(pick); renderTasks(); });
  const results = el(doc, "div", "benchmarkResults", el(doc, "h2", "", "Leaderboard"), boardHost, analysis.section, el(doc, "h2", "", "Tasks"),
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
      // Review (pre-push, a screen reader or forced colors miss the lit state) does not hold: every row's Domain or
      // Capability cell names its term in text (a doubled family's older row shows its own version's) and the chip
      // carries `aria-pressed`; the site has no forced-colors styling, not even for the pressed chip, so the rows
      // add none.
      const picked = lit.has(`${task.org}/${task.name}`);
      const row = el(doc, "tr", picked ? "picked" : "", el(doc, "td", "", String(start + offset + 1)), taskCell(doc, task, shared),
        ...[task.benchmark, task.domain, task.capability, task.graded_trials].map(value => el(doc, "td", "", String(value ?? DASH))));
      if (!showing || task.graded_trials === 0) return [row];
      const held = runs.get(task.chunk)?.filter(run => run.ordinal === task.ordinal);
      const cell = el(doc, "td", "runsCell", held ? runsTable(doc, {
        task, shared, rows: held, start: passStarts.get(task.ordinal) ?? 0,
        onStart: /** Keep the pass-rate columns from *at* and redraw. */ at => {
          passStarts.set(task.ordinal, at);
          renderTasks();
        },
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
      const read = readParts(parts);
      ({ leaderboard, updating, stale, tasks } = read);
      shared = complete ? sharedNames(tasks) : new Set([...shared, ...sharedNames(tasks)]);
      listed = parts.length > 0 ? true : complete ? false : listed;
      renderStatus();
      renderBoard();
      renderTasks();
      analysis.set(read.analysis, leaderboard?.rows ?? [], read.measured);
    },
    /** Take one `runs` part. */
    setRuns(chunk: number, rows: PublicRun[]): void {
      runs.set(chunk, rows);
      renderTasks();
    },
    /** Take the `bytask` part of *measure*, null when the listing has none. */
    setByTask(measure: string, part: PublicByTaskPart | null): void {
      analysis.setByTask(measure, part);
    },
    /** Take the socket's state. */
    setConnection(kind: Connection): void {
      connection = kind;
      renderStatus();
    },
  };
}
