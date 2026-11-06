import { expect, it, vi } from "vitest";
import { renderDocsDiagram } from "./docs-diagram";

const mermaid = vi.hoisted(/** Share renderer stubs with the import factory. */ () => ({ initialize: vi.fn(), render: vi.fn() }));
vi.mock("mermaid", /** Load a controllable Mermaid runtime. */ () => ({ default: mermaid }));

it("retries Mermaid initialization after a transient failure", /** Check a rejected load does not poison later diagrams. */ async () => {
  mermaid.initialize.mockImplementationOnce(/** Simulate a transient runtime failure. */ () => { throw new Error("temporary initialization failure"); });
  mermaid.render.mockResolvedValue({ svg: '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10"><title>Recovered</title></svg>' });
  await expect(renderDocsDiagram("flowchart LR\nA-->B", "first")).rejects.toThrow("temporary initialization failure");
  await expect(renderDocsDiagram("flowchart LR\nA-->B", "second")).resolves.toMatchObject({ title: "Recovered" });
  expect(mermaid.initialize).toHaveBeenCalledTimes(2);
});
