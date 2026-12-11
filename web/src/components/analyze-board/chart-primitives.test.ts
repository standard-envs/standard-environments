import { expect, it } from "vitest";
import { boardSchema } from "@/data/analyze-board";
import { buildModel } from "./board-model";
import { contrast, SECTOR_HUES, SECTOR_SECOND_STEPS } from "./board-theme";
import { rowFit, sectorPie, uprightBarOption, type SectorAxis, type View } from "./chart-primitives";
import stored from "./fixtures/stored-board.json";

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
type Ring = { type: string; radius: string[]; startAngle: number; minShowLabelAngle: number; labelLayout: { hideOverlap: boolean };
  label: { show: boolean; position: string; formatter: (p: { value: number }) => string; textBorderColor?: string; textBorderWidth?: number };
  data: { name: string; value: number; cfg?: string; itemStyle: { color: string; decal?: unknown; borderWidth?: number } }[] };

it("draws every sector of an axis as a solid slice of a ring in the board's order: the eight hues, then their second steps", () => {
  const v = view();
  const [series] = sectorPie(v, tenSectors(), 320).opt.series as Ring[];
  expect(series.data.map((d) => d.name)).toEqual([...Array.from({ length: 10 }, (_, i) => `s${i}`), "No label"]);
  expect(series.data.map((d) => d.itemStyle.color)).toEqual([...SECTOR_HUES.light, SECTOR_SECOND_STEPS.light[1], SECTOR_SECOND_STEPS.light[3], T.grey]);
  expect(series.data.every((d) => d.itemStyle.decal === undefined)).toBe(true);
  // Sixteen sectors, the most the taxonomy has on a ring axis (capability), get sixteen different colours in each theme.
  const sixteen = { ...tenSectors(), unlabelled: 0, terms: Array.from({ length: 16 }, (_, i) => ({ key: `s${i}`, label: `s${i}`, tasks: 16 - i, thin: false, task_keys: [] })) };
  for (const T2 of [T, { ...T, panel: "#1f2329" }]) {
    const colours = (sectorPie({ ...v, T: T2 }, sixteen, 320).opt.series as Ring[])[0].data.map((d) => d.itemStyle.color);
    expect(new Set(colours).size).toBe(16);
  }
  // A slice is no click target, so it carries no key and no slice is outlined as a pick.
  expect(series.data.every((d) => d.cfg === undefined && d.itemStyle.borderWidth === undefined)).toBe(true);
});

it("draws the ring at the size it is given with each slice's share on it, leaving a label off a slice too narrow to hold it", () => {
  const v = view();
  const built = sectorPie(v, tenSectors(), 480);
  const [series] = built.opt.series as Ring[];
  expect(built.h).toBe(480);
  expect([series.type, series.radius, series.startAngle, series.label.show, series.label.position]).toEqual(["pie", ["56%", "88%"], 90, true, "inside"]);
  // 40 of the axis's 100 tasks, as the slice's own label.
  expect(series.label.formatter({ value: 40 })).toBe("40%");
  // Solid slices need no outline round their labels.
  expect([series.label.textBorderColor, series.label.textBorderWidth]).toEqual([undefined, undefined]);
  expect(series.labelLayout.hideOverlap).toBe(true);
  // The angle a label needs falls as the ring grows, since the same label spans less of a wider arc.
  const small = (sectorPie(v, tenSectors(), 240).opt.series as Ring[])[0].minShowLabelAngle;
  expect(series.minShowLabelAngle).toBeGreaterThan(0);
  expect(small).toBeCloseTo(series.minShowLabelAngle * 2, 5);
});

