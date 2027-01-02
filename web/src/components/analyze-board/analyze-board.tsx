"use client";

import { hashKey, skipToken, useQuery, useQueryClient, type QueryClient } from "@tanstack/react-query";
import { useCallback, useEffect, useEffectEvent, useId, useLayoutEffect, useMemo, useRef, useState, useSyncExternalStore, type ReactNode } from "react";
import { flushSync } from "react-dom";
import { analyzeBoardKey, boardFromParts, boardSourceKey, documentParts, fetchAnalyzeBoard, fetchAnalyzeBoardStatus, hasTaskValues, isBuilt, isHeldForRun, isMarked, sharedStatus, viewerStats, withLater, type BoardRead, type BoardConfiguration, type BoardJudge, type BoardSource, type BoardStatus } from "@/data/analyze-board";
import { viewPartsDigest, wholePartsDigest } from "@/data/board-parts";
import { CustomBenchmarkRequestError } from "@/data/custom-benchmarks-client";
import { DatasetRequestError } from "@/data/dataset-client";
import { BarsRow } from "./board-bars";
import { CARDS, SECTORS, type Card } from "./board-cards";
import { boardRowId, buildModel, distinguish, EFFORTS, fmt, isFullRounds, modelShort, say, whatWhy, type Model } from "./board-model";
import { RankedBars } from "./board-sectors";
import { PALETTE, readTheme, type Theme } from "./board-theme";
import { ChartKey, chip, Figure, NoValue, OutsideLineup } from "./board-ui";
import { scopedChart, widened, type Built, type Fit, type View } from "./chart-primitives";
import { EChart, type ChartHub } from "./echart";
import { LaterLine, LaterValues } from "./later-values";
import { AnalyzeRoster, WorkflowTabs, type WorkflowView } from "./team-comparison-chrome";
import { TeamMemberBreakdown } from "./team-member-breakdown";
import { TeamRoleViability } from "./team-role-viability";
import { ChoiceCard, HeldChoices, useCardChoice, useHeldBoard } from "./card-choices";
import { afterCurrentQueryReads, liveSubject, useLiveSubjects } from "@/lib/live-events";
import { useLeaderboardRestEnabled } from "@/lib/zero-leaderboard-page";
import { useZeroAnalyzeGrant, useZeroBoardParts, useZeroBoardView, useZeroLaterParts, useZeroReadClient, type ZeroPublicAnswer } from "@/lib/zero-reads";
import { ZERO_PENDING } from "@/lib/zero-connection";
import { useReportFallback } from "@/lib/page-reads";
import { isQueryAccessRefused, isQueryScopeAccessRefused, scopeRefusal, useObserveQueryRefusals, useQueryScopeAccessRefused } from "@/lib/zero-revocation-gate";

/** Charts stay on light paper in both app themes. */
const PAPER = "paper rounded-xl p-5";

/** Below the desktop width the cards stack, and an open lineup pinned over them covers most of a phone. */
const BELOW_DESKTOP = "(max-width: 1279px)";

/** Follow the window across the desktop width. */
function watchDesktopWidth(changed: () => void) {
  const media = window.matchMedia?.(BELOW_DESKTOP);
  media?.addEventListener("change", changed);
  return /** Stop following the window. */ () => media?.removeEventListener("change", changed);
}

/** Whether the window is below the desktop width now. */
function belowDesktop() { return window.matchMedia?.(BELOW_DESKTOP).matches ?? false; }

/** Read only this viewer's saved choice; with none, or no storage, the window's width decides. */
function readCollapsedLineup(userId: string) {
  try { const saved = localStorage.getItem(`analyze-lineup-collapsed:${userId}`); return saved === null ? null : saved === "true"; } catch { return null; }
}

/** This viewer's lineup preference, shared by every Analyze board without changing its selection. */
function useCollapsedLineup(userId: string) {
  // Review finding (37e915d7d, storage state mismatches hydration) does not hold: useTheme starts
  // null on the server and first client render, so neither draws lineup markup; the cached-board
  // renderToString/hydrateRoot regression restores collapsed storage without recoverable errors.
  const narrow = useSyncExternalStore(watchDesktopWidth, belowDesktop, /** The server draws no lineup. */ () => false);
  const [saved, setSaved] = useState(() => ({ userId, collapsed: readCollapsedLineup(userId) }));
  if (saved.userId !== userId) setSaved({ userId, collapsed: readCollapsedLineup(userId) });
  const [jumped, setJumped] = useState(false);
  const collapsed = (jumped && narrow) || ((saved.userId === userId ? saved.collapsed : null) ?? narrow);
  /** Toggle locally even when the browser cannot retain the preference. */
  const toggle = () => {
    setJumped(false);
    setSaved({ userId, collapsed: !collapsed });
    try { localStorage.setItem(`analyze-lineup-collapsed:${userId}`, String(!collapsed)); } catch { /* The in-memory preference still applies. */ }
  };
  /** Close for a sector jump below the desktop width; nothing is saved, so the viewer's choice stands. */
  const closeForJump = () => setJumped(true);
  return [collapsed, toggle, narrow, closeForJump] as const;
}

/** A small (i) that shows what a chart's metric is and why it matters; none when there is no text. */
function Info({ m, infoKey, detail }: { m: Model; infoKey: string; detail?: string }) {
  const w = whatWhy(m, infoKey), tip = useId(), note = detail ? say(m, detail) : "";
  const [hovered, setHovered] = useState(false);
  const [focused, setFocused] = useState(false);
  const open = hovered || focused;
  const anchor = useRef<HTMLSpanElement>(null);
  useEffect(() => {
    if (!open) return;
    /** Dismiss until the next hover, focus or activation. */
    const dismiss = () => { setHovered(false); setFocused(false); };
    /** Escape also dismisses help opened by hovering while focus is elsewhere. */
    const escape = (event: KeyboardEvent) => { if (event.key === "Escape") dismiss(); };
    /** Handle touch presses even when the browser sends no click. */
    const outside = (event: MouseEvent) => { if (!anchor.current?.contains(event.target as Node)) dismiss(); };
    document.addEventListener("keydown", escape);
    document.addEventListener("pointerdown", outside, true);
    document.addEventListener("click", outside, true);
    return () => {
      document.removeEventListener("keydown", escape);
      document.removeEventListener("pointerdown", outside, true);
      document.removeEventListener("click", outside, true);
    };
  }, [open]);
  if (!w.what && !w.why && !note) return null;
  return <span ref={anchor} className="relative ml-1.5 inline-block align-middle max-sm:static"
    onMouseEnter={() => setHovered(true)} onMouseLeave={() => setHovered(false)}>
    <button type="button" aria-label={`About ${w.label}`} aria-describedby={tip}
      onFocus={() => setFocused(true)} onClick={() => setFocused(true)} onBlur={() => setFocused(false)}
      className="h-6 w-6 rounded-full border border-border text-[10px] leading-none text-muted">i</button>
    <span id={tip} hidden={!open} role="tooltip" className="absolute left-0 top-full z-20 w-80 rounded border border-border-soft bg-panel p-3 text-xs font-normal text-text shadow-lg max-sm:inset-x-0 max-sm:top-full max-sm:w-auto">
      {w.what ? <><b className="block">What it is</b><span className="mb-2 block text-muted">{w.what}</span></> : null}
      {w.why ? <><b className="block">Why it matters</b><span className={note ? "mb-2 block text-muted" : "block text-muted"}>{w.why}</span></> : null}
      {note ? <span className="block text-muted">{note}</span> : null}
    </span>
  </span>;
}

/** A long list a card names, opened from a one-line count so it never fills the card. */
function Listed({ summary, items }: { summary: string; items: readonly string[] }) {
  return <details className="text-xs text-muted"><summary className="cursor-pointer">{summary}</summary><p className="mt-1">{items.join(", ")}.</p></details>;
}

/** The props one card takes. */
interface CardProps {
  card: Card; v: View; judge: BoardJudge | null; hub: ChartHub; toggle: (key: string) => void; tau: string; setTau: (t: string) => void;
  /** The card has no neighbour in its row, so it takes the whole row. */
  alone?: boolean;
}

