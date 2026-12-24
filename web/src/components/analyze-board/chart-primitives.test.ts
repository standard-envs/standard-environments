import { PieChart } from "echarts/charts";
import * as echarts from "echarts/core";
import { LabelLayout } from "echarts/features";
import { SVGRenderer } from "echarts/renderers";
import { expect, it, vi } from "vitest";
import { boardSchema } from "@/data/analyze-board";
import { buildModel } from "./board-model";
import { contrast, PALETTE, SECTOR_HUES, SECTOR_SECOND_STEPS } from "./board-theme";
import { chartFmt, rowFit, sectorPie, uprightFormat, type SectorAxis, type View } from "./chart-primitives";
import stored from "./fixtures/stored-board.json";

echarts.use([PieChart, LabelLayout, SVGRenderer]);

const ATTACK = `<img src=x onerror="alert(1)">`;
const T = { ink: "#000", muted: "#666", rule: "#ccc", panel: "#fff", bg: "#fff", grey: "#999", dot: "#333", font: "sans-serif", mono: "monospace" };

/** The stored board with a model and a task named as markup, as a user could name them. */
function view(): View {
  const [task] = stored.tasks;
  /** A stored value with the first task's name replaced by markup throughout. */
  const swap = (s: unknown) => JSON.parse(JSON.stringify(s).replaceAll(`"${task.name}"`, JSON.stringify(ATTACK)));
  const d = boardSchema.parse({ ...swap(stored), configurations: stored.configurations.map((c, i) => (i ? c : { ...c, model: ATTACK, harness_version: ATTACK })) });
  const m = buildModel(d);
  return { m, lineup: [...m.ids], colorOf: () => "#3fa7d6", T, tau: "0.5" };
}

/** An axis of ten sectors stored as `analyze_sectors` writes them: largest first, so the hues run in their validated order. */
function tenSectors(): SectorAxis {
  const term = (key: string, tasks: number) => ({ key, label: key, tasks, thin: tasks < 5, task_keys: [] });
  return { axis: "domain", primaries: true, unlabelled: 1, overall_order: [], cells: [], marks: [], ranks: [], balanced: [],
    terms: [40, 20, 12, 9, 6, 4, 3, 2, 2, 1].map((n, i) => term(`s${i}`, n)) };
}
/** The ring's one series as `sectorPie` builds it. */
type Ring = { type: string; radius: number[]; startAngle: number; labelLayout: { hideOverlap: boolean };
  label: { show: boolean; position: string; formatter: (p: { value: number }) => string; textBorderColor?: string; textBorderWidth?: number };
  data: { name: string; value: number; cfg?: string; itemStyle: { color: string; decal?: unknown; borderWidth?: number }; label: { show?: boolean; position?: string; color?: string } }[] };

it("draws every sector of an axis as a solid slice of a ring in the board's order: the eight hues, then their second steps", () => {
  const v = view();
  const [series] = sectorPie(v, tenSectors(), 320).opt.series as Ring[];
  expect(series.data.map((d) => d.name)).toEqual([...Array.from({ length: 10 }, (_, i) => `s${i}`), "No label"]);
  expect(series.data.map((d) => d.itemStyle.color)).toEqual([...SECTOR_HUES.light, SECTOR_SECOND_STEPS.light[1], SECTOR_SECOND_STEPS.light[3], T.grey]);
  expect(series.data[0].itemStyle.color).toBe("#2a78d6");
  expect(series.data.every((d) => d.itemStyle.decal === undefined)).toBe(true);
  // A slice is no click target, so it carries no key and no slice is outlined as a pick.
  expect(series.data.every((d) => d.cfg === undefined && d.itemStyle.borderWidth === undefined)).toBe(true);
});

/** Ten sectors under names no column holds, so each keeps its share on its slice. */
const unnameable = () => { const axis = tenSectors(); return { ...axis, terms: axis.terms.map((t) => ({ ...t, label: `${t.key}${"x".repeat(80)}` })) }; };

