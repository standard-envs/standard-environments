// Scratch trace (lives outside the workspace; run with vitest.scratch.config.mjs). Mocks only `fetch`.
import { afterEach, describe, it, vi } from "vitest";
import { fetchRuns } from "@/data/runs-client";

const JOB = "3990fc52-2a51-4a02-9a8a-0b4f4f3e2c10";
const wire = (extra: Record<string, unknown> = {}, drop: string[] = []) => {
  const w: Record<string, unknown> = { job_id: JOB, status: "succeeded", submitted_at: "2026-08-27T02:15:00Z", best_reward: 1, agents: ["codex"], models: ["gpt-5.4"], ...extra };
  for (const k of drop) delete w[k];
  return w;
};
const respond = (item: unknown) => vi.fn().mockImplementation(async () => new Response(JSON.stringify({ items: [item], total: 1, limit: 50, offset: 0 }), { status: 200, headers: { "content-type": "application/json" } }));
afterEach(() => vi.unstubAllGlobals());

describe("how a NEW API field travels (trace)", () => {
  it("1. unknown wire field is silently stripped by z.object", async () => {
    const f = respond(wire({ shiny_new_field: "hello" })); vi.stubGlobal("fetch", f);
    const page = await fetchRuns({ status: "succeeded" });
    console.log("URL fetched   :", f.mock.calls[0][0]);
    console.log("camelCase row :", JSON.stringify(page!.items[0]));
    console.log("has shinyNewField?", "shinyNewField" in page!.items[0], "| has shiny_new_field?", "shiny_new_field" in page!.items[0]);
  });
  it("2. snake->camel is hand-written: best_reward becomes reward, agents[] joins into agent", async () => {
    vi.stubGlobal("fetch", respond(wire({ agents: ["codex", "claude-code"], best_reward: 0.5 })));
    const r = (await fetchRuns())!.items[0];
    console.log("best_reward=0.5 -> reward:", r.reward, "| agents[codex,claude-code] -> agent:", JSON.stringify(r.agent));
  });
  it("3. a field with .default() tolerates an older API that omits it", async () => {
    vi.stubGlobal("fetch", respond(wire({}, ["best_reward"])));
    console.log("best_reward omitted -> reward:", (await fetchRuns())!.items[0].reward);
  });
  it("4. a malformed required field throws ZodError (never a silent drop)", async () => {
    vi.stubGlobal("fetch", respond(wire({ status: "exploded" })));
    try { await fetchRuns(); } catch (e) { console.log("threw", (e as Error).name, "->", String((e as Error).message).replace(/\s+/g, " ").slice(0, 300)); }
  });
  it("5. 404 on the route is 'not deployed' (undefined), not an empty list", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(JSON.stringify({ detail: "nope" }), { status: 404 })));
    console.log("404 ->", await fetchRuns());
  });
});