/** One card, whose controls the page keeps for it while the same board comes back. */
function BoardCard(props: CardProps) {
  return <ChoiceCard id={props.card.id}><CardBody {...props} /></ChoiceCard>;
}

/** One card's title, controls, and its chart or table. */
function CardBody({ card, v: board, judge, hub, toggle, tau, setTau, alone = false }: CardProps) {
  const [pressed, setScope] = useCardChoice<string | null>("scope", null);
  // A chart follows the lineup until the viewer presses All or Lineup on it; an empty or full lineup draws every run group.
  const scope = pressed ?? (board.lineup.length && board.lineup.length < board.m.ids.length ? "lineup" : "all");
  // A card that draws only the lineup draws every run group as its lineup under All.
  // Review finding (headless review, All on a pairwise card draws every pair past the lineup's limit)
  // does not hold: production's largest board compares 14 run groups (91 pairs, 2026-11-01), and this
  // repo caps nothing without a measured problem.
  const v = useMemo<View>(() => {
    if (card.scope && scope === "lineup") return { ...board, showAll: () => setScope("all") };
    return card.widens ? widened(board) : board;
  }, [card, scope, board, setScope]);
  const [chosen, setChosen] = useCardChoice<string | null>("metric", null);
  const [view, setView] = useCardChoice<"chart" | "table">("view", "chart");
  const tabled = !!card.table && (!card.views || view === "table");
  const list = useMemo(() => card.list?.(v, judge, scope) ?? [], [card, v, judge, scope]);
  const flat = useMemo(() => card.flat?.(v, scope) ?? [], [card, v, scope]);
  const thin = card.thin?.(v) ?? [];
  // Review finding (PR 4034, clear a kept measure the card stops offering) does not hold: ADR-0052 keeps it while away, so a
  // same-board refresh that offers it again shows it again; the fallback writes nothing, and only a measure chip replaces it.
  const metric = chosen && list.includes(chosen) ? chosen : list[0] ?? card.info ?? "";
  const showMetrics = list.length > 1 || (card.showSingleMetric && list.length === 1);
  const state = useMemo(() => ({ scope, metric, tau }), [scope, metric, tau]);
  const detail = card.detail?.(v, metric, tau);
  /** The note naming measures left out because the run groups drawn do not differ on them once rounded, with their value. */
  const flatNote = flat.length ? <Listed summary={say(v.m, `${flat.length} measure${flat.length === 1 ? "" : "s"} not offered: no difference between the run groups drawn, once rounded`)}
    items={flat.map(([k, value]) => `${whatWhy(v.m, k).label} (${value})`)} /> : null;
  /** The note naming measures no run group covers half of its scored tasks with, each with its best count. */
  const thinNote = thin.length ? <Listed summary={`${thin.length} measure${thin.length === 1 ? "" : "s"} not offered: recorded on under half of the tasks`}
    items={thin.map(([k, count]) => `${whatWhy(v.m, k).label} (${count})`)} /> : null;
  const built = useMemo(() => {
    if (tabled || !card.build || (card.list && !list.length)) return;
    return scopedChart(v, card.build(v, state, judge), () => card.build!(card.widens ? widened(board) : board, { ...state, scope: "all" }, judge));
  }, [card, board, v, judge, state, tabled, list.length]);
  /** Fit the selected rows, checking the same measure under All if they have no bars. */
  const buildUpright = useCallback((fit: Fit) => scopedChart(v, card.upright!(v, state, fit),
    () => card.upright!(board, { ...state, scope: "all" }, fit)), [card, board, v, state]);
  /** The card's classes: a wide card, or one with no neighbour, spans the row whether or not it draws a chart. */
  const frame = `${PAPER} min-w-0 space-y-2 ${card.wide || alone ? "xl:col-span-2" : ""}`;
  const scopeSwitch = card.scope ? <div role="group" aria-label="Rows shown" className="flex gap-1">{["all", "lineup"].map((s) =>
    <button key={s} type="button" aria-pressed={scope === s} className={chip(scope === s)} onClick={() => setScope(s)}>{s === "all" ? "All" : "Lineup"}</button>)}</div> : null;
  if (card.later && !v.m.hasValues) return <article data-theme="light" className={frame}><h3 className="font-medium">{say(v.m, card.title)}</h3><LaterLine name={card.later} /></article>;
  // The card can offer none of its measures for the rows it draws, so it keeps its title and says why instead of drawing, with the
  // switch where All would offer one.
  if (card.list && !list.length) return <article data-theme="light" className={frame}>
    <div className="flex flex-wrap items-start justify-between gap-2"><h3 className="font-medium">{say(v.m, card.title)}</h3>
      {card.list(card.widens ? widened(board) : board, judge).length ? scopeSwitch : null}</div>{flatNote}{thinNote}</article>;
  // Review finding (`draw` is a new closure each render) does not hold: EChart gets the props it got inline, lambdas included.
  /** A built chart, or the figure in its place, with its key and notes under it. Chart cards draw theirs through it, and `table` cards are handed it. */
  const draw = (b: Built) => b.outside && !v.lineup.length ? <OutsideLineup v={v} /> : <>
    {b.figure ? <Figure v={v} of={b.figure} label={say(v.m, card.title)} onPick={toggle} />
      : <div className={b.fit ? "mx-auto max-w-full" : undefined} style={b.fit ? { width: b.fit.bars } : undefined}>
        <EChart built={b} hub={hub} label={say(v.m, card.title)} onPick={toggle} labelOf={(key) => v.m.label[key]}
          configOf={(name, seriesId, cfg) => (cfg && v.m.cfg[cfg] ? cfg : name ? v.m.byLabel[name] ?? null : seriesId && v.m.cfg[seriesId] ? seriesId : null)} />
      </div>}
    {b.outside ? <OutsideLineup v={v} /> : null}
    {b.key?.length ? <ChartKey items={b.key.map((k) => ({ ...k, text: say(v.m, k.text) }))} /> : null}
    {b.skipped?.length ? <p className="text-xs text-muted">Not drawn: {b.skipped.map((r) => `${v.m.label[r.config]} (${r.why})`).join(", ")}.</p> : null}
    <NoValue v={v} ids={b.missing ?? []} thin={b.thin} />
    {b.note ? <p className="text-xs text-muted">{say(v.m, b.note)}</p> : null}
    {b.listed ? <Listed summary={say(v.m, b.listed.summary)} items={b.listed.items} /> : null}
  </>;
  /** The card's body, first that applies: its table while shown, its bars with their sector chips, its upright bar row, its own
      chart, then the chart it built. */
  const body = () => {
    if (tabled) return card.table!(v, state, judge, draw);
    if (card.sectored) return <RankedBars v={v} scope={scope} metric={metric} build={buildUpright} draw={draw} />;
    if (card.upright) return <BarsRow build={buildUpright} draw={draw} />;
    if (card.chart) return card.chart(v, state, judge, draw);
    return built ? draw(built) : null;
  };
  return <article data-theme="light" className={frame}>
    {/* On a phone the (i) box spans this header, since a box hung from the (i) ends off the screen. */}
    <div className="flex flex-wrap items-start justify-between gap-2 max-sm:relative">
      {/* A card's own (i) explains the chart; one with none explains the measure it shows. */}
      <div className="min-w-0"><h3 className="font-medium">{say(v.m, card.title)}<Info m={v.m} infoKey={card.info ?? metric} detail={detail} /></h3></div>
      <div className="flex gap-2">
        {card.views ? <div role="group" aria-label="View" className="flex gap-1">{(["chart", "table"] as const).map((s) =>
          <button key={s} type="button" aria-pressed={view === s} className={chip(view === s)} onClick={() => setView(s)}>{s === "chart" ? "Chart" : "Table"}</button>)}</div> : null}
        {scopeSwitch}
      </div>
    </div>
    {showMetrics || card.taus ? <div className="flex flex-wrap gap-1.5">
      {showMetrics ? <MetricChips v={v} list={list} metric={metric} choose={setChosen} /> : null}
      {card.taus ? <div role="group" aria-label="Pass line" className="flex items-center gap-1"><span className="text-xs text-muted">Line</span>{v.m.d.stats.pass_taus.map((t) =>
        <button key={t} type="button" aria-pressed={String(t) === tau} className={chip(String(t) === tau)} onClick={() => setTau(String(t))}>{t}</button>)}</div> : null}
    </div> : null}
    {body()}
    {flatNote}
    {thinNote}
  </article>;
}