it("draws the ring at one size for its height, with the share on a slice it cannot name, and none on one too narrow", () => {
  const v = view();
  const built = sectorPie(v, unnameable(), 480);
  const [series] = built.opt.series as Ring[];
  expect(built.h).toBe(480);
  expect([series.type, series.startAngle, series.label.show, series.label.position]).toEqual(["pie", 90, true, "inside"]);
  // 40 of the axis's 100 tasks, as the slice's own label.
  expect(series.label.formatter({ value: 40 })).toBe("40%");
  // Solid slices need no outline round their labels.
  expect([series.label.textBorderColor, series.label.textBorderWidth]).toEqual([undefined, undefined]);
  expect(series.labelLayout.hideOverlap).toBe(true);
  // 1 and 2 tasks of 101 are too narrow an arc for a share; 40 is not.
  expect([series.data[0].label.show, series.data[9].label.show]).toEqual([true, false]);
  // The ring keeps one size however wide its box grows, as more or fewer bars sit beside it.
  const at = (width: number) => (sectorPie(v, tenSectors(), 385, undefined, width).opt.series as Ring[])[0].radius;
  expect(at(520)).toEqual(at(1100));
});

it("prints a share on its slice in whichever of the text colour and the darker background reads better, in both themes", () => {
  const v = view();
  // The app's page, panel and text tokens as the canvas resolves them, light then dark: the dark page is darker than its
  // panel, so it is the dark theme's dark candidate; the light page is white, lighter than the panel, so the panel stays.
  const themes = [{ ...T, bg: "rgb(255,255,255)", panel: "rgb(252,253,254)", ink: "rgb(13,24,36)", grey: "rgba(91,107,122,0.4)" },
    { ...T, bg: "rgb(25,31,35)", panel: "rgb(33,40,46)", ink: "rgb(237,243,247)", grey: "rgba(150,163,175,0.4)" }];
  const deep = [themes[0].panel, themes[1].bg];
  themes.forEach((T2, t) => {
    const [series] = sectorPie({ ...v, T: T2 }, unnameable(), 320).opt.series as Ring[];
    for (const d of series.data.filter((d) => d.name !== "No label")) {
      const ink = d.label.color!, other = ink === deep[t] ? T2.ink : deep[t];
      expect([deep[t], T2.ink]).toContain(ink);
      expect(contrast(ink, d.itemStyle.color, T2.panel)).toBeGreaterThanOrEqual(contrast(other, d.itemStyle.color, T2.panel));
    }
  });
});

/** The taxonomy's 16 capability labels, the most sectors any ring axis has, with task counts from large to tiny. */
const CAPABILITIES: [string, number][] = [["Coding & Software Maintenance", 90], ["Analysis & Reasoning", 60], ["Knowledge & Question Answering", 45],
  ["Data Analysis & Modeling", 35], ["Research & Information Retrieval", 30], ["Planning & Optimization", 25], ["Tool & API Use", 20], ["Workflow Execution", 15],
  ["Perception & Multimodal Understanding", 12], ["Content Transformation", 10], ["Scientific Experimentation", 8], ["Communication & Support", 6],
  ["Computer & GUI Use", 5], ["Memory & Context Management", 4], ["Games & Simulation", 2], ["Safety & Robustness", 1]];
/** A ring axis of *sectors*, those sixteen capabilities unless told. */
const capabilities = (sectors = CAPABILITIES): SectorAxis => ({ ...tenSectors(), axis: "capability", unlabelled: 0,
  terms: sectors.map(([label, tasks], i) => ({ key: `c${i}`, label, tasks, thin: false, task_keys: [] })) });

/** Each label the ring draws in a *width* px wide card at *size*: its printed lines, and where they sit. */
function ringLabels(width: number, size: number, sectors = CAPABILITIES) {
  const built = sectorPie(view(), capabilities(sectors), size, undefined, width);
  const chart = echarts.init(null, null, { renderer: "svg", ssr: true, width, height: built.h });
  chart.setOption({ ...built.opt, animation: false });
  const svg = new DOMParser().parseFromString(chart.renderToSVGString(), "image/svg+xml");
  chart.dispose();
  const labels = new Map<string, { lines: string[]; x: number; y: number; dy: number[] }>();
  for (const el of svg.querySelectorAll("text")) {
    const at = el.getAttribute("transform")!, [x, y] = at.match(/-?[\d.]+/g)!.map(Number);
    const label = labels.get(at) ?? { lines: [], x, y, dy: [] };
    label.lines.push(el.textContent!.trim());
    label.dy.push(Number(el.getAttribute("y") ?? 0));
    labels.set(at, label);
  }
  return [...labels.values()];
}
/** The name a label prints, the share after it left off. */
const named = (label: { lines: string[] }) => label.lines.join(" ").replace(/\s*[\d.]+%$/, "");

