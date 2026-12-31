// @vitest-environment node
import { Linter } from "eslint";
import { expect, it } from "vitest";

import config from "../../eslint.config.mjs";

const linter = new Linter({ cwd: process.cwd() });

/** Lint a component through the same TSX configuration as the push hook. */
function findings(jsx: string, helpers = "", filename = "src/components/example.tsx") {
  const code = `${helpers}
    export const rows: string[] = [];
    export function Page() { return <>{${jsx}}</>; }`;
  return linter.verify(code, config, { filename }).map((message) => message.ruleId);
}

const mapped = 'rows.map(id => <div key={id} className="surface-card p-4">{id}</div>)';

it.each([
  ["a mapped div", mapped],
  ["a mapped section", 'rows.map(id => <section key={id} className="surface-card" />)'],
  ["a local component", "rows.map(id => <Card key={id} />)", 'function Card() { return <div className="surface-card" />; }'],
  ["a helper passed to map", "rows.map(entry)", `
    const Card = () => <div className="surface-card" />;
    function entry(id: string) { if (!id) return null; return <Card key={id} />; }`],
  ["a lone article", '<article className="surface-card" />'],
  ["a link in a list item", '<ul><li><a href="https://example.org" className="surface-card">Open</a></li></ul>'],
  ["a bordered panel", 'rows.map(id => <div key={id} className="rounded-lg border border-border bg-panel p-4" />)'],
  ["a computed class", 'rows.map(id => <div key={id} className={cn(base, id && "p-4")} />)', 'const base = "surface-card";'],
  ["an array of classes", 'rows.map(id => <div key={id} className={cn(["p-4", ["surface-card"]])} />)'],
  ["an enabled class key", 'rows.map(id => <div key={id} className={cn({ "surface-card": true })} />)'],
  ["conditional panel classes", 'rows.map(id => <div key={id} className={cn({ border: true, "rounded-lg bg-panel": id })} />)'],
  ["a conditional child", 'rows.map(id => <div key={id}>{id && <div className="surface-card" />}</div>)'],
  ["a nested card", 'rows.map(id => <div key={id}><section><div className="surface-card" /></section></div>)'],
  ["a recursive renderer", "rows.map(render)", `
    function render(id: string) { return id ? <div className="surface-card" /> : render("empty"); }`],
])("refuses %s", (_label, jsx, helpers = "") => {
  expect(findings(jsx, helpers)).toEqual(["tiles/tile-card"]);
});

it.each(["src/hosted/sandboxes/trigger-list.tsx", "src/app/(app)/settings/organizations.tsx"])(
  "refuses a stacked card at the assembled path %s", (filename) => {
    expect(findings(mapped, "", filename)).toEqual(["tiles/tile-card"]);
  },
);

it.each([
  ["shared tiles", '<TileGrid>{rows.map(id => <Tile key={id} />)}</TileGrid>', 'import { Tile, TileGrid } from "@/components/ui/tile-grid";'],
  ["a table", '<div className="surface-card"><table><tbody>{rows.map(id => <tr key={id}><td>{id}</td></tr>)}</tbody></table></div>'],
  ["grouped tables", 'rows.map(id => <div key={id} className="surface-card"><table><tbody /></table></div>)'],
  ["a form", '<section className="surface-card"><form /></section>'],
  ["a chart", '<section className="paper rounded-xl border"><svg /></section>'],
  ["a divided list", '<ul className="surface-card divide-y">{rows.map(id => <li key={id}>{id}</li>)}</ul>'],
  ["filter buttons", 'rows.map(id => <button key={id} className="rounded-lg border bg-panel">{id}</button>)'],
  ["a disabled class key", 'rows.map(id => <div key={id} className={cn({ "surface-card": false })} />)'],
  ["a row dialog", 'rows.map(id => <div key={id}>{id && <div role="dialog"><div className="surface-card" /></div>}</div>)'],
  ["a row popover", 'rows.map(id => <div key={id}>{id && <div popover="auto" className="surface-card" />}</div>)'],
  ["a report's expandable JSON", `rows.map(id => <div key={id}>
    <button>Typed fields</button>
    {id && <pre className="rounded-lg border bg-panel"><code>{id}</code></pre>}
  </div>)`],
])("allows %s", (_label, jsx, helpers = "") => {
  expect(findings(jsx, helpers)).toEqual([]);
});

it("keeps the polling rule active alongside the tile rule in TSX", () => {
  expect(findings(mapped, "export const timer = setInterval(() => {}, 5000);"))
    .toEqual(["no-restricted-syntax", "tiles/tile-card"]);
});
