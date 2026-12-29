import { setImmediate } from "node:timers/promises";
import { afterEach, expect, it, vi } from "vitest";

afterEach(/** Release the simulated transport. */ () => { vi.unstubAllGlobals(); });

it("dispatches during Allow and does not retry failed events at shutdown after withdrawal", { timeout: 1000 }, async () => {
  const sent: string[] = [];
  let allowed = true;
  vi.stubGlobal("fetch", vi.fn(/** Simulate unavailable ingestion behind a working config. */ async (url: string) => {
    if (url.includes("/config")) return Response.json({ sessionRecording: false, hasFeatureFlags: false });
    sent.push(url);
    return Response.json({}, { status: 503 });
  }));
  const { startAnalytics } = await import("./app-analytics");
  const session = startAnalytics("example", "viewer", /** Withdraw before shutdown. */ () =>
    allowed ? { pathname: "/mcp", page: "/mcp", personProperties: { email: "member@example.test", organization_id: null } } : null);
  try {
    expect(sent).toHaveLength(2);
    // Let the SDK process the failed responses before shutdown drains its retry queue.
    await setImmediate();
  } finally {
    allowed = false;
    session.stop();
  }
  expect(sent).toHaveLength(2);
  expect(navigator.sendBeacon).not.toHaveBeenCalled();
});