it("prints every capability's name whole beside the ring a 1440 px page draws with 16 groups, none touching another", () => {
  // The page has a canvas to measure with; its face runs about 6 px a character, not the 7.2 estimated without one.
  const spy = vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue({ font: "", measureText: (text: string) => ({ width: text.length * 6 }) } as unknown as CanvasRenderingContext2D);
  const labels = ringLabels(498, 385);
  spy.mockRestore();
  expect(labels.map(named).filter(Boolean).sort()).toEqual(CAPABILITIES.map(([name]) => name).sort());
  // Two labels on one side of the ring stand clear when the upper one's last line ends above the lower one's first.
  for (const a of labels) for (const b of labels)
    if (a !== b && (a.x < 249) === (b.x < 249) && a.y + a.dy[0] <= b.y + b.dy[0]) expect(a.y + a.dy.at(-1)! + 11, `${named(a)} over ${named(b)}`).toBeLessThanOrEqual(b.y + b.dy[0] + 1);
});

it("prints every line of a ring name whole, though the chart measures it wider than the pen did", () => {
  // The names are wrapped by a 4.5 px a character pen, then drawn by a chart that measures them wider.
  const spy = vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue({ font: "", measureText: (text: string) => ({ width: text.length * 4.5 }) } as unknown as CanvasRenderingContext2D);
  const built = sectorPie(view(), capabilities(), 385, undefined, 498);
  spy.mockReturnValue(null);
  const chart = echarts.init(null, null, { renderer: "svg", ssr: true, width: 498, height: built.h });
  chart.setOption({ ...built.opt, animation: false });
  const svg = chart.renderToSVGString();
  chart.dispose();
  spy.mockRestore();
  expect(svg).toContain("Coding");
  expect(svg).not.toContain("...");
});

it("never breaks a word on a phone: a slice whose name does not fit keeps its share alone", () => {
  const words = new Set(CAPABILITIES.flatMap(([name]) => name.split(" ")));
  const printed = ringLabels(326, 326).map(named).filter(Boolean);
  expect(printed.length).toBeGreaterThan(0);
  for (const name of printed) for (const word of name.split(" ")) expect(words, name).toContain(word);
});

it("leaves no slice wide enough for its share bare on a phone: a name the ring cannot stack clear gives way to the share", () => {
  // Eight sectors whose names a phone's ring cannot all stack: one of 18 tasks in 173 was drawn with neither.
  const crowded: [string, number][] = [["Computer & GUI Use", 45], ["Content Transformation", 37], ["Perception & Multimodal Understanding", 36],
    ["Coding & Software Maintenance", 34], ["Analysis & Reasoning", 18], ["Knowledge & Question Answering", 1], ["Communication & Support", 1], ["Data Analysis & Modeling", 1]];
  const shares = ringLabels(324, 324, crowded).map((label) => label.lines.join(" ").match(/[\d.]+%$/)![0]);
  expect(shares.filter((share) => parseFloat(share) >= 10).sort()).toEqual(["10%", "20%", "21%", "21%", "26%"]);
});

it("measures a ring name at the weight it prints, so no word breaks beside the ring", () => {
  // A bold face is wider than a normal one: 8 px a character here, against 6.
  const spy = vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockImplementation(() => {
    const pen = { font: "", measureText: (text: string) => ({ width: text.length * (pen.font.startsWith("600 ") ? 8 : 6) }) };
    return pen as unknown as CanvasRenderingContext2D;
  });
  try {
    const axis = tenSectors();
    [axis.terms[0].label, axis.terms[1].label] = ["Cybersecurity", "Math"];
    // In a 400 px box the ring's 100 px radius leaves each side 90 px: 13 characters are 78 px at 6 and 104 px at 8.
    const [series] = sectorPie(view(), axis, 320, undefined, 400).opt.series as Ring[];
    const at = (name: string) => series.data.find((d) => d.name === name)!.label.position;
    expect([at("Cybersecurity"), at("Math")]).toEqual([undefined, "outside"]);
  } finally { spy.mockRestore(); }
});

