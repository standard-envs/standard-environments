// @vitest-environment node
import { expect, it } from "vitest";

import { GET } from "./route";

it("answers ok without touching the API or the session", async () => {
  const response = GET();

  expect(response.status).toBe(200);
  expect(await response.json()).toEqual({ status: "ok" });
  expect(response.headers.get("cache-control")).toBe("no-store");
});
