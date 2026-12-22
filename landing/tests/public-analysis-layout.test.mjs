// The public Benchmarks page's Analysis row as `analysisLayout` sizes it: the ring, the bars' slots, the heights and the names' lean.
import assert from "node:assert/strict";
import { test } from "node:test";
import { analysisLayout, longestName } from "../src/lib/public-benchmark/analysis.ts";
import { ROW } from "./analysis-page.mjs";

/** The names' lean off upright, in radians. */
const LEAN = 20 * Math.PI / 180;

test("the row's sizing: every slot is 38 to 64px, a bar three-quarters of it, and the bars frame fits the row beside the ring", /** Fails if a slot falls outside 38 to 64px, a bar is not three-quarters of its slot, unscrolled bars overflow their frame, or more rows resize the ring. */ () => {
  for (const [page, width] of Object.entries(ROW)) {
    let last = null;
    for (const rows of [1, 5, 11, 13, 20, 30]) {
      const at = `${page}px, ${rows} rows`;
      const layout = analysisLayout(width, rows);
      assert.ok(layout.slot >= 38 && layout.slot <= 64, `${at}: slot ${layout.slot}`);
      assert.equal(layout.bar, Math.round(layout.slot * 0.75), at);
      assert.equal(layout.barsWidth, rows * layout.slot + 16, at);
      assert.equal(layout.frameWidth, Math.min(layout.barsWidth, layout.stacked ? width : width - 40 - layout.ring), at);
      assert.ok(layout.barsWidth <= layout.frameWidth || layout.slot === 38, `${at}: only bars at the 38px floor scroll`);
      if (layout.stacked) assert.equal(layout.ring, Math.min(width, 460), at);
      else assert.ok(layout.ring >= 320 && layout.ring <= 460, `${at}: ring ${layout.ring}`);
      if (last) {
        assert.ok(layout.slot <= last.slot, `${at}: more rows never widen a slot`);
        assert.equal(layout.ring, last.ring, `${at}: more rows never resize the ring`);
      }
      last = layout;
    }
  }
});

test("the ring beside the bars keeps one size at any number of bars, 28% of the row from 320 to 460px, and the bars thin instead", /** Fails if the ring beside the bars changes size with the bar count, or is not 28% of the row held to 320 to 460px. */ () => {
  for (const width of [700, 880, 1000, 1254, 1500, 1700, 2000]) {
    const rings = new Set([1, 2, 5, 11, 13, 20, 30, 60].map(/** The ring beside *rows* bars. */ rows => analysisLayout(width, rows).ring));
    assert.deepEqual([...rings], [Math.min(460, Math.max(320, Math.round(width * 0.28)))], `${width}px`);
  }
  // At the 1440px page's row, 13 bars thin to 55px slots to leave the ring's names 120px, 20 to the 38px floor, and 30 scroll.
  assert.deepEqual([13, 20, 30].map(/** *rows*' slot and whether they scroll. */ rows => {
    const { slot, scrolls } = analysisLayout(ROW[1440], rows);
    return [slot, scrolls];
  }), [[55, false], [38, false], [38, true]]);
});

test("the row's sizing at the page's widths: 20 rows fit a 1440px page with no scroll, a phone stacks and scrolls 11 rows", /** Fails if the row at the 390, 1024 or 1440px page changes its stacking, ring, slot, bar or frame widths from the figures below. */ () => {
  /** The parts of a layout a reader sees. */
  const seen = (width, rows) => { const { stacked, ring, slot, bar, barsWidth, frameWidth } = analysisLayout(width, rows); return { stacked, ring, slot, bar, barsWidth, frameWidth }; };
  assert.deepEqual(seen(ROW[1440], 20), { stacked: false, ring: 351, slot: 38, bar: 29, barsWidth: 776, frameWidth: 776 });
  assert.deepEqual(seen(ROW[1440], 11), { stacked: false, ring: 351, slot: 64, bar: 48, barsWidth: 720, frameWidth: 720 });
  assert.deepEqual(seen(ROW[1440], 13), { stacked: false, ring: 351, slot: 55, bar: 41, barsWidth: 731, frameWidth: 731 });
  assert.deepEqual(seen(ROW[1440], 30), { stacked: false, ring: 351, slot: 38, bar: 29, barsWidth: 1156, frameWidth: 863 });
  assert.deepEqual(seen(ROW[1440], 1), { stacked: false, ring: 351, slot: 64, bar: 48, barsWidth: 80, frameWidth: 80 });
  assert.deepEqual(seen(ROW[1024], 13), { stacked: false, ring: 320, slot: 38, bar: 29, barsWidth: 510, frameWidth: 510 });
  assert.deepEqual(seen(ROW[1024], 20), { stacked: false, ring: 320, slot: 38, bar: 29, barsWidth: 776, frameWidth: 520 });
  assert.deepEqual(seen(ROW[390], 5), { stacked: true, ring: 316, slot: 60, bar: 45, barsWidth: 316, frameWidth: 316 });
  assert.deepEqual(seen(ROW[390], 11), { stacked: true, ring: 316, slot: 38, bar: 29, barsWidth: 434, frameWidth: 316 });
});

