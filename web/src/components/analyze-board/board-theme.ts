/** Chart colours resolved from the app's theme tokens, as rgb the chart library can blend. */
export interface Theme { chart?: string[]; ink: string; muted: string; rule: string; panel: string; bg: string; grey: string; dot: string; font: string; mono: string }

/** Twenty distinct series colours, one per lineup position. */
export const PALETTE = ["#3fa7d6", "#7cbf4e", "#e07a9b", "#8f7be0", "#ef9a5f", "#2fae94", "#d9a92e", "#2770a0", "#4f8a2c", "#b04e72",
  "#6553b8", "#c46d33", "#1f7f6c", "#a77d12", "#6b7f95", "#c2649a", "#5a9bd4", "#8aa33a", "#d27a5c", "#7d6ab0"];

/** Eight sector hues per theme, the charting skill's reference palette in its validated order, checked against the
    app's panels (2026-11-06); a pie slice takes the hue of its place, so neighbouring slices are validated pairs. */
export const SECTOR_HUES = {
  light: ["#2a78d6", "#eb6834", "#1baf7a", "#eda100", "#e87ba4", "#008300", "#6250d6", "#e34948"],
  dark: ["#3987e5", "#d95926", "#199e70", "#c98500", "#d55181", "#008300", "#9085e9", "#e66767"],
};
/** A second lightness step of each sector hue for slices nine to sixteen, the landing lane's bar steps: each sits ΔE 15 or
    more (OKLab ×100) from its own hue by the dataviz validator, so the taxonomy's 16 capabilities all differ. */
export const SECTOR_SECOND_STEPS = {
  light: ["#184276", "#812c04", "#006745", "#956a25", "#b10463", "#005200", "#8d85ff", "#ac011a"],
  dark: ["#92c1fd", "#feb094", "#20f3ad", "#8a5d17", "#fc8caf", "#3cc637", "#6a49de", "#a24c4b"],
};
/** The order the second steps take slots nine to sixteen, on the app's ring and the landing's ring and bars: neighbours stay
    ΔE 15 apart, and 8 under colour blindness, on every ring of 9 to 16 slices but 15 (none of the 40,320 orders holds all). */
export const SECTOR_STEP_ORDER = [1, 3, 4, 5, 0, 2, 6, 7];

/** The stacked cards' greys and search blue per theme, each 3:1 or more on its panel. */
const STACK_FILLS = {
  light: { setup: "#8b939e", agentSetup: "#56616e", other: "#8b939e", void: "#56616e", search: "#1f6a93" },
  dark: { setup: "#d7dce2", agentSetup: "#a9b4c2", other: "#d7dce2", void: "#d7dce2", search: "#a9d8ee" },
};
/** The stacked cards' theme-stepped fills on *T*'s panel. */
export const stackFills = (T: Theme) => STACK_FILLS[isDark(T) ? "dark" : "light"];

/** *color* (hex, short hex, rgb or rgba) as red, green and blue from 0 to 255; an rgba colour is laid over *under*. */
function rgbOf(color: string, under = "#ffffff"): [number, number, number] {
  // A short hex (#fff) doubles each digit to its long form.
  const hex = color.length === 4 ? color.slice(1).split("").map((c) => c + c).join("") : color.slice(1);
  const n = color.startsWith("#") ? parseInt(hex, 16) : NaN;
  if (!Number.isNaN(n)) return [n >> 16, (n >> 8) & 255, n & 255];
  // Review finding (oklch tokens parsed as rgb channels) does not hold: readTheme's `token` paints every token through
  // `toRgb`'s canvas first, so the live page hands this rgb(25,31,35), never its computed lab() or oklch() strings.
  const [r, g, b, a = 1] = (color.match(/[\d.]+/g) ?? ["255", "255", "255"]).map(Number);
  const base = a < 1 ? rgbOf(under) : [0, 0, 0];
  return [r, g, b].map((c, i) => c * a + base[i] * (1 - a)) as [number, number, number];
}

