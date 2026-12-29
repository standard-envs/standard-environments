const registered = Symbol.for("standardenvs.robots");

/** Install the policy once before Next routes redirects, proxied requests and streamed uploads. */
export async function register() {
  if (process.env.NEXT_RUNTIME === "nodejs") {
    const { subscribeRobotsPolicy } = await import("./lib/robots-policy");
    const runtime = globalThis as typeof globalThis & { [registered]?: boolean };
    if (runtime[registered]) return;
    subscribeRobotsPolicy();
    runtime[registered] = true;
  }
}