test("the bars take the widest slot whose bars and first name's lean fit their room, so they never stop a slot's worth short", /** Fails if a slot 1px wider would still fit. */ () => {
  let checked = 0;
  for (const width of [ROW[390], 700, 800, ROW[1024], ROW[1440], 1700]) for (const rows of [1, 3, 5, 8, 10, 12, 15, 20, 30]) for (const longest of [0, 150, 300, 450, 600]) for (const alone of [false, true]) {
    const { stacked, ring, slot, scrolls } = analysisLayout(width, rows, { longest, alone });
    if (scrolls || slot === (alone ? 96 : 64)) continue;
    // Beside the ring the bars aim 120px short of the room, the ring's names', unless the 38px floor needs more.
    const beside = width - ring - 40;
    const floor = rows * 38 + 8 + Math.max(8, Math.ceil((longest ? longest * Math.sin(LEAN) + 13 * Math.cos(LEAN) : 0) - 19));
    const room = stacked ? width : Math.min(beside, Math.max(floor, beside - 120));
    // The least block a slot 1px wider takes: its slots, the 8px right side, and a left side of at least 8px that covers the
    // first name's reach past the first half slot (sin(20°) of its run plus cos(20°) of its 13px line).
    const reach = longest ? longest * Math.sin(LEAN) + 13 * Math.cos(LEAN) : 0;
    const wider = rows * (slot + 1) + 8 + Math.max(8, Math.ceil(reach - (slot + 1) / 2));
    assert.ok(wider > room, `${width}px, ${rows} bars, ${longest}px names${alone ? ", alone" : ""}: a ${slot + 1}px slot's ${wider}px block fits ${room}px`);
    checked++;
  }
  assert.ok(checked > 40, `${checked} layouts checked`);
});

test("the row's sizing with no bars: a notice takes the room the bars would have had, and with no notice the ring stands alone", /** Fails if a notice does not take the bars' room beside the ring, or the ring does not stand alone when there is no notice. */ () => {
  /** The parts of a layout the empty states change. */
  const seen = (width, notice) => { const { stacked, ring, box, frameWidth } = analysisLayout(width, 0, { notice }); return { stacked, ring, box, frameWidth }; };
  // Beside a notice the ring's box keeps 120px past its height for its names, as beside bars, so picking a thin term shrinks no ring.
  assert.deepEqual(seen(ROW[1440], true), { stacked: false, ring: 351, box: 471, frameWidth: 743 });
  assert.deepEqual(seen(ROW[1440], false), { stacked: true, ring: 460, box: 1254, frameWidth: 0 });
  assert.deepEqual(seen(ROW[390], true), { stacked: true, ring: 316, box: 316, frameWidth: 316 });
});

test("the row's heights: the bars column is the ring's height, its plot never under 240px, and a shorter ring centred against it", /** Fails if the bars column is not the ring's height, its plot drops under 240px, or a shorter ring is not centred against it. */ () => {
  /** The heights of a layout at *width* with *rows* bars whose longest name line runs 153px, as the live part's does. */
  const seen = (width, rows) => { const { ring, height, plot, ringTop } = analysisLayout(width, rows, { longest: 153 }); return { ring, height, plot, ringTop }; };
  // A 1700px row's 460px ring is taller than the 425px column, which grows to it at any number of bars.
  assert.deepEqual(seen(1700, 11), { ring: 460, height: 460, plot: 275, ringTop: 0 });
  assert.deepEqual(seen(1700, 30), { ring: 460, height: 460, plot: 275, ringTop: 0 });
  assert.deepEqual(seen(ROW[1440], 11), { ring: 351, height: 425, plot: 240, ringTop: 37 });
  assert.deepEqual(seen(ROW[1440], 30), { ring: 351, height: 425, plot: 240, ringTop: 37 });
  assert.deepEqual(seen(ROW[390], 11), { ring: 316, height: 425, plot: 240, ringTop: 0 });
});

