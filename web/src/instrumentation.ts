const registered = Symbol.for("standardenvs.robots");

/** Install the policy once before Next routes redirects, proxied requests and streamed uploads. */
export async function register() {
  if (process.env.NEXT_RUNTIME !== "nodejs") return;
  const { subscribe } = await import("node:diagnostics_channel");
  const { applyRobotsPolicy } = await import("./lib/robots-policy");
  const runtime = globalThis as typeof globalThis & { [registered]?: boolean };
  if (runtime[registered]) return;
  subscribe("http.server.request.start", applyRobotsPolicy);
  runtime[registered] = true;
}
