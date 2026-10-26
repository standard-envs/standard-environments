// Writes public/favicon.svg from the app's brand mark, so the public site and the app share one icon.
import { readFileSync, writeFileSync } from "node:fs";
import { fileURLToPath } from "node:url";

export const MARK = new URL("../../web/src/components/brand-mark.tsx", import.meta.url);
const SIZE = 64;

/** The first capture of `pattern` in brand-mark.tsx; throws when the mark no longer has it. */
function need(mark, pattern, name) {
  const match = mark.match(pattern);
  if (!match) throw new Error(`brand-mark.tsx no longer has ${name}`);
  return match[1];
}

/** The 64 px SVG that BrandMark draws, built from brand-mark.tsx's source text. */
export function faviconSvg(mark) {
  const start = mark.indexOf("BOXES_PATHS");
  const paths = [...mark.slice(start, mark.indexOf("];", start)).matchAll(/"([^"]+)"/g)].map((m) => m[1]);
  if (start < 0 || paths.length === 0) throw new Error("brand-mark.tsx no longer has BOXES_PATHS");
  const radius = SIZE * Number(need(mark, /borderRadius: size \* ([\d.]+)/, "the tile radius"));
  const border = SIZE / Number(need(mark, /\$\{size \/ ([\d.]+)\}px/, "the border width"));
  const glyph = SIZE * Number(need(mark, /width=\{size \* ([\d.]+)\}/, "the glyph size"));
  const grid = Number(need(mark, /viewBox="0 0 ([\d.]+) [\d.]+"/, "the glyph grid"));
  const n = (x) => Number(x.toFixed(4));
  const offset = n((SIZE - glyph) / 2);
  return [
    `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 ${SIZE} ${SIZE}">`,
    "  <!-- Generated from web/src/components/brand-mark.tsx by landing/scripts/brand-favicon.mjs; do not edit. -->",
    `  <rect x="${n(border / 2)}" y="${n(border / 2)}" width="${n(SIZE - border)}" height="${n(SIZE - border)}"` +
      ` rx="${n(radius - border / 2)}" fill="${need(mark, /background: "(#[0-9a-f]{6})"/i, "the tile colour")}"` +
      ` stroke="${need(mark, /px solid (#[0-9a-f]{6})/i, "the border colour")}" stroke-width="${n(border)}"/>`,
    `  <g transform="translate(${offset} ${offset}) scale(${n(glyph / grid)})" fill="none"` +
      ` stroke="${need(mark, /stroke="(#[0-9a-f]{6})"/i, "the glyph colour")}"` +
      ` stroke-width="${need(mark, /strokeWidth=\{([\d.]+)\}/, "the glyph stroke width")}"` +
      ` stroke-linecap="${need(mark, /strokeLinecap="(\w+)"/, "the line cap")}"` +
      ` stroke-linejoin="${need(mark, /strokeLinejoin="(\w+)"/, "the line join")}">`,
    ...paths.map((d) => `    <path d="${d}"/>`),
    "  </g>",
    "</svg>",
    "",
  ].join("\n");
}

if (process.argv[1] === fileURLToPath(import.meta.url)) {
  writeFileSync(new URL("../public/favicon.svg", import.meta.url), faviconSvg(readFileSync(MARK, "utf8")));
}