it("measures a ring name as drawn, a line break in it read as a space and a brace at its full width", () => {
  // A full-width brace prints wider than a half-width one: 30 px here, any other character 6.
  const spy = vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue({ font: "",
    measureText: (text: string) => ({ width: [...text].reduce((w, c) => w + ("｛｝".includes(c) ? 30 : 6), 0) }) } as unknown as CanvasRenderingContext2D);
  try {
    const axis = tenSectors();
    [axis.terms[0].label, axis.terms[1].label] = ["Security\nAnalysis", "{Scripts}"];
    // Each side has 90 px: raw, the first name is one 102 px word and the second 54 px; drawn, 48 px words and 102 px.
    const [series] = sectorPie(view(), axis, 320, undefined, 400).opt.series as Ring[];
    const at = (name: string) => series.data.find((d) => d.name === name)!.label.position;
    expect([at("Security\nAnalysis"), at("{Scripts}")]).toEqual(["outside", undefined]);
  } finally { spy.mockRestore(); }
});

it("prints a value under a millionth with its exponent, never as 0, beside values in the chart's places", () => {
  const counts = chartFmt("count", [1e-7, 2e-7]);
  expect([counts(1e-7), counts(2e-7), counts(0)]).toEqual(["1e-7", "2e-7", "0"]);
  const rates = chartFmt("percent", [3e-9, 0.25]);
  expect([rates(3e-9), rates(0.25)]).toEqual(["3e-7%", "25%"]);
  const bars = uprightFormat("fraction", [1e-7, 0.5], Infinity, T.mono);
  expect([bars(1e-7), bars(0.5)]).toEqual(["1e-7", "0.50"]);
});

it("names the biggest sectors of both axes whole, on a phone's ring and a 1024 px page's", () => {
  // The widest words' px as Chrome drew them on 2026-12-22 at 600 11px in the Arial-metric face; other words run 5.5 px a character.
  const widths: Record<string, number> = { "Cross-domain": 74, Cybersecurity: 73.4, Mathematics: 66.6, Maintenance: 66.6, Engineering: 63.6,
    Accounting: 60.5, Information: 60.5, Operations: 58.1, Computing: 58, Reasoning: 56.2 };
  const drawn = (text: string) => text.split(" ").reduce((sum, word) => sum + (widths[word] ?? word.length * 5.5), 3 * (text.split(" ").length - 1));
  const spy = vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue({ font: "", measureText: (text: string) => ({ width: drawn(text) }) } as unknown as CanvasRenderingContext2D);
  // Both axes of the 362-task board measured: the domains' five biggest end in a tie, so every one of the twelve is named.
  const domains: [string, number][] = [["Software & Computing", 66], ["General & Cross-domain", 29], ["Mathematics", 29], ["Finance & Accounting", 28],
    ["Natural Sciences", 27], ["Engineering", 27], ["Business & Operations", 27], ["Cybersecurity", 27], ["Health & Medicine", 26],
    ["Law & Public Policy", 26], ["Social Sciences", 26], ["Humanities & Creative Arts", 24]];
  const biggest: [string, number][] = [["Coding & Software Maintenance", 85], ["Analysis & Reasoning", 77], ["Data Analysis & Modeling", 49],
    ["Workflow Execution", 33], ["Research & Information Retrieval", 26], ["The rest", 92]];
  try {
    for (const size of [324, 320]) for (const [sectors, count] of [[domains, 12], [biggest, 5]] as const) {
      const [series] = sectorPie(view(), capabilities(sectors), size, undefined, size).opt.series as Ring[];
      expect(series.data.slice(0, count).map((d) => [d.name, d.label.position]), `${size}px`)
        .toEqual(sectors.slice(0, count).map(([name]) => [name, "outside"]));
    }
  } finally { spy.mockRestore(); }
});

// Review finding (these hues are not all 3:1 on the panel, as STA-1234's greys were) does not hold: STA-1504 asks for them
// back, a 2 px panel border parts the slices, and a printed name, share or hover card tells which is which.
it("colours no two slices alike up to the sixteen capabilities, none in a run group's bar colour, in both themes", () => {
  const v = view();
  const dark = { ...T, panel: "#21272d", bg: "#191f23", ink: "#edf3f7" };
  for (const T2 of [T, dark]) for (let n = 2; n <= 16; n++) for (const unlabelled of [0, 3]) {
    const axis = { ...capabilities(), unlabelled, terms: capabilities().terms.slice(0, n) };
    const [series] = sectorPie({ ...v, T: T2 }, axis, 320).opt.series as Ring[];
    const colours = series.data.map((d) => d.itemStyle.color);
    expect(new Set(colours).size, `${n} sectors, ${unlabelled} unlabelled`).toBe(colours.length);
    for (const c of colours.slice(0, n)) expect(PALETTE).not.toContain(c);
  }
});