/** Whether *T* is a dark theme, from how light its panel is. */
export function isDark(T: Theme): boolean {
  const [r, g, b] = rgbOf(T.panel ?? "#ffffff");
  return 0.2126 * r + 0.7152 * g + 0.0722 * b < 128;
}

/** *color*'s relative luminance as WCAG works it out, an rgba colour laid over *under*. */
function luminance(color: string, under?: string): number {
  return rgbOf(color, under).map((c) => c / 255).map((c) => (c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4))
    .reduce((sum, c, i) => sum + c * [0.2126, 0.7152, 0.0722][i], 0);
}

/** The WCAG contrast ratio of *ink* on *fill*, from 1 to 21; a translucent fill is laid over *under*. */
export function contrast(ink: string, fill: string, under?: string): number {
  const [hi, lo] = [luminance(ink, under), luminance(fill, under)].sort((a, b) => b - a);
  return (hi + 0.05) / (lo + 0.05);
}

/** Whichever of *inks* has the higher contrast on *fill*, a translucent fill laid over *under*. */
export function inkOn(fill: string, inks: readonly string[], under?: string): string {
  return inks.reduce((best, ink) => (contrast(ink, fill, under) > contrast(best, fill, under) ? ink : best));
}

/** *hex* or rgb(...) at opacity *a*. */
export function alpha(color: string, a: number): string {
  if (color.startsWith("#")) {
    const n = parseInt(color.slice(1), 16);
    return `rgba(${n >> 16},${(n >> 8) & 255},${n & 255},${a})`;
  }
  const [r, g, b] = color.match(/[\d.]+/g) ?? ["0", "0", "0"];
  return `rgba(${r},${g},${b},${a})`;
}

/** A CSS colour (oklch included) as rgb, by painting it on a one-pixel canvas. */
function toRgb(css: string, ctx: CanvasRenderingContext2D | null): string {
  if (!ctx) return css;
  ctx.clearRect(0, 0, 1, 1);
  ctx.fillStyle = css;
  ctx.fillRect(0, 0, 1, 1);
  const [r, g, b] = ctx.getImageData(0, 0, 1, 1).data;
  return `rgb(${r},${g},${b})`;
}

/** Chart tokens in paper order, with existing series colours for fixtures without CSS. */
const chartDefaults = [PALETTE[0], PALETTE[5], PALETTE[1], PALETTE[2], PALETTE[4], PALETTE[3], PALETTE[6]];

/** The paper card's series colour at a one-based CSS token number. */
export const chartColor = (theme: Theme, number: number) => (theme.chart ?? chartDefaults)[number - 1];

/** Read the chart colours and fonts where the board sets its light theme. */
export function readTheme(element?: HTMLElement): Theme {
  const cs = element && getComputedStyle(element);
  const canvas = element?.ownerDocument.createElement("canvas");
  if (canvas) canvas.width = canvas.height = 1;
  const ctx = canvas?.getContext("2d", { willReadFrequently: true }) ?? null;
  /** A CSS colour token as RGB, or the fallback when the page does not set it. */
  const token = (name: string, fallback: string) => toRgb(cs?.getPropertyValue(name).trim() || fallback, ctx);
  const muted = token("--muted", "#5b6b7a");
  return {
    chart: chartDefaults.map((fallback, i) => token(`--chart-${i + 1}`, fallback)),
    ink: token("--text", "#1b2733"), muted, rule: token("--border-soft", "#d9dee4"), panel: token("--panel", "#ffffff"),
    bg: token("--bg", "#ffffff"), grey: alpha(muted, 0.4), dot: alpha(muted, 0.75),
    font: cs?.getPropertyValue("--sans").trim() || "system-ui, sans-serif", mono: cs?.getPropertyValue("--mono").trim() || "ui-monospace, monospace",
  };
}
