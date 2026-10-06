import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { runInNewContext } from "node:vm";

import { JSDOM } from "jsdom";
import { expect, it } from "vitest";

it("renders hostile graph labels, metadata and edges as literal DOM text", () => {
  const viewer = readFileSync(
    resolve(process.cwd(), "../packages/ge-okf/src/ge_okf/graph_viewer.html"),
    "utf8",
  );
  const methods = viewer.slice(
    viewer.indexOf("function el(tag, text, className)"),
    viewer.indexOf("// Select a node (or clear the selection"),
  );
  const dom = new JSDOM('<div id="details"></div>');
  const document = dom.window.document;
  const payload = '<img src=x onerror="alert(1)"><script>alert(1)</script>';
  const other = { data: { label: payload }, visible: true };
  const edge = { data: { relation: payload }, target: other, source: other, visible: true };
  runInNewContext(`${methods}\nrenderDetails();`, {
    document,
    $: (id) => document.getElementById(id),
    selected: {
      data: { label: payload, description: payload, tags: [payload] },
      visible: true,
      out: [edge],
      in: [edge],
    },
  });
  const panel = document.getElementById("details");
  expect(panel.querySelector("img, script")).toBeNull();
  expect(panel.querySelector("h2").textContent).toBe(payload);
  expect(panel.querySelector("dd").textContent).toBe(payload);
  expect(panel.querySelector("small").textContent).toBe(`${payload} `);
  expect(panel.querySelector("button").textContent).toBe(`${payload} ${payload}`);
  dom.window.close();
});