it("keeps the hovered or picked slice and its share their own colours, only the slice growing", async () => {
  const built = sectorPie(view(), unnameable(), 320);
  const div = document.createElement("div");
  document.body.append(div);
  const chart = echarts.init(div, null, { renderer: "svg", width: 320, height: built.h });
  chart.setOption({ ...built.opt, animation: false });
  /** Every drawn shape's and text's fill and every outline, each sorted, as emphasis draws its slice last. */
  const drawn = () => {
    const els = [...div.querySelectorAll("path, text")];
    return { fills: els.map((el) => el.getAttribute("fill")).sort(), shapes: els.map((el) => el.getAttribute("d")).sort() };
  };
  const still = drawn();
  // The pick and a hover are both ECharts' highlight, as `EChart`'s `highlight` sends it; it is drawn on the next frame.
  chart.dispatchAction({ type: "highlight", seriesIndex: 0, dataIndex: 0 });
  await new Promise((done) => chart.on("rendered", done));
  const lit = drawn();
  chart.dispose();
  div.remove();
  expect(lit.fills).toEqual(still.fills);
  expect(lit.shapes).not.toEqual(still.shapes);
});

it("names the hovered slice's sector in a card with its definition, tasks and share, as the original pie did", () => {
  const v = view();
  const built = sectorPie(v, tenSectors(), 320, new Map([["domain|s1", "What s1 covers."]]));
  const tip = built.opt.tooltip as { formatter: (p: unknown) => string };
  const [series] = built.opt.series as Ring[];
  const card = tip.formatter({ data: series.data[1] });
  expect(card).toContain("s1");
  expect(card).toContain("What s1 covers.");
  expect(card).toMatch(/Tasks.*20/);
  expect(card).toMatch(/Share.*20%/);
});

it("sizes the card's row by run group count and width: the ring 28% of the row at any count, the bars thinning beside it", /** Fails if the ring beside the bars is not 28% of the row held to 320 to 472 px, or a row's slot, bar or scroll differs from the table. */ () => {
  // [groups, row width, beside, slot, bar, gap, ring, scrolls]; widths are the row's own, not the page's.
  const table = [
    [1, 390, 0, 64, 48, 16, 390, 0], [5, 390, 0, 64, 48, 16, 390, 0], [11, 390, 0, 38, 29, 9, 390, 1],
    [15, 390, 0, 38, 29, 9, 390, 1], [20, 390, 0, 38, 29, 9, 390, 1], [30, 390, 0, 38, 29, 9, 390, 1],
    [1, 1024, 1, 64, 48, 16, 320, 0], [5, 1024, 1, 64, 48, 16, 320, 0], [11, 1024, 1, 58, 44, 14, 320, 0],
    [15, 1024, 1, 43, 32, 11, 320, 0], [20, 1024, 1, 38, 29, 9, 320, 1], [30, 1024, 1, 38, 29, 9, 320, 1],
    [1, 1440, 1, 64, 48, 16, 403, 0], [5, 1440, 1, 64, 48, 16, 403, 0], [11, 1440, 1, 64, 48, 16, 403, 0],
    [15, 1440, 1, 64, 48, 16, 403, 0], [20, 1440, 1, 49, 37, 12, 403, 0], [30, 1440, 1, 38, 29, 9, 403, 1],
    [1, 1920, 1, 64, 48, 16, 472, 0], [5, 1920, 1, 64, 48, 16, 472, 0], [11, 1920, 1, 64, 48, 16, 472, 0],
    [15, 1920, 1, 64, 48, 16, 472, 0], [20, 1920, 1, 64, 48, 16, 472, 0], [30, 1920, 1, 46, 35, 11, 472, 0],
  ];
  for (const [n, width, ...want] of table) {
    const f = rowFit(n, width);
    expect([n, width, Number(f.beside), f.slot, f.bar, f.gap, f.ring, Number(f.scrolls)]).toEqual([n, width, ...want]);
    // Beside the ring the bars take the room the ring and the 40 px gap leave, scrolling past it; stacked on a phone,
    // each takes the row's width or less.
    expect(f.chart).toBe(n * f.slot + 16);
    expect(f.bars).toBe(Math.min(f.chart, f.beside ? width - 40 - f.ring : width));
    if (f.beside) expect(f.ring).toBe(Math.min(472, Math.max(320, Math.round(width * 0.28))));
    else expect(f.ring).toBeLessThanOrEqual(width);
  }
  // A 1440 px page's row is 1376 px wide: 20 run groups fit unscrolled at 46 px a slot beside its 385 px ring.
  expect(rowFit(20, 1376)).toMatchObject({ slot: 46, bar: 35, gap: 11, ring: 385, scrolls: false });
  expect(rowFit(11, 1376)).toMatchObject({ slot: 64, bar: 48, gap: 16, ring: 385, scrolls: false });
  // With no ring the bars measure their slots against the whole row. A notice in the bars' place keeps the ring at 28% of the
  // row beside it; with no bars and no notice the ring stands alone at its largest, as the public page's does.
  expect(rowFit(30, 1440, { ringed: false })).toMatchObject({ beside: false, slot: 47, ring: 0, scrolls: false });
  expect(rowFit(0, 1440, { notice: true })).toMatchObject({ beside: true, bars: 0, chart: 0, ring: 403 });
  expect(rowFit(0, 1440)).toMatchObject({ beside: false, bars: 0, chart: 0, ring: 472 });
  expect(rowFit(0, 390)).toMatchObject({ beside: false, ring: 390 });
});