/** A card's measure picker: one chip per measure the card offers. */
export function MetricChips({ v, list, metric, choose }: { v: View; list: string[]; metric: string; choose: (k: string) => void }) {
  return <div role="group" aria-label="Metric" className="flex flex-wrap gap-1">{list.map((k) =>
    <button key={k} type="button" aria-pressed={metric === k} title={whatWhy(v.m, k).why} className={chip(metric === k)} onClick={() => choose(k)}>{whatWhy(v.m, k).label}</button>)}</div>;
}

/** Whether the half-width card at *i* has no neighbour in its two-column row: the cards before it since the
    last wide one fill whole rows, and the next card is wide or there is none. */
export function alone(cards: readonly Card[], i: number): boolean {
  if (cards[i].wide) return false;
  let since = 0;
  for (let j = i - 1; j >= 0 && !cards[j].wide; j -= 1) since += 1;
  return since % 2 === 0 && (i + 1 >= cards.length || !!cards[i + 1].wide);
}

/** A failed read's HTTP status from either source's client, or null for any other error. */
const failedStatus = (error: unknown) => (error instanceof CustomBenchmarkRequestError || error instanceof DatasetRequestError ? error.status : null);
/** A refusal (signed out, access lost, board gone) rather than a failure a later read may clear. */
export const refusal = (error: unknown) => [401, 403, 404].includes(failedStatus(error) ?? 0);

/** The key every read of one board starts with. */
const boardKey = (userId: string, source: BoardSource) => [...analyzeBoardKey(userId, source.id), ...boardSourceKey(source)];
/** Return true when *candidate* belongs to *board*'s status or REST query prefix (excluding auxiliary keys). */
const matchesBoardKey = (board: readonly unknown[], candidate: readonly unknown[], isStatus: boolean) =>
  candidate.slice(0, board.length).every(/** Match board prefix segment. */ (part, i) => part === board[i]) &&
  candidate[board.length] !== "new-trials" &&
  candidate.includes("status") === isStatus;
/** Match *board*'s status and REST reads only, excluding auxiliary queries like new-trials. */
const boardReads = (board: readonly unknown[]) => /** Whether *candidate* reads *board*. */ (candidate: readonly unknown[]) =>
  matchesBoardKey(board, candidate, true) || matchesBoardKey(board, candidate, false);
/** Keep the same board's previous read drawn while a newer one arrives, unless it or its scope was refused. */
const keepSameBoard = (queryClient: QueryClient, board: readonly unknown[], isStatus: boolean) => <T,>(
  previous: T | undefined,
  query?: {
    readonly queryKey: readonly unknown[];
    readonly state: { readonly status: string; readonly error: unknown; readonly dataUpdateCount: number };
  },
) =>
  query &&
  matchesBoardKey(board, query.queryKey, isStatus) &&
  !isQueryAccessRefused(query) &&
  !isQueryScopeAccessRefused(queryClient, {
    predicate: /** Match cached queries for this board read type. */ (candidate) =>
      matchesBoardKey(board, candidate, isStatus),
  })
    ? previous
    : undefined;
/** Retry a board read once on a server error; a refusal (no board stored yet, no access) reads the same again. */
const boardRetry = (count: number, error: Error) => (failedStatus(error) ?? 500) >= 500 && count < 1;
/** *read*, an enabled read of *board* asked again, answered with the board's last refusal until it answers itself. */
function holdRefusal<R extends { isPending: boolean }>(queryClient: QueryClient, board: readonly unknown[], read: R, enabled: boolean): R {
  // A read asked again holds no data, so it is pending with no error and would draw Loading instead.
  const held = enabled && read.isPending ? scopeRefusal(queryClient, { predicate: boardReads(board) }) : undefined;
  return held instanceof Error ? { ...read, error: held, isError: true, isPending: false, status: "error" } : read;
}

/** Build the status query key for one board snapshot. */
const boardStatusKey = (board: readonly unknown[], revision?: number | string, scores?: { scores_updating?: boolean; scores_stale?: boolean }) =>
  [...board, revision ?? null, "status", scores?.scores_updating ?? null, scores?.scores_stale ?? null] as const;

/** Whether a shared read's answer is a withdrawal of the row it showed. */
const isWithdrawal = (answer: ZeroPublicAnswer<object>): answer is { zeroReadRevokedAt: number } => typeof answer === "object" && "zeroReadRevokedAt" in answer;
/** Whether a shared read's answer is its row, not a withdrawal, a wait or REST's turn. */
const isRow = <Row extends object,>(answer: ZeroPublicAnswer<Row>): answer is Row => typeof answer === "object" && !isWithdrawal(answer);
/** The part of the status key one shared read's answer sets, so each new answer asks the API once. */
const observed = (answer: ZeroPublicAnswer<object>) => (answer === undefined || answer === ZERO_PENDING ? answer ?? null
  : isWithdrawal(answer) ? `withdrawn:${answer.zeroReadRevokedAt}` : "waiting" in answer ? `waiting:${answer.waiting}` : "row");

/** *read* with the status read's ids, time, flags and this viewer's own stats, once there is one. */
const withStatus = (read: BoardRead | undefined, ids: BoardStatus | undefined) => (read && ids
  ? { ...read, ...ids, board: { ...read.board, stats: { ...read.board.stats, ...viewerStats(ids) } } } : read);

/** One board's status read; Analyze reads it before drawing a model setup's board, under the board's own key. */
export function useAnalyzeBoardStatus(source: BoardSource, userId: string, revision?: number | string, scores?: { scores_updating?: boolean; scores_stale?: boolean }, enabled = true, splitPage = false) {
  const queryClient = useQueryClient();
  useObserveQueryRefusals();
  const board = boardKey(userId, source);
  // Both custom benchmark and dataset selections read their public or authorized grant from Zero (ADR-0061, ADR-0125).
  const shared = useZeroAnalyzeGrant(source, enabled);
  const granted = isRow(shared.grant) ? shared.grant : undefined;
  const stored = useMemo(() => granted && sharedStatus(granted.status), [granted]);
  const grant = stored && granted;
  const withdrawn = Boolean(shared.withdrawn) || isWithdrawal(shared.grant);
  // One source answers: the grant, an outcome still waiting, the replica before its deadline, or the API.
  const answering = grant ? "grant" : isRow(shared.state) && shared.state.waiting ? "waiting"
    : shared.grant === ZERO_PENDING || shared.state === ZERO_PENDING ? "zero" : "rest";
  const rest = answering === "rest";
  const served = !!grant || answering === "waiting";
  // Each time the replica starts answering, the API's reads of this board take a new count shared by every view of it,
  // so a return to the API asks anew, and its first answer hides what the page kept until it arrives.
  const [answeredByReplica, setAnsweredByReplica] = useState(false);
  if (served && !answeredByReplica) setAnsweredByReplica(true);
  const scope = hashKey(board);
  // The count is never fetched or collected, so no refetch of every query and no expiry takes it back to zero.
  const epoch = useQuery({ queryKey: ["analyze-board-replica", scope], queryFn: skipToken, initialData: 0, gcTime: Infinity }).data;
  useEffect(() => {
    if (served) queryClient.setQueryData<number>(["analyze-board-replica", scope], /** One more count. */ (count) => (count ?? 0) + 1);
  }, [served, queryClient, scope]);
  const key = [...boardStatusKey(board, revision, scores), grant ? "grant" : observed(shared.grant), observed(shared.state), epoch];
  const asks = enabled && rest;
  // A report filed, projected or deleted moves no part, yet the viewer's invented-claim rate reads it; while a
  // grant or waiting outcome holds the read off, the report's own ask rebuilds the shared rate instead.
  const subject = liveSubject.benchmarkAnalyses(source.id);
  useLiveSubjects([subject], key);
  // A split page can arrive before the first ready frame, which would ask for status twice.
  const readStatus = useLeaderboardRestEnabled({ key: hashKey(key), subject, scope,
    enabled: asks, eligible: splitPage, hasRow: false });
  const keep = keepSameBoard(queryClient, board, true);
  // The status is read again when the replica shows a part or the mark change, or the page's rows show a new
  // build, never on a timer; the board comes from the replica, or from REST again when its calculation time moves.
  const read = holdRefusal(queryClient, board, useQuery({
    queryKey: key,
    queryFn: ({ signal }) => fetchAnalyzeBoardStatus(source, signal),
    // A pending answer, any answer after a withdrawal, or one from an earlier count is never drawn in place of the next one.
    placeholderData: (previous, query) => (withdrawn || (previous && "kind" in previous) || query?.queryKey.at(-1) !== epoch
      ? undefined : keep(previous, query)),
    retry: boardRetry,
    enabled: readStatus,
  }), asks);
  // Only the answering source's data, error and refetch count, so no API answer shows or is asked for beside another.
  const pending = answering === "waiting" || (rest && !!read.data && "kind" in read.data);
  // Only a shown key the API answers is active, so an ask outlived by its board, or made while the replica answers, reads nothing.
  // Review finding (an ask made while the first read waits for the stream is dropped) shown invalid: only a key with no answer
  // waits, and a query with no answer always reads once enabled, so that read begins after the ask.
  const shown = { queryKey: key, exact: true, type: "active" } as const;
  return {
    data: grant ? stored : rest && read.data && !("kind" in read.data) ? read.data : undefined,
    error: rest ? read.error : null,
    isPending: answering === "zero" || (rest && !pending && read.isPending),
    isRefetchError: rest && read.isRefetchError,
    isFetching: rest && read.isFetching,
    /** Read the status again, after any read begun before this ask: joining that one would lose the build the ask is for. */
    refetch: () => afterCurrentQueryReads(queryClient, shown, /** Asks that waited together share one read. */ () =>
      queryClient.refetchQueries(shown, { cancelRefetch: false })),
    queryKey: key,
    // The answer is owed and being prepared; the replica's own outcome says so when it is `served`.
    pending, served,
    grant, epoch,
    // A grant just taken away with no live replacement or rebuild waiting, or the API's first answer after the replica answered:
    // nothing kept is drawn until it arrives. The database leaves a waiting outcome only where no reader lost access (ADR-0061, ADR-0125).
    masked: (withdrawn && answering !== "grant" && answering !== "waiting" && (answering === "zero" || read.isPending || read.isPlaceholderData)) || (answeredByReplica && rest && read.isPending),
  };
}

