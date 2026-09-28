// The release watcher's liveness probe for the web server (infra/main-vm/ge-release.sh).
export const dynamic = "force-dynamic";

export function GET() {
  return Response.json({ status: "ok" }, { headers: { "cache-control": "no-store" } });
}