it("prints each slice's share in whichever of the text colour and the darker background reads better on it, in both themes", () => {
  const v = view();
  // The app's page, panel and text tokens as the canvas resolves them, light then dark: the dark page is darker than its
  // panel, so it is the dark theme's dark candidate; the light page is white, lighter than the panel, so the panel stays.
  const themes = [{ ...T, bg: "rgb(255,255,255)", panel: "rgb(252,253,254)", ink: "rgb(13,24,36)", grey: "rgba(91,107,122,0.4)" },
    { ...T, bg: "rgb(25,31,35)", panel: "rgb(33,40,46)", ink: "rgb(237,243,247)", grey: "rgba(150,163,175,0.4)" }];
  const deep = [themes[0].panel, themes[1].bg];
  const sixteen = { ...tenSectors(), terms: Array.from({ length: 16 }, (_, i) => ({ key: `s${i}`, label: `s${i}`, tasks: 16 - i, thin: false, task_keys: [] })) };
  themes.forEach((T2, t) => {
    const [series] = sectorPie({ ...v, T: T2 }, sixteen, 320).opt.series as Ring[];
    for (const d of series.data) {
      const ink = (d as { label?: { color?: string } }).label?.color ?? "";
      const other = ink === deep[t] ? T2.ink : deep[t];
      expect([deep[t], T2.ink]).toContain(ink);
      expect(contrast(ink, d.itemStyle.color, T2.panel)).toBeGreaterThanOrEqual(contrast(other, d.itemStyle.color, T2.panel));
    }
  });
  // The dark theme's pale blue second step (#92c1fd) takes the page colour, not the panel's.
  const [dark] = sectorPie({ ...v, T: themes[1] }, sixteen, 320).opt.series as Ring[];
  expect((dark.data[8] as { label?: { color?: string } }).label?.color).toBe(themes[1].bg);
  // Amber (#eda100) took white ink at about 2.2:1 before; dark text reads on it.
  const [light] = sectorPie({ ...v, T: themes[0] }, sixteen, 320).opt.series as Ring[];
  expect((light.data[3] as { label?: { color?: string } }).label?.color).toBe(themes[0].ink);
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
    [1, 390, 0, 64, 48, 16, 390, 0], [5, 390, 0, 64, 48, 16, 390, 0], [11, 390, 0, 40, 30, 10, 390, 1],
    [15, 390, 0, 40, 30, 10, 390, 1], [20, 390, 0, 40, 30, 10, 390, 1], [30, 390, 0, 40, 30, 10, 390, 1],
    [1, 1024, 1, 64, 48, 16, 320, 0], [5, 1024, 1, 64, 48, 16, 320, 0], [11, 1024, 1, 58, 44, 14, 320, 0],
    [15, 1024, 1, 43, 32, 11, 320, 0], [20, 1024, 1, 40, 30, 10, 320, 1], [30, 1024, 1, 40, 30, 10, 320, 1],
    [1, 1440, 1, 64, 48, 16, 403, 0], [5, 1440, 1, 64, 48, 16, 403, 0], [11, 1440, 1, 64, 48, 16, 403, 0],
    [15, 1440, 1, 64, 48, 16, 403, 0], [20, 1440, 1, 49, 37, 12, 403, 0], [30, 1440, 1, 40, 30, 10, 403, 1],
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

it("gives the bars the widest slot whose bars and lean fit their room in every layout, scrolling only at 40 px slots", /** Fails if bars scroll above 40 px slots, or take a slot under 64 px while a slot 1 px wider would still fit. */ () => {
  /** *n* names of 10 characters, but one of *long* characters at *at*, left to right. */
  const names = (n: number, at: number, long: number) => Array.from({ length: n }, (_, i) => (i === at ? long : 10));
  /** How far names *chars* long lean past the plot's 8 px left side at *slot* px slots: each reaches left of its tick sin 20 deg
      of its run (7 px a character plus 15 px) and cos 20 deg of half its 14 px line, and tick i sits (i + 0.5) slots in. */
  const leanAt = (chars: number[], slot: number) => Math.max(0, Math.ceil(Math.max(0, ...chars.map((c, i) => Math.sin(Math.PI / 9) * (c * 7 + 15) + Math.cos(Math.PI / 9) * 7 - slot * (i + 0.5))) - 8));
  let checked = 0, stacked = 0;
  for (const width of [390, 600, 700, 800, 1024, 1376, 1920]) for (const ringed of [true, false]) for (const n of [1, 3, 5, 8, 10, 12, 15, 20, 30]) for (const [at, long] of [[0, 10], [0, 60], [2, 80], [4, 120]]) {
    const chars = names(n, at, long);
    const fit = rowFit(n, width, { ringed, chars });
    const where = `${width} px, ${ringed ? "ringed" : "no ring"}, ${n} groups, a ${long}-character name at ${at}`;
    // Stacked or ringless the bars have the whole row; beside the ring, the row less the ring and the gap.
    const room = fit.beside ? width - fit.ring - 40 : width;
    if (fit.scrolls) expect(fit.slot, where).toBe(40);
    // Under 64 px, a slot 1 px wider would overflow the room: its n slots, the plot's 16 px of sides and its names' lean.
    else if (fit.slot < 64) expect(n * (fit.slot + 1) + 16 + leanAt(chars, fit.slot + 1), where).toBeGreaterThan(room);
    checked++;
    if (!fit.beside) stacked++;
  }
  expect(checked).toBeGreaterThan(400);
  expect(stacked).toBeGreaterThan(100);
});

it("reserves a leaning name's reach left of the bars out of the bars' room, never out of the ring", /** Fails if a leaning name's reach comes out of the ring instead of the bars' room, or neighbouring names touch. */ () => {
  // A 31 character name first reaches sin 20 deg of its 232 px plus cos 20 deg of half its line left of its tick: 86 px,
  // past the first half slot and the plot's 8 px side by 46 px at 64 px slots, and by 57 px at 43 px slots.
  const long = [31, 20, 20, 20, 20, 20, 20, 20, 20, 20, 20];
  expect(rowFit(11, 1374, { chars: long })).toMatchObject({ slot: 64, bar: 48, lean: 46, chart: 11 * 64 + 16 + 46, bars: 766, ring: 385, scrolls: false });
  const twenty = [31, 31, ...Array(18).fill(20)];
  expect(rowFit(20, 1374)).toMatchObject({ slot: 46, ring: 385, scrolls: false });
  expect(rowFit(20, 1374, { chars: twenty })).toMatchObject({ slot: 43, lean: 57, chart: 20 * 43 + 16 + 57, bars: 933, ring: 385, scrolls: false });
  // Stacked on a phone the bars keep the row's width and scroll; a name that ends past the first slots adds nothing.
  expect(rowFit(11, 390, { chars: long })).toMatchObject({ beside: false, slot: 40, lean: 58, bars: 390, ring: 390, scrolls: true });
  expect(rowFit(11, 1374, { chars: [6, 6, 6, 6, 6, 6, 6, 6, 6, 6, 31] })).toMatchObject({ lean: 0, chart: 11 * 64 + 16 });
  // Neighbouring names lie slot x cos 20 deg apart across their lines: past their 14 px line by 20 px or more at every fit.
  for (const [n, width] of [[11, 1374], [15, 1374], [20, 1374], [11, 390], [30, 390]])
    expect(rowFit(n, width).slot * Math.cos(Math.PI / 9) - 14).toBeGreaterThan(20);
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

it("forwards xAxisTooltip, missing lineup keys, and per-bar tip formatter directly through uprightBarOption", () => {
  const v = view();
  const [first, second] = v.m.ids;
  const xAxisTooltip = { show: true, formatter: (p: { value: string }) => `axis:${p.value}` };
  const built = uprightBarOption(v, [{ config: first, value: 0.75 }], {
    unit: "fraction", bounded: true, fit: (n, chars) => rowFit(n, 1440, { ringed: false, chars }),
    missing: second ? [second] : [], xAxisTooltip, tip: (i) => `bar:${i}`,
  });
  const xAxis = built.opt.xAxis as { tooltip: typeof xAxisTooltip };
  const tooltip = built.opt.tooltip as { formatter: (p: { dataIndex: number }) => string };
  expect(xAxis.tooltip).toBe(xAxisTooltip);
  expect(xAxis.tooltip.formatter({ value: v.m.label[first] })).toBe(`axis:${v.m.label[first]}`);
  expect(tooltip.formatter({ dataIndex: 0 })).toBe("bar:0");
  expect(built.missing).toEqual(second ? [second] : []);
});