it("gives the bars the widest slot whose bars and lean fit their room in every layout, scrolling only at 38 px slots", /** Fails if bars scroll above 38 px slots, or take a slot under 64 px while a slot 1 px wider would still fit. */ () => {
  /** *n* names of 10 characters, but one of *long* characters at *at*, left to right. */
  const names = (n: number, at: number, long: number) => Array.from({ length: n }, (_, i) => (i === at ? long : 10));
  /** How far names *chars* long lean past the plot's 8 px left side at *slot* px slots: each reaches left of its tick sin 20 deg
      of its run (7 px a character) and cos 20 deg of one of its two 13 px lines, and tick i sits (i + 0.5) slots in. */
  const leanAt = (chars: number[], slot: number) => Math.max(0, Math.ceil(Math.max(0, ...chars.map((c, i) => Math.sin(Math.PI / 9) * c * 7 + Math.cos(Math.PI / 9) * 13 - slot * (i + 0.5))) - 8));
  let checked = 0, stacked = 0;
  for (const width of [390, 600, 700, 800, 1024, 1376, 1920]) for (const ringed of [true, false]) for (const n of [1, 3, 5, 8, 10, 12, 15, 20, 30]) for (const [at, long] of [[0, 10], [0, 60], [2, 80], [4, 120]]) {
    const chars = names(n, at, long);
    const fit = rowFit(n, width, { ringed, chars });
    const where = `${width} px, ${ringed ? "ringed" : "no ring"}, ${n} groups, a ${long}-character name at ${at}`;
    // Stacked or ringless the bars have the whole row; beside the ring, the row less the ring and the gap.
    const room = fit.beside ? width - fit.ring - 40 : width;
    if (fit.scrolls) expect(fit.slot, where).toBe(38);
    // Under 64 px, a slot 1 px wider would overflow the room: its n slots, the plot's 16 px of sides and its names' lean.
    else if (fit.slot < 64) expect(n * (fit.slot + 1) + 16 + leanAt(chars, fit.slot + 1), where).toBeGreaterThan(room);
    checked++;
    if (!fit.beside) stacked++;
  }
  expect(checked).toBeGreaterThan(400);
  expect(stacked).toBeGreaterThan(100);
});

it("thins bars beside a ring to leave its names room, and never into scrolling", () => {
  // Sixteen bars in a 1440 px page's card: the ring's 380 px and 120 px more for the names, the bars at 50 px slots.
  const [wide, named] = [rowFit(16, 1358), rowFit(16, 1358, { spare: 120 })];
  expect([wide.slot, named.slot, named.ring, named.scrolls]).toEqual([57, 50, wide.ring, false]);
  expect(1358 - named.bars - 40).toBeGreaterThanOrEqual(wide.ring + 120);
  // A narrower card's bars stop thinning at the least slot that still fits, and a stacked ring takes none of theirs.
  expect(rowFit(15, 1024, { spare: 120 })).toMatchObject({ slot: 38, scrolls: false });
  expect(rowFit(5, 390, { spare: 120 })).toEqual(rowFit(5, 390));
});

