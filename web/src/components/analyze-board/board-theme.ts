/** Chart colours resolved from the app's theme tokens, as rgb the chart library can blend. */
export interface Theme { ink: string; muted: string; rule: string; panel: string; grey: string; dot: string; font: string; mono: string }

/** Twenty distinct series colours, one per lineup position. */
export const PALETTE = ["#3fa7d6", "#7cbf4e", "#e07a9b", "#8f7be0", "#ef9a5f", "#2fae94", "#d9a92e", "#2770a0", "#4f8a2c", "#b04e72",
  "#6553b8", "#c46d33", "#1f7f6c", "#a77d12", "#6b7f95", "#c2649a", "#5a9bd4", "#8aa33a", "#d27a5c", "#7d6ab0"];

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

/** The current theme's chart colours and fonts, read from the root element. */
export function readTheme(): Theme {
  const cs = getComputedStyle(document.documentElement);
  const canvas = document.createElement("canvas");
  canvas.width = canvas.height = 1;
  const ctx = canvas.getContext("2d", { willReadFrequently: true });
  /** A CSS colour token as RGB, or the fallback when the page does not set it. */
  const token = (name: string, fallback: string) => toRgb(cs.getPropertyValue(name).trim() || fallback, ctx);
  const muted = token("--muted", "#5b6b7a");
  return {
    ink: token("--text", "#1b2733"), muted, rule: token("--border-soft", "#d9dee4"), panel: token("--panel", "#ffffff"),
    grey: alpha(muted, 0.4), dot: alpha(muted, 0.75),
    font: cs.getPropertyValue("--sans").trim() || "system-ui, sans-serif", mono: cs.getPropertyValue("--mono").trim() || "ui-monospace, monospace",
  };
}
