"use client";

import { BarChart, CustomChart, HeatmapChart, LineChart, PieChart, ScatterChart } from "echarts/charts";
import { AriaComponent, DataZoomComponent, GridComponent, LegendComponent, MarkLineComponent, TooltipComponent, VisualMapComponent } from "echarts/components";
import * as echarts from "echarts/core";
import { LabelLayout } from "echarts/features";
import { CanvasRenderer } from "echarts/renderers";
import { useEffect, useMemo, useRef, useState } from "react";
import { useRowWidth } from "./board-bars";
import { narrowed, type Built } from "./chart-primitives";

echarts.use([BarChart, CustomChart, HeatmapChart, LineChart, PieChart, ScatterChart, AriaComponent, DataZoomComponent, GridComponent,
  LegendComponent, MarkLineComponent, TooltipComponent, VisualMapComponent, LabelLayout, CanvasRenderer]);

/** Every mounted chart on the board, so hovering a run group in one highlights it in all. */
export type ChartHub = Set<echarts.ECharts>;

interface EventParams { componentType?: string; value?: unknown; data?: unknown; seriesId?: string }

/** What one chart takes: what was built, the board's hub, how a chart event names a run group, and the card's title. */
interface ChartProps {
  built: Built; hub: ChartHub; configOf: (name: string | undefined, seriesId: string | undefined, cfg: string | undefined) => string | null;
  labelOf: (key: string) => string; onPick: (key: string) => void; highlight?: number | null; tip?: number | null; label: string;
}

/** *built* as a chart, or as page text saying why there is none, which wraps in a narrow card. The chart is its own
    component, so it unmounts while there is nothing to draw and starts fresh after. */
export function EChart(props: ChartProps) {
  const { built, label } = props;
  if (!built.empty) return <Drawn {...props} />;
  // At least the chart's height, taller when the text needs it; 520 px is how long a line runs, not a limit on the text.
  return <div role="img" aria-label={`${label}. ${built.empty}`} style={{ minHeight: built.h }} className="flex items-center justify-center">
    <p className="min-w-0 max-w-[520px] break-words text-[13px] leading-snug text-muted">{built.empty}</p></div>;
}

/** One lazily mounted chart, redrawn when *built* or its narrow layout changes: a click on a run group calls *onPick*, a hover
    highlights it by *labelOf*; *highlight* and *tip* name a first-series point to hold lit or show the hover card of, null for none. */
function Drawn({ built, hub, configOf, labelOf, onPick, highlight, tip, label }: ChartProps) {
  const box = useRef<HTMLDivElement>(null);
  const [frame, width] = useRowWidth();
  const shown = useMemo(() => narrowed(built, width), [built, width]);
  const chart = useRef<echarts.ECharts | null>(null);
  // Without IntersectionObserver (tests, old browsers) every chart mounts at once.
  const [visible, setVisible] = useState(() => typeof IntersectionObserver === "undefined");
  const pick = useRef(onPick);
  const resolve = useRef(configOf);
  const named = useRef(labelOf);
  const series = useRef(shown.opt.series);
  useEffect(() => { pick.current = onPick; resolve.current = configOf; named.current = labelOf; series.current = shown.opt.series; });

  useEffect(() => {
    const el = box.current;
    if (!el || visible) return;
    const io = new IntersectionObserver((entries) => { if (entries.some((e) => e.isIntersecting)) setVisible(true); }, { rootMargin: "400px 0px" });
    io.observe(el);
    return () => io.disconnect();
  }, [visible]);

  useEffect(() => {
    const el = box.current;
    if (!el || !visible) return;
    const instance = echarts.init(el, null, { renderer: "canvas" });
    chart.current = instance;
    hub.add(instance);
    /** The run group a chart event names: an axis label, its point's `cfg` or its series id. */
    const keyOf = (p: EventParams) => {
      const name = p.componentType === "xAxis" || p.componentType === "yAxis" ? String(p.value) : undefined;
      return resolve.current(name, p.seriesId, (p.data as { cfg?: string } | undefined)?.cfg);
    };
    /** Run *fn* on every other chart in the board's hub, in every sector. */
    const others = (fn: (c: echarts.ECharts) => void) => { for (const c of hub) if (c !== instance) fn(c); };
    instance.on("click", (p) => { const key = keyOf(p as EventParams); if (key) pick.current(key); });
    // A legend click fires no click event: a run group's line, known by its series id, picks it and stays drawn; any other
    // entry toggles as ECharts does, so a part named like a run group never picks one.
    instance.on("legendselectchanged", (p) => {
      const { name } = p as { name: string };
      const same = ([] as { id?: unknown; name?: unknown }[]).concat((series.current as never) ?? []).filter((x) => x.name === name);
      const key = same.map((x) => (typeof x.id === "string" ? resolve.current(undefined, x.id, undefined) : null)).find(Boolean) ?? null;
      if (!key) return;
      instance.dispatchAction({ type: "legendSelect", name });
      pick.current(key);
    });
    // A point's own name can be its task or x value, so the run group is named from its key.
    instance.on("mouseover", (p) => {
      const key = keyOf(p as EventParams);
      if (!key) return;
      const name = named.current(key);
      others((c) => {
        c.dispatchAction({ type: "downplay" });
        for (const target of [{ name }, { seriesName: name }, { seriesId: key }]) c.dispatchAction({ type: "highlight", ...target });
      });
    });
    instance.on("mouseout", () => { others((c) => c.dispatchAction({ type: "downplay" })); });
    const ro = typeof ResizeObserver === "undefined" ? null : new ResizeObserver(() => instance.resize());
    ro?.observe(el);
    return () => { ro?.disconnect(); hub.delete(instance); instance.dispose(); chart.current = null; };
  }, [visible, hub]);

  useEffect(() => {
    const instance = chart.current;
    if (!instance) return;
    instance.resize();
    // Screen readers get the chart's data under its title.
    const aria = { enabled: true, decal: { show: false }, label: { enabled: true, general: { withoutTitle: `${label}. ` } } };
    instance.setOption({ ...shown.opt, aria } as echarts.EChartsCoreOption, { notMerge: true });
  }, [shown, visible, label]);

  // Runs after the option is set, since a new option clears ECharts' highlight, and once the lazy chart starts.
  useEffect(() => {
    const instance = chart.current;
    if (!instance || highlight === undefined) return;
    instance.dispatchAction({ type: "downplay", seriesIndex: 0 });
    if (highlight !== null) instance.dispatchAction({ type: "highlight", seriesIndex: 0, dataIndex: highlight });
  }, [highlight, shown, visible]);

  // The hover card a keyboard steps through, shown as a pointer would show it, after the option is set.
  useEffect(() => {
    const instance = chart.current;
    if (!instance || tip === undefined) return;
    instance.dispatchAction(tip === null ? { type: "hideTip" } : { type: "showTip", seriesIndex: 0, dataIndex: tip });
  }, [tip, shown, visible]);

  // A chart that names its width is drawn at it, not stretched, and scrolls sideways in its own frame when the card is narrower.
  // A sized chart scrolls in its own frame only when its fit says so; an unclipped frame lets its hover card show whole.
  return <div ref={frame} className={shown.w && (shown.fit?.scrolls ?? true) ? "overflow-x-auto" : ""}>
    <div ref={box} role="img" aria-label={label} style={{ height: shown.h, width: shown.w }} className={shown.w ? "" : "w-full"} /></div>;
}