it("fits sixteen leaning names in a 662 px frame, thinning below 40 px slots rather than scrolling", () => {
  // At a 40 px floor these bars needed 672 px, so a 1440 px page's card scrolled by a few pixels.
  expect(rowFit(16, 662, { ringed: false, chars: Array(16).fill(13) })).toMatchObject({ slot: 39, chart: 656, scrolls: false });
});

it("reserves a leaning name's reach left of the bars out of the bars' room, never out of the ring", /** Fails if a leaning name's reach comes out of the ring instead of the bars' room, or neighbouring names touch. */ () => {
  // A 31 character name first reaches sin 20 deg of its 232 px plus cos 20 deg of half its line left of its tick: 86 px,
  // past the first half slot and the plot's 8 px side by 46 px at 64 px slots, and by 57 px at 43 px slots.
  const long = [31, 20, 20, 20, 20, 20, 20, 20, 20, 20, 20];
  expect(rowFit(11, 1374, { chars: long })).toMatchObject({ slot: 64, bar: 48, lean: 47, chart: 11 * 64 + 16 + 47, bars: 767, ring: 385, scrolls: false });
  const twenty = [31, 31, ...Array(18).fill(20)];
  expect(rowFit(20, 1374)).toMatchObject({ slot: 46, ring: 385, scrolls: false });
  expect(rowFit(20, 1374, { chars: twenty })).toMatchObject({ slot: 43, lean: 57, chart: 20 * 43 + 16 + 57, bars: 933, ring: 385, scrolls: false });
  // Stacked on a phone the bars keep the row's width and scroll; a name that ends past the first slots adds nothing.
  expect(rowFit(11, 390, { chars: long })).toMatchObject({ beside: false, slot: 38, lean: 60, bars: 390, ring: 390, scrolls: true });
  expect(rowFit(11, 1374, { chars: [6, 6, 6, 6, 6, 6, 6, 6, 6, 6, 31] })).toMatchObject({ lean: 0, chart: 11 * 64 + 16 });
  // Neighbouring names lie slot x cos 20 deg apart across their lines: past their two 13 px lines by 9 px or more at every fit.
  for (const [n, width] of [[11, 1374], [15, 1374], [20, 1374], [11, 390], [30, 390]])
    expect(rowFit(n, width).slot * Math.cos(Math.PI / 9) - 26).toBeGreaterThan(9);
});

it("keeps the whole of a first name's two lines inside the chart's left edge, with under 1 px to spare", /** Fails if the lean leaves out a printed line or counts anything that is not drawn. */ () => {
  // Turned 70 deg about its tick, half a slot into the plot, a name's far corner is sin 20 deg of its run (7 px a character)
  // and cos 20 deg of one 13 px line to the left.
  for (let chars = 12; chars <= 80; chars++) {
    const fit = rowFit(11, 1374, { chars: [chars, ...Array(10).fill(10)] });
    const corner = 8 + fit.lean + fit.slot / 2 - Math.sin(Math.PI / 9) * chars * 7 - Math.cos(Math.PI / 9) * 13;
    expect(corner, `${chars} characters`).toBeGreaterThanOrEqual(0);
    expect(corner, `${chars} characters`).toBeLessThan(1);
  }
});

it("keeps the ring's size beside the bars however far a long name leans, the bars scrolling instead", /** Fails if a long first name shrinks or stacks the ring: its lean must come out of the bars' room, which then scrolls. */ () => {
  for (const n of [8, 10]) for (const width of [680, 800, 1024]) for (const first of [60, 80, 150, 200]) {
    const f = rowFit(n, width, { chars: [first, ...Array(n - 1).fill(20)] });
    expect([n, width, first, f.beside, f.ring, f.bars, f.scrolls]).toEqual([n, width, first, true, 320, Math.min(f.chart, width - 360), f.chart > width - 360]);
  }
  // A 150 character first name took the ring to -23 px beside eight bars in a 680 px row; the ring now keeps 320 px.
  expect(rowFit(8, 680, { chars: [150, ...Array(7).fill(20)] })).toMatchObject({ beside: true, ring: 320, bars: 320, scrolls: true });
  // At a 1374 px row the ring keeps 385 px beside 11 run groups and beside 20 with two 31 character names.
  expect(rowFit(11, 1374, { chars: [31, ...Array(10).fill(20)] })).toMatchObject({ beside: true, ring: 385 });
  expect(rowFit(20, 1374, { chars: [31, 31, ...Array(18).fill(20)] })).toMatchObject({ beside: true, ring: 385 });
});