/** When the stored board beside a rows page was calculated, in ms, and whether the rows' scores are updating. Rows that do not name
    one (none is stored, or an older API) give when they were stored, or read if scored live. */
type RowsBuild = { at: number; named: boolean; updating: boolean };
// Review finding (rows with no build time ask at every re-read) shown invalid (STA-1034): nothing else tells such rows of a
// build, and they are read again on an event, a reconnect or the window's focus, never on a timer.
/** The build *read*'s rows name, once there are any. */
export function rowsBuild(read: { data?: { computed_at?: string | null; board_computed_at?: string | null; scores_updating?: boolean }; dataUpdatedAt: number }): RowsBuild | undefined {
  if (!read.data) return undefined;
  const named = read.data.board_computed_at, at = named ?? read.data.computed_at;
  return { at: at ? Date.parse(at) : read.dataUpdatedAt, named: !!named, updating: !!read.data.scores_updating };
}

/** Whether a board read was refused as not found: no board stored yet, or not this viewer's to read. */
export const boardNotFound = (error: unknown) => failedStatus(error) === 404;

/** The Analyze board for a custom leaderboard group, a public dataset or a saved model setup: its statistics are stored when scores change,
    or once at a run's end, so the page only sorts and draws its lineup, the `actions` controls and the shown page's `scores` flags. */