test("a leaning name: its band is cos(20°) of the longest name, and the bars block keeps its sin(20°) reach on the left, inside the bars' room and never under the 38px slot", /** Fails if a leaning name's band or reach is miscounted, or a name runs under the ring or touches its neighbour. */ () => {
  const longest = 153;
  // The first name's far corner: its run's sin(20°) left of its bar, and half its two 13px lines across it.
  const reach = longest * Math.sin(LEAN) + 13 * Math.cos(LEAN);
  for (const [page, width] of Object.entries(ROW)) {
    for (const rows of [1, 5, 11, 13, 20, 30]) {
      const at = `${page}px, ${rows} rows`;
      const layout = analysisLayout(width, rows, { longest });
      assert.equal(layout.names, 10 + Math.ceil(longest * Math.cos(LEAN) + 13 * Math.sin(LEAN)), at);
      assert.ok(layout.slot >= 38 && layout.slot <= 64, `${at}: slot ${layout.slot}`);
      assert.ok(layout.left >= 8, at);
      assert.ok(layout.left + layout.slot / 2 >= reach, `${at}: the first name stays inside the bars block`);
      assert.equal(layout.barsWidth, rows * layout.slot + 8 + layout.left, at);
      assert.ok(layout.barsWidth <= layout.frameWidth || layout.slot === 38, `${at}: only bars at the 38px floor scroll`);
      if (!layout.stacked) assert.ok(layout.ring <= width - 40 - layout.frameWidth, `${at}: no name runs under the ring`);
      assert.ok(layout.slot * Math.cos(LEAN) > 2 * 13, `${at}: neighbouring names do not touch`);
      assert.ok(13 * Math.cos(LEAN) <= layout.bar / 2, `${at}: each name ends under its own bar`);
    }
  }
  /** The parts of a leaning layout a reader sees. */
  const seen = (width, rows) => {
    const { stacked, ring, slot, left, barsWidth, frameWidth, names, height, plot, ringTop } = analysisLayout(width, rows, { longest });
    return { stacked, ring, slot, left, barsWidth, frameWidth, names, height, plot, ringTop };
  };
  assert.deepEqual(seen(ROW[1440], 11), { stacked: false, ring: 351, slot: 63, left: 34, barsWidth: 735, frameWidth: 735, names: 159, height: 425, plot: 240, ringTop: 37 });
  assert.deepEqual(seen(ROW[1440], 20), { stacked: false, ring: 351, slot: 38, left: 46, barsWidth: 814, frameWidth: 814, names: 159, height: 425, plot: 240, ringTop: 37 });
  assert.deepEqual(seen(ROW[1024], 11), { stacked: false, ring: 320, slot: 38, left: 46, barsWidth: 472, frameWidth: 472, names: 159, height: 425, plot: 240, ringTop: 52 });
  assert.deepEqual(seen(ROW[1024], 20), { stacked: false, ring: 320, slot: 38, left: 46, barsWidth: 814, frameWidth: 520, names: 159, height: 425, plot: 240, ringTop: 52 });
  assert.deepEqual(seen(ROW[390], 11), { stacked: true, ring: 316, slot: 38, left: 46, barsWidth: 472, frameWidth: 316, names: 159, height: 425, plot: 240, ringTop: 0 });
});

test("a name under the bars is measured as it is drawn, a brace at its full width and a line break as a space", /** Fails if the room the names lean into comes from another form than the bars print. */ () => {
  // 30px a full-width brace, nothing for a line break, 6px any other character.
  const pen = { font: "", measureText: /** *text* at those widths. */ text => ({ width: [...text].reduce((w, c) => w + ("｛｝".includes(c) ? 30 : c === "\n" ? 0 : 6), 0) }) };
  assert.equal(longestName([{ model: "{m}\nx", harness: "h", reasoning: "r" }], "sans-serif", pen), 78, "the model line");
  assert.equal(longestName([{ model: "m", harness: "{h}", reasoning: "r" }], "sans-serif", pen), 90, "the harness line");
});
