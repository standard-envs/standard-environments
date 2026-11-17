import { screen } from "@testing-library/react";
import { useEffect, useState } from "react";
import { describe, expect, it } from "vitest";

import { expectNoRestReads } from "./no-rest-reads";

/** A component that reads *path* with *method* and shows its answer. */
function Reads({ path, method = "GET" }: { path: string; method?: string }) {
  const [answer, setAnswer] = useState("waiting");
  useEffect(() => { void fetch(path, { method }).then(() => setAnswer("answered")); }, [path, method]);
  return <p>{answer}</p>;
}

/** Expect the probe's own answer on screen, so the read it made has finished. */
const answered = () => { expect(screen.getByText("answered")).toBeInTheDocument(); };

describe("expectNoRestReads", () => {
  it("fails for a component that reads from /api/ge", async () => {
    await expect(expectNoRestReads(<Reads path="/api/ge/runs?limit=50" />, answered)).rejects.toThrow("GET reads to /api/ge");
  });

  it.each([
    ["makes no read", <p key="none">answered</p>],
    ["reads outside /api/ge", <Reads key="usage" path="/api/usage/page-views" />],
    ["writes to /api/ge", <Reads key="post" path="/api/ge/runs" method="POST" />],
  ])("passes for a component that %s", async (_name, ui) => {
    await expectNoRestReads(ui, answered);
  });
});
