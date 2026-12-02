// The production uptime check's API probe: signed out, through the tunnel, to the API.
import { authConfiguration } from "@/lib/auth-config";

export const dynamic = "force-dynamic";

// Concurrent probes share one check: signed-out traffic
// holds at most one API database connection, and no answer outlives its call.
let inFlight: Promise<boolean> | null = null;

// Under the uptime check's 10 s timeout (infra/control-plane/dev/alerting.tf), so a hung API
// answers 503 and the shared call clears for the next probe.
const DEADLINE_MS = 8_000;

/** Whether the API and Temporal are ready; the detail goes to the log. */
async function apiReady(upstream: string): Promise<boolean> {
  const abort = new AbortController();
  const deadline = setTimeout(/** Abort a probe that exceeds the deadline. */ () => abort.abort(), DEADLINE_MS);
  let path = "/health/ready";
  try {
    for (const probe of ["/health/ready", "/health/temporal"]) {
      path = probe;
      const response = await fetch(`${upstream}${path}`, { cache: "no-store", signal: abort.signal });
      const body = response.ok ? await response.json() : null;
      // The detail stays in the web log; the public body says only ok or degraded.
      if (body?.status !== "ok") {
        console.error("API not ready", path, response.status, body);
        return false;
      }
    }
    return true;
  } catch (error) {
    console.error("API not ready", path, error);
    return false;
  } finally {
    clearTimeout(deadline);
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
