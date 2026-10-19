// The production uptime check's API probe: signed out, through the tunnel, to /health/ready.
import { authConfiguration } from "@/lib/auth-config";

export const dynamic = "force-dynamic";

// Concurrent probes share one API call (Codex security review): signed-out traffic
// holds at most one API database connection, and no answer outlives its call.
let inFlight: Promise<boolean> | null = null;

/** Whether the API answers /health/ready with `status: "ok"`; the detail goes to the log. */
async function apiReady(upstream: string): Promise<boolean> {
  try {
    // No timeout of our own (review, PR alerting): a hung API makes the uptime check time
    // out, which alerts. /health passing at the same moment names the API, and the few
    // probes it holds open (six regions a minute) cost nothing measurable.
    const response = await fetch(`${upstream}/health/ready`, { cache: "no-store" });
    const body = response.ok ? await response.json() : null;
    const ready = body?.status === "ok";
    // The detail stays in the web log; the public body says only ok or degraded.
    if (!ready) console.error("API not ready", response.status, body);
    return ready;
  } catch (error) {
    console.error("API not ready", error);
    return false;
  }
}

/** 200 `{status: "ok"}` when the API reports ready, else 503 `{status: "degraded"}`. */
export async function GET() {
  const { upstream } = authConfiguration();
  inFlight ??= apiReady(upstream).finally(() => {
    inFlight = null;
  });
  const ready = await inFlight;
  return Response.json(
    { status: ready ? "ok" : "degraded" },
    { status: ready ? 200 : 503, headers: { "cache-control": "no-store" } },
  );
}
