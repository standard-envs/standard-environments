import { cookies } from "next/headers";

import { devUserCookieName } from "@/lib/identity-store";

const LOOPBACK_HOSTS = new Set(["localhost", "127.0.0.1", "[::1]"]);

/** The host and port the browser addressed, which is the origin its identity belongs to. */
function callerHost(request: Request): string {
  return request.headers.get("host") ?? new URL(request.url).host;
}

/** TM-01: the dev bridge answers loopback callers only; `next dev -H 127.0.0.1` is the first fence. */
export function loopbackCaller(request: Request): boolean {
  return LOOPBACK_HOSTS.has(callerHost(request).replace(/:\d+$/, ""));
}

/** The role switcher's development user for the port the browser addressed, else the contributor. */
export async function devUserFor(request: Request): Promise<string> {
  const port = /:(\d+)$/.exec(callerHost(request))?.[1] ?? "";
  return (await cookies()).get(devUserCookieName(port))?.value ?? "dev-contributor";
}