export function AnalyzeBoard({ source, revision, scores, rows, splitPage, userId, selected, select, standing = () => selected, limit, rowIdOf = boardRowId, actions, attention }: {
  source: BoardSource; revision?: number | string; scores?: { scores_updating?: boolean; scores_stale?: boolean }; splitPage?: boolean; userId: string;
  /** The build this board's own rows came from, where `revision` does not already move with it. */
  rows?: RowsBuild;
  selected: readonly string[]; select: (ids: string[]) => void; limit: number;
  /** The selection as it stands now: a click's `select` changes it before the page hands `selected` back. */
  standing?: () => readonly string[];
  /** The selection id a row carries in the page's URL; the board's own unless the page names rows another way. */
  rowIdOf?: (c: BoardConfiguration) => string;
  actions?: (lineup: BoardConfiguration[], computedAt: string) => ReactNode;
  /** What the page shows over the lineup, drawn from the board this read holds. */
  attention?: (model: Model, computedAt: string) => ReactNode;
}) {
  const queryClient = useQueryClient();
  const board = boardKey(userId, source);
  const sameBoard = keepSameBoard(queryClient, board, false);
  const status = useAnalyzeBoardStatus(source, userId, revision, scores, true, splitPage);
  const statusKey = status.queryKey;
  const ids = status.data;
  const replica = useZeroReadClient();
  // A grant carries both boards' parts, so the viewer's own board keys are not read beside it.
  const grant = status.grant;
  const ownParts = useZeroBoardView(ids?.board_id, !grant);
  const ownJudgeParts = useZeroBoardParts(ids?.judge_board_id ?? undefined, !grant);
  const delivered = grant ? grant.parts : ownParts;
  const judgeParts = grant ? (ids?.judge_board_id ? grant.judgeParts : undefined) : ownJudgeParts;
  // Whether a rebuild shows without a reload: a stored grant read over REST is written after its rebuild's event.
  // Review finding (false for a dataset whose rows are hidden) shown invalid: with no rows the page draws no dataset board.
  // Review finding (a board given neither `rows` nor a moving `revision` never refreshes) shown invalid: both mounts pass one.
  const refreshes = (!source.shared && !status.pending) || status.served || (!!replica && !!ids?.replicated);
  const assembled = useMemo(() => (ids && Array.isArray(delivered) && (!ids.judge_board_id || Array.isArray(judgeParts))
    ? boardFromParts(ids, delivered, Array.isArray(judgeParts) ? judgeParts : null) : undefined), [ids, delivered, judgeParts]);
  // A drawn board stays on screen until a newer read of it arrives: a rebuild marks it building and
  // moves its parts, which would otherwise swap every card for a placeholder and reset the scroll.
  const [kept, setKept] = useState<{ key: string; read: BoardRead; first: BoardRead }>();
  const keptKey = JSON.stringify(boardKey(userId, source));
  const digest = Array.isArray(delivered) ? documentParts(delivered).map((p) => `${p.part}=${p.digest}`).sort().join("|") : undefined;
  // A rebuild that lands before the replica's first delivery moves no digest, yet the status is stale.
  const landed = !!ids?.building && Array.isArray(delivered) && isBuilt(delivered);
  const partsReady = Array.isArray(delivered) && (!ids?.judge_board_id || Array.isArray(judgeParts));
  const pairedParts = Array.isArray(judgeParts) ? judgeParts : null;
  // Modern boards match on `v1:`; legacy whole boards hash all document parts on `w1:` synchronously.
  const liveDigest = partsReady ? (viewPartsDigest(delivered, pairedParts) ?? wholePartsDigest(delivered, pairedParts)) : undefined;
  const partsBoard = `${keptKey}:${ids?.board_id}`;
  const [lastMatched, setLastMatched] = useState<{ board: string; digest: string }>();
  const matchedDigest = !grant && lastMatched?.board === partsBoard ? lastMatched.digest : undefined;
  if (!grant && ids?.parts_digest && liveDigest && liveDigest === ids.parts_digest && matchedDigest !== liveDigest) {
    setLastMatched({ board: partsBoard, digest: liveDigest });
  }
  const matchedStatus = !!ids?.parts_digest && !!liveDigest && liveDigest === ids.parts_digest;
  // Parts Zero delivers before the status refetch answers are ahead of status, not stale.
  const partsAhead = !!ids?.parts_digest && !!liveDigest && matchedDigest === ids.parts_digest && liveDigest !== matchedDigest;
  // Under a build they do not match, REST gives the figures until delivered parts match `ids.parts_digest`.
  const outrun = !grant && !!ids?.parts_digest && !!liveDigest && !matchedStatus && !partsAhead;
  useReportFallback("analyzeBoards.view", outrun ? "mismatch" : undefined);
  const parts = outrun ? undefined : delivered;
  const live = outrun ? undefined : assembled;
  // A board opened from its first view reads the rest once a card asks, or at once where this board's values are already drawn.
  const [asked, setAsked] = useState<string>();
  const ask = useCallback(/** Read this board's later parts from now on. */ () => setAsked(keptKey), [keptKey]);
  const firstView = live?.board.first_view;
  const holding = !!firstView && kept?.key === keptKey && hasTaskValues(kept.read.board);
  if (holding && asked !== keptKey) setAsked(keptKey);
  const wanted = !!firstView && (holding || asked === keptKey);
  const later = useZeroLaterParts(source, ids?.board_id, grant ? (grant.channel ?? "public") : false, firstView?.later, wanted, firstView?.team_later);
  const full = useMemo(() => {
    if (!live || !firstView) return live;
    return Array.isArray(later) ? withLater(live, later) : undefined;
  }, [live, firstView, later]);
  // Any rewritten part means a refresh ran (one may rewrite only the task list), and only the status
  // carries its time, flags, regrades and judge pairing. The mark counts by its presence, not its time,
  // so a job end that only bumps it refetches nothing, and its clearing does.
  const boardId = ids?.board_id;
  const deliveredMark = Array.isArray(delivered) && isMarked(delivered);
  const marked = !outrun && deliveredMark;
  // Delivered parts are the live answer, mark or none: the run's end swaps the mark without a status
  // refetch, and the build clears it while the refetch it starts still holds the old status.
  const heldForRun = Array.isArray(parts) ? isHeldForRun(parts) : status.data?.run_in_progress === true;
  const refetchStatus = useEffectEvent(/** Ask for the status of the board shown now. */ () => { void status.refetch(); });
  // The rows, read again on every rebuild event, name the stored board they stand beside, and the status the one it describes: a
  // later one is asked for. A shared answer still being prepared is stored after that event, so it is not asked for again.
  const { at: builtAt, named = false, updating = false } = rows ?? {};
  const behind = named && builtAt !== undefined && !!ids && !grant && !status.pending && builtAt > Date.parse(ids.computed_at);
  // A read already running may bring that build, so the two are compared again once it ends.
  const owed = behind && !status.isFetching ? JSON.stringify([statusKey, builtAt]) : undefined;
  // Rows that name no board, or a board whose status was refused, tell of a rebuild over REST by naming another time than before.
  const unnamed = !named || (!ids && !status.isPending);
  const overRest = !Array.isArray(parts) && !status.pending;
  const statusUpdating = !!ids && (ids.scores_updating || !!ids.run_in_progress);
  const seenParts = useRef<{ key: string; boardId: string; digest: string; mark: boolean }>(undefined);
  const seenRows = useRef<{ key: string; builtAt: number; updating: boolean; owed?: string }>(undefined);
  // Review finding (no ask when the rows start updating, so no notice then) shown invalid (STA-1034): one read a rebuild.
  // A task that leaves the score queue with no figure moved sends no `leaderboard:` event, so a notice asked for then, or drawn
  // from `rows.updating`, would come on and stay on. The rows also do not tell a run in progress from a recalculation. A board
  // the replica delivers shows either notice from its own mark.
  useEffect(/** Ask for the status again, once, when the parts or the rows show a build or a mark it does not. */ () => {
    let ask = false;
    if (boardId && digest !== undefined) {
      const last = seenParts.current;
      const same = last?.key === keptKey && last.boardId === boardId;
      // A grant's status moves with its parts, in the same row. Parts of a build the rows or status already name ask nothing more.
      ask = !grant && (landed || (same && (last.digest !== digest ? !behind && !outrun && !matchedStatus : last.mark !== deliveredMark)));
      seenParts.current = { key: keptKey, boardId, digest, mark: deliveredMark };
    }
    if (builtAt !== undefined) {
      const last = seenRows.current?.key === keptKey ? seenRows.current : undefined;
      const newer = !!owed && last?.owed !== owed;
      seenRows.current = { key: keptKey, builtAt, updating, owed: newer ? owed : last?.owed };
      ask ||= newer || (overRest && !!last && ((unnamed && last.builtAt !== builtAt) || (last.updating && !updating && statusUpdating)));
    }
    if (ask) refetchStatus();
  }, [keptKey, boardId, digest, deliveredMark, landed, grant, behind, outrun, matchedStatus, builtAt, owed, unnamed, updating, overRest, statusUpdating]);
  /** A parts read yields to REST when unavailable, revoked or still pending at its three-second deadline. */
  const restAnswers = (read: typeof parts) => read === undefined || (typeof read === "object" && !Array.isArray(read));
  // Either the board or its judge pairing can trigger fallback. Late live parts still take precedence over REST data.
  // Review finding (a grant whose parts are still syncing reads REST), shown invalid: the grant read takes only complete
  // answers (`useZeroDisplay` with `fallbackOnDisconnect`), which carry the row's parts with it, so a grant reads REST only
  // when its main or named judge parts hold no built board; 32 grant loads in the 2026-12-22 local run made no board GET.
  // A first view whose later parts yield to REST is drawn from REST whole, so its figures come from one document.
  const laterViaRest = wanted && restAnswers(later);
  const viaRest = !!ids && !ids.building && (laterViaRest
    || (!live && (!!grant || !ids.replicated || restAnswers(parts) || (!!ids.judge_board_id && restAnswers(judgeParts)))));
  // The board's one source: the viewer's own reads, REST for a grant whose parts are not drawn, or the grant; only
  // that source's data, error, refusal and refetch state count, and no REST answer carries over between the viewer and a grant.
  const answering = !grant ? "viewer" : viaRest ? "fallback" : "grant";
  // Beside old parts a build is one read, however often its rows are read: a custom board's `revision` moves with each.
  const restKey = [...board, outrun ? null : revision ?? null, ids?.computed_at ?? null, grant ? "grant" : status.epoch] as const;
  const rest = holdRefusal(queryClient, board, useQuery({
    queryKey: restKey,
    queryFn: ({ signal }) => fetchAnalyzeBoard(source, signal),
    enabled: viaRest,
    // As with the status, the viewer's read from before the replica last answered is never drawn in place of the next one.
    placeholderData: (previous, query) => (query && query.queryKey.includes("grant") === !!grant
      && (!!grant || query.queryKey.at(-1) === status.epoch) ? sameBoard(previous, query) : undefined),
    retry: boardRetry,
  }), viaRest && answering === "viewer");
  const queryCache = queryClient.getQueryCache();
  const statusRefused = isQueryAccessRefused(queryCache.find({ queryKey: statusKey, exact: true }));
  const restRefused = isQueryAccessRefused(queryCache.find({ queryKey: restKey, exact: true }));
  const boardScopeRefused = useQueryScopeAccessRefused(board, boardReads(board));
  const restAnswering = answering !== "grant";
  const refused = answering === "viewer"
    ? refusal(status.error) || refusal(rest.error) || statusRefused || restRefused || boardScopeRefused
    : answering === "fallback" && (refusal(rest.error) || restRefused);
  const masked = refused || status.masked;
  const last = kept?.key === keptKey ? kept : undefined;
  // REST's answer for an earlier build, held while the next is asked for, never replaces a drawn board nor stands in for later parts.
  const outdated = rest.isPlaceholderData && (laterViaRest || !!last);
  const restRead = restAnswering && !outdated && (!live || laterViaRest) ? rest.data : undefined;
  // Values already drawn stay, on their own board, until the next build's have matched it or REST has failed to give them.
  const firstAlone = holding && !(laterViaRest && rest.error) ? undefined : live;
  const fresh = masked ? undefined : (full ?? restRead ?? firstAlone);
  // A card with no loading line keeps the document it was first drawn from, so its chart is not set again when the values join.
  const next = fresh && { key: keptKey, read: fresh, first: (fresh === full && live) || fresh };
  const drawn = masked ? undefined : (next ?? last);
  if (masked && kept !== undefined) setKept(undefined);
  else if (fresh && (kept?.read !== fresh || kept.key !== keptKey)) setKept(next);
  const shown = drawn?.read, first = drawn?.first;
  // Bound to the drawn document, not the status, so kept controls only reopen beside the labels they were chosen on.
  const choices = useHeldBoard(shown ? JSON.stringify([...board, shown.board_id]) : null, masked);
  // The status read is the fresher of the two for the flags, the calculation time and the viewer's own stats. A board held for
  // the next build keeps its own ids and time, which are its figures'; by value, so equal ones set no chart again.
  const { board_id, judge_board_id, computed_at } = (fresh ? ids : shown) ?? {};
  const stamp = useMemo(() => (ids && board_id && computed_at ? { ...ids, board_id, judge_board_id: judge_board_id ?? null, computed_at } : ids),
    [ids, board_id, judge_board_id, computed_at]);
  const early = useMemo(() => withStatus(first, stamp), [first, stamp]);
  const data = useMemo(() => (shown === first ? early : withStatus(shown, stamp)), [shown, first, early, stamp]);
  const restError = restAnswering ? rest.error : null;
  const read = { data, error: status.error ?? restError,
    isPending: status.isPending || (!shown && !status.error && !restError), isRefetchError: status.isRefetchError || (restAnswering && rest.isRefetchError) };
  const laterError = laterViaRest ? rest.error?.message : undefined;
  const [theme, setTheme] = useState<Theme | null>(null);
  useEffect(() => {
    // The first chart needs the paper tokens before its options can be built.
    const paper = document.createElement("article");
    paper.hidden = true;
    paper.dataset.theme = "light";
    paper.className = PAPER;
    document.body.append(paper);
    try { setTheme(readTheme(paper)); } finally { paper.remove(); }
  }, []);
  const [hub] = useState<ChartHub>(() => new Set());
  const [tau, setTau] = useState("0.5");
  const [picking, setPicking] = useState(false);
  const [detailed, setDetailed] = useState(false);
  const detailsRef = useRef<HTMLDetailsElement>(null);
  const [collapsed, toggleCollapsed, narrow, closeForJump] = useCollapsedLineup(userId);
  const lineupControls = useId();
  const lineupElement = useRef<HTMLElement>(null);
  const [offsets, setOffsets] = useState({ header: 0, lineup: 0 });
  const stored = data?.board;
  const team = stored?.workflow_modes?.includes("team") ?? false;
  const steps = stored?.workflow_modes?.includes("multi_step") ?? false;
  const workflow = team || steps;
  const panel = useId();
  const workflowScope = JSON.stringify([choices?.scope, keptKey, shown?.board_id, team, steps]);
  const [workflowChoice, setWorkflowChoice] = useState<{ scope: string; view: WorkflowView }>();
  if (masked && workflowChoice) setWorkflowChoice(undefined);
  const workflowView = workflow && workflowChoice?.scope === workflowScope ? workflowChoice.view : "comparison";
  if (workflowView !== "comparison" && stored?.first_view?.team_later && asked !== keptKey) ask();
  /** Select a workflow panel for the current board and access scope. */
  const chooseWorkflow = (view: WorkflowView) => setWorkflowChoice({ scope: workflowScope, view });
  const earlyModel = useMemo(() => (early ? buildModel(early.board) : null), [early]);
  const m = useMemo(() => (stored && stored !== early?.board ? buildModel(stored) : earlyModel), [stored, early, earlyModel]);
  const laterValues = useMemo(() => ({ ask, error: laterError, values: m?.hasValues ? m : undefined }), [ask, laterError, m]);
  /** The selection id the page's URL carries for a row key. */
  const rowId = useCallback((key: string) => rowIdOf(earlyModel!.cfg[key]), [earlyModel, rowIdOf]);
  // A restored or shared selection may name more rows than the limit; the first ones count.
  const keysOf = useCallback(/** The run group keys *ids* name on this board. */ (ids: readonly string[]) =>
    (earlyModel ? ids.flatMap((id) => earlyModel.ids.find((k) => rowId(k) === id) ?? []).slice(0, limit) : []), [earlyModel, limit, rowId]);
  const lineup = useMemo(() => keysOf(selected), [keysOf, selected]);
  const earlyView = useMemo<View | null>(() => (earlyModel && theme ? {
    // Every run group keeps one colour, by its place on the board; the lineup adds weight and labels, not colour.
    m: earlyModel, lineup, T: theme, tau, colorOf: (id) => { const i = earlyModel.ids.indexOf(id); return i < 0 ? null : PALETTE[i % PALETTE.length]; },
  } : null), [earlyModel, lineup, theme, tau]);
  const v = useMemo<View | null>(() => (earlyView && m ? { ...earlyView, m } : null), [earlyView, m]);

  // A rebuilt board lists only rows with a complete round, so one with none draws no lineup, card or host block.
  // Review finding (STA-1233, this can leave a blank page) does not hold: emptyComplete draws "No complete
  // round yet." unless the board is held, recalculating, stale or failed to refresh, and each draws a line.
  const noRunGroup = !!m && isFullRounds(m) && !m.ids.length;
  const building = (!!ids?.building || status.pending) && !shown && !status.error;
  const showingBoard = workflowView === "comparison" && !building && !read.isPending
    && !(read.error && (!read.data || refusal(read.error))) && !!v && !!read.data && !noRunGroup;
  // Review finding (PR #1463, detached observed nodes) does not hold: the shown Lineup section is
  // unkeyed and stable, and both detail pages keep WorkspaceHeader mounted; a keyed detail change
  // remounts this component and observer, while leaving the board disconnects through showingBoard.
  useLayoutEffect(() => {
    if (!showingBoard) return;
    const lineup = lineupElement.current;
    if (!lineup) return;
    let ancestor = lineup.parentElement, header: HTMLElement | null = null;
    while (ancestor && !header) {
      header = ancestor.querySelector<HTMLElement>("header.workspace-header.sticky");
      ancestor = ancestor.parentElement;
    }
    /** Keep the lineup and sector anchors below both wrapping sticky surfaces. */
    const measure = () => {
      const next = { header: header?.getBoundingClientRect().height ?? 0, lineup: lineup.getBoundingClientRect().height };
      setOffsets((previous) => previous.header === next.header && previous.lineup === next.lineup ? previous : next);
    };
    measure();
    if (typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(measure);
    observer.observe(lineup);
    if (header) observer.observe(header);
    return () => observer.disconnect();
  }, [showingBoard]);
  // Sync React state when DocsProvider opens the ancestor <details> to reveal a folded section.
  useEffect(() => {
    if (!showingBoard) return;
    const el = detailsRef.current;
    if (!el || typeof MutationObserver === "undefined") return;
    const sync = () => setDetailed((was) => (was === el.open ? was : el.open));
    const observer = new MutationObserver(sync);
    observer.observe(el, { attributes: true, attributeFilter: ["open"] });
    return () => observer.disconnect();
  }, [showingBoard]);

  // A rebuild that finds nothing to store removes the placeholder, and the status read then refuses.
  if (building) {
    return <p role="status">{refreshes ? "Building this board…" : "Building this board; reload in a moment to see it."}</p>;
  }
  if (read.isPending) return <p role="status">Loading stored statistics…</p>;
  // A refusal replaces the board; other failures keep it with a note.
  if (read.error && (!read.data || refusal(read.error))) return <p role="alert">{read.error.message}</p>;
  if (!m || !v || !earlyView || !read.data) return null;
  /** The view a card draws from: with the task values where it waits for them, else the one they do not move. */
  const viewFor = (c: Card) => (c.later ? v : earlyView);

  /** Make these run group keys the lineup, the first `limit` of them, in the page's selection. */
  const setLineup = (keys: string[]) => select(keys.slice(0, limit).map(rowId));
  /** Add a run group the drawn lineup lacks, or take out one it has, from the lineup as it stands: a redraw may lag a click. */
  const toggle = (key: string) => {
    const now = keysOf(standing());
    let next = now;
    if (lineup.includes(key)) next = now.filter((k) => k !== key);
    else if (!now.includes(key)) next = [...now, key];
    setLineup(next);
  };
  // An every-effort preset sweeps effort alone, so its run groups agree on every other field.
  const byFamily = new Map<string, string[]>();
  for (const id of m.ids) {
    const c = m.cfg[id];
    if (c.team) continue;
    const k = [c.model, c.provider, c.harness, c.harness_version].join("|");
    byFamily.set(k, byFamily.get(k) ?? []); byFamily.get(k)!.push(id);
  }
  const families = [...byFamily.values()].filter((ids) => new Set(ids.map((id) => m.cfg[id].effort)).size > 1);
  const familyNames = distinguish(families, (ids) => modelShort(m.cfg[ids[0]].model), [(ids) => m.cfg[ids[0]].harness, (ids) => m.cfg[ids[0]].provider, (ids) => m.cfg[ids[0]].harness_version, (ids) => m.cfg[ids[0]].model]);
  /** A family's preset name, adding the agent, provider, version or full model where names collide. */
  const familyName = (ids: string[]) => `${familyNames.get(ids)}, every effort`;
  // Legacy model boards without `full_rounds` may compare incomplete groups; rebuilt boards pick complete ones.
  const legacyModel = m.d.group.kind === "model" && !isFullRounds(m), picked = new Set(legacyModel ? m.compared : m.complete);
  const substitutions = picking ? (m.d.team_roles?.matched_substitutions ?? []).filter(({ config_a, config_b }) => m.cfg[config_a] && m.cfg[config_b]) : [];
  const presets: [string, string[]][] = [
    [say(m, `Every run group${m.ids.length > limit ? ` (first ${limit})` : ` (${m.ids.length})`}`), m.order],
    ["Top 3 by reward", m.order.filter((id) => m.compared.includes(id)).slice(0, 3)],
    ...families.map((ids): [string, string[]] => [familyName(ids), [...ids].sort((a, b) => EFFORTS.indexOf(m.cfg[a].effort ?? "") - EFFORTS.indexOf(m.cfg[b].effort ?? ""))]),
    [`${legacyModel ? "All compared" : "All complete"} (${picked.size})`, m.order.filter((id) => picked.has(id))],
    ...substitutions.map(({ config_a, config_b, seat_name }): [string, string[]] => {
      const role = m.cfg[config_a].team?.seats[seat_name]?.role || seat_name;
      return [`Vary ${role} · ${m.label[config_a]} / ${m.label[config_b]}`, [config_a, config_b]];
    }),
    ["Clear", []],
  ];
  // Charts kept while their next build is owed are being recalculated, whatever their own flags said.
  const recalculating = !heldForRun && (read.data.scores_updating || marked || status.pending);
  const emptyComplete = isFullRounds(m) && m.ids.length === 0 && m.complete.length === 0
    && !heldForRun && !recalculating && !read.data.scores_stale && !read.isRefetchError;
  const judge = read.data.judge;
  /** Whether *c* has data to draw on this board. */
  const hasCard = (c: Card) => { const w = viewFor(c); return (!c.show || c.show(w, judge)) && (!c.list || c.list(w, judge).length > 0 || (c.flat?.(w).length ?? 0) > 0); };
  /** The cards a sector draws: every eligible card for detailed sectors, or non-detailed cards for main sectors. */
  const cards = (sector: string) => CARDS.filter((c) => c.sector === sector && hasCard(c));
  const mainCards = (sector: string) => cards(sector).filter((c) => !c.detailed);
  const detailedSectorIds = new Set(SECTORS.filter((s) => s.detailed).map((s) => s.id));
  const hasMain = (sector: string) => !detailedSectorIds.has(sector) && mainCards(sector).length > 0;
  const detailedSectors = SECTORS.filter((s) => s.detailed || !hasMain(s.id)).map((s) => ({ sector: s, list: cards(s.id) })).filter(({ list }) => list.length > 0);
  const foldedSectorIds = new Set(detailedSectors.map(({ sector }) => sector.id));
  const foldedCards = CARDS.filter((c) => !foldedSectorIds.has(c.sector) && c.detailed && hasCard(c));
  const addConfigurationLabel = team ? "+ Add configuration" : say(m, "+ Add run group");
  const guidance = <p className="min-w-0 text-xs text-muted">{say(m, "Click a run group's mark or name in a chart to add it to the lineup or take it out.")} {collapsed ? "Expand the lineup for keyboard controls." : `Open ${addConfigurationLabel} and press Space on a checkbox to change the lineup.`} Hover or focus (i) for chart details.</p>;
  /** Below the desktop width a sector link shows only in the open lineup: close and re-measure before the jump. */
  const clearForJump = () => {
    if (!narrow) return;
    flushSync(closeForJump);
    flushSync(() => setOffsets((was) => ({ ...was, lineup: lineupElement.current!.getBoundingClientRect().height })));
  };
  // Below the desktop width a closed lineup is one line, saying only how many rows it holds.
  const oneLine = collapsed && narrow;
  let selectedLabel = "Lineup";
  if (team) selectedLabel = stored?.workflow_modes?.includes("mixed") ? "Selected configurations" : "Selected teams";
  const runGroupCount = lineup.length === 1 ? "1 run group" : `${lineup.length} run groups`;
  let held = say(m, lineup.length ? runGroupCount : "No run group chosen");
  let lineupSummary = `${lineup.length} run groups: every chart compares them.`;
  if (team) {
    held = `${selectedLabel} (${lineup.length})`;
    lineupSummary = held;
  } else {
    if (!lineup.length) lineupSummary = "No run group chosen: every chart shows every run group, except one set to Lineup.";
    else if (lineup.length === 1) lineupSummary = "One run group: every chart shows it on its own; press All on a chart to see every run group.";
    lineupSummary = say(m, lineupSummary);
  }
  const boardNotices = <>
    <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-sm text-muted">
      <span><b className="font-mono text-text">{m.tasks.length}</b> {m.tasks.length === 1 ? "task" : "tasks"}</span>
      <span><b className="font-mono text-text">{m.ids.length}</b> {say(m, m.ids.length === 1 ? "run group" : "run groups")}, <b className="font-mono text-text">{m.complete.length}</b> complete</span>
      <span>Calculated {new Date(read.data.computed_at).toLocaleString()}</span>
    </div>
    {heldForRun && <p role="status" className="text-sm text-warn">A run is in progress. These statistics are calculated once, when the run finishes{refreshes ? "." : "; reload when it finishes to see them."}</p>}
    {recalculating && <p role="status" className="text-sm text-warn">Scores are being recalculated; {refreshes ? "this board refreshes when the new statistics are stored." : "reload to see the new statistics."}</p>}
    {read.isRefetchError ? <p role="status" className="text-sm text-warn">Could not refresh ({read.error?.message}); showing the statistics last read.</p> : null}
    {read.data.scores_stale ? <p role="status" className="text-sm text-warn">Some scores are out of date and queued for recalculation.</p> : null}
    {emptyComplete ? <p role="status" className="text-sm text-warn">No complete round yet.</p> : null}
  </>;
  const comparison = <div className="space-y-5">
    {boardNotices}
    {noRunGroup ? null : attention?.(m, read.data.computed_at)}

    {noRunGroup ? null : <>
    <section ref={lineupElement} aria-label={selectedLabel} style={{ top: offsets.header }} className="sticky z-10 space-y-2 rounded-xl border border-border-soft border-b-field-border bg-panel p-3">
      <div className={`flex justify-between gap-2 ${oneLine ? "items-center" : "items-start"}`}>
        {oneLine ? <span className="min-w-0 text-sm text-text">{held}</span> : collapsed ? guidance : <span className="text-xs font-medium uppercase tracking-wide text-muted">{selectedLabel}</span>}
        <button type="button" aria-expanded={!collapsed} aria-controls={lineupControls} onClick={toggleCollapsed}
          className="ml-auto flex shrink-0 items-center gap-1 rounded px-2 py-1 text-xs text-muted hover:text-text focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent">
          {collapsed ? "Expand lineup" : "Collapse lineup"}
          <svg aria-hidden="true" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.5" className="h-3.5 w-3.5"><path d={collapsed ? "m4 6 4 4 4-4" : "m4 10 4-4 4 4"} /></svg>
        </button>
      </div>
      <div id={lineupControls} hidden={collapsed} className="space-y-2">
      <div className="flex flex-wrap items-center gap-2">
        {lineup.map((id) => {
          const roster = m.cfg[id].team;
          const Tag = roster ? "div" : "span";
          return <Tag key={id} className={`flex gap-1.5 border border-border-soft px-2 py-0.5 text-sm ${roster ? "items-start rounded" : "items-center rounded-full"}`}>
          <i className={`inline-block h-2.5 w-2.5 rounded-sm ${roster ? "mt-1" : ""}`} style={{ background: v.colorOf(id)! }} />
          {roster ? <AnalyzeRoster team={roster} label={m.label[id]} /> : m.label[id]}
          {m.cfg[id].complete ? null : <small className="text-muted">{m.cfg[id].tasks}/{m.cfg[id].task_count}</small>}
          <button type="button" aria-label={`Remove ${m.label[id]}`} className="text-muted" onClick={() => toggle(id)}>×</button>
        </Tag>; })}
        <button type="button" aria-expanded={picking} className="rounded border border-border px-2 py-0.5 text-sm" onClick={() => {
          setPicking(!picking);
          if (!picking && stored?.first_view?.team_later) ask();
        }}>{addConfigurationLabel}</button>
        <button type="button" className="text-sm text-muted underline" onClick={() => setLineup(m.order)}>Select all {Math.min(m.ids.length, limit)}</button>
        <span className="text-xs text-muted">{lineupSummary} Up to {limit}.</span>
        {actions ? <span className="ml-auto flex flex-wrap items-center gap-3">{actions(lineup.map((id) => m.cfg[id]), read.data.computed_at)}</span> : null}
      </div>
      {picking ? <div className="space-y-2">
        <div className="flex flex-wrap gap-1.5">{presets.map(([name, ids], i) => <button key={`${i}:${name}`} type="button" className="rounded border border-border-soft px-2 py-0.5 text-xs" onClick={() => setLineup(ids)}>{name}</button>)}</div>
        <div className="max-h-80 overflow-auto"><table className="w-full text-sm">
          <thead><tr className="border-b border-border-soft text-left text-muted"><th className="px-2 py-1" /><th className="px-2 py-1 font-medium">{say(m, "Run group")}</th><th className="px-2 py-1 font-medium">Agent</th>
            <th className="px-2 py-1 text-right font-medium">Mean reward</th><th className="px-2 py-1 text-right font-medium">Cost per trial</th><th className="px-2 py-1 text-right font-medium">Median wall time</th></tr></thead>
          <tbody>{m.order.map((id) => { const f = m.frontier(id), on = lineup.includes(id);
            return <tr key={id} className="border-b border-border-soft">
              <td className="px-2 py-1"><input type="checkbox" aria-label={m.label[id]} checked={on} disabled={!on && lineup.length >= limit} onChange={() => toggle(id)} /></td>
              <td className="px-2 py-1"><span className="mr-1.5 inline-block h-2.5 w-2.5 rounded-sm align-middle" style={{ background: v.colorOf(id) ?? "transparent", outline: "1px solid var(--border)" }} />{m.label[id]}
                {m.cfg[id].complete ? null : <span className="ml-1.5 text-xs text-muted">{m.cfg[id].tasks}/{m.cfg[id].task_count} tasks</span>}</td>
              <td className="px-2 py-1 text-muted">{m.cfg[id].harness}</td>
              <td className="px-2 py-1 text-right font-mono">{fmt("fraction", f?.reward)}</td><td className="px-2 py-1 text-right font-mono">{fmt("usd", f?.cost)}</td><td className="px-2 py-1 text-right font-mono">{fmt("seconds", f?.wall)}</td>
            </tr>; })}</tbody>
        </table></div>
      </div> : null}
      </div>
      {collapsed ? null : guidance}
      {oneLine ? null : <nav aria-label="Sectors" className="flex flex-wrap gap-3 text-sm">{SECTORS.filter((s) => cards(s.id).length).map((s) => <a key={s.id} href={`#analyze-${s.id}`} className="text-accent"
        onClick={() => { clearForJump(); if (foldedSectorIds.has(s.id)) { if (detailsRef.current) detailsRef.current.open = true; setDetailed(true); } }}>{s.name}</a>)}</nav>}
    </section>

    {/* Review findings do not hold. A gated-out board keeps the docs anchor: the gate card and the stored-before-sectors
        notice are cards of this section (analyze-board.test.tsx); a board with no run group draws no card at all.
        The anchor sits on the whole section, as the harness library and credential vault targets do, because the
        guide's Sectors section covers every card in it. */}
    {SECTORS.filter((s) => !s.detailed).map((s) => { const list = mainCards(s.id); return list.length ? <section key={s.id} id={`analyze-${s.id}`} aria-labelledby={`analyze-${s.id}-h`} data-docs-target={s.docsTarget} tabIndex={-1} style={{ scrollMarginTop: offsets.header + offsets.lineup + 12 }} className="space-y-3">
      <div><h2 id={`analyze-${s.id}-h`} className="text-lg font-semibold">{s.name}</h2><p className="text-sm text-muted">{say(m, s.blurb)}</p></div>
      <div className="grid gap-4 xl:grid-cols-2">{list.map((c, i) => <BoardCard key={c.id} card={c} v={viewFor(c)} judge={judge} hub={hub} toggle={toggle} tau={tau} setTau={setTau} alone={alone(list, i)} />)}</div>
    </section> : null; })}

    {foldedCards.length || detailedSectors.length ? <details ref={detailsRef} open={detailed} className="space-y-5">
      <summary onClick={(e) => { e.preventDefault(); setDetailed((open) => !open); }}
        className="flex cursor-pointer list-none items-center justify-center gap-2 rounded border border-border-soft bg-panel px-4 py-2.5 text-sm font-medium text-text hover:border-border">
        {detailed ? "Hide detailed statistics" : "Show detailed statistics"}
        <svg aria-hidden="true" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.5" className="h-3.5 w-3.5"><path d={detailed ? "m4 10 4-4 4 4" : "m4 6 4 4 4-4"} /></svg>
      </summary>
      {/* Keep folded content mounted so DocsProvider.showInApp and nav jumps lay out before scrolling; EChart defers canvas init via IntersectionObserver. */}
      {foldedCards.length ? <div className="grid gap-4 xl:grid-cols-2">
        {foldedCards.map((c, i) => <BoardCard key={c.id} card={c} v={viewFor(c)} judge={judge} hub={hub} toggle={toggle} tau={tau} setTau={setTau} alone={alone(foldedCards, i)} />)}
      </div> : null}
      {detailedSectors.map(({ sector: s, list }) => <section key={s.id} id={`analyze-${s.id}`} aria-labelledby={`analyze-${s.id}-h`} data-docs-target={s.docsTarget} tabIndex={-1} style={{ scrollMarginTop: offsets.header + offsets.lineup + 12 }} className="space-y-3">
        <div><h2 id={`analyze-${s.id}-h`} className="text-lg font-semibold">{s.name}</h2><p className="text-sm text-muted">{say(m, s.blurb)}</p></div>
        <div className="grid gap-4 xl:grid-cols-2">{list.map((c, i) => <BoardCard key={c.id} card={c} v={viewFor(c)} judge={judge} hub={hub} toggle={toggle} tau={tau} setTau={setTau} alone={alone(list, i)} />)}</div>
      </section>)}
    </details> : null}
    </>}
  </div>;
  const teamPending = !!stored?.first_view?.team_later && !m.hasValues;
  let display = comparison;
  if (workflowView !== "comparison") {
    if (teamPending && laterError) display = <p role="alert" className="text-sm text-warn">Could not load workflow measures: {laterError}</p>;
    else if (teamPending) display = <p role="status" className="text-sm text-muted">Loading workflow measures…</p>;
    else if (workflowView === "role") display = <TeamRoleViability key={workflowScope} model={m} />;
    else display = <TeamMemberBreakdown key={workflowScope} model={m} team={team} steps={steps} />;
  }
  return <HeldChoices place={choices}><LaterValues value={laterValues}>
    {workflow ? <div className="space-y-4">
      <WorkflowTabs active={workflowView} choose={chooseWorkflow} team={team} panel={panel} />
      <div id={panel} role="tabpanel" aria-labelledby={`${panel}-tab-${workflowView}`} tabIndex={0} className="space-y-4">
        {workflowView !== "comparison" && boardNotices}{display}
      </div>
    </div> : comparison}
  </LaterValues></HeldChoices>;
}
