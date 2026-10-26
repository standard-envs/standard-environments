import { forwardBearerRequest } from "@/lib/api-transport";
import { authConfiguration } from "@/lib/auth-config";

export const dynamic = "force-dynamic";
/** The API's blog routes the public site may reach: reviewer, author and public comments. */
const ROUTES = new Set(["review", "reviews", "comments"]);
const BEARER = /^Bearer ([A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+)$/;

/** Forwards the landing Worker's call to `/blog/<path>` with its token unchanged, or none. */
async function bridge(request: Request, context: { params: Promise<{ path: string[] }> }): Promise<Response> {
  const { path } = await context.params;
  if (!ROUTES.has(path[0] ?? "")) {
    return Response.json({ detail: "Not found" }, { status: 404, headers: { "Cache-Control": "no-store" } });
  }
  const authorization = request.headers.get("authorization");
  const token = authorization === null ? null : BEARER.exec(authorization)?.[1];
  if (token === undefined) {
    return Response.json({ detail: "A blog token is required" }, { status: 401, headers: { "Cache-Control": "no-store" } });
  }
  return forwardBearerRequest(request, ["blog", ...path], authConfiguration(), token);
}

export const GET = bridge;
export const POST = bridge;
export const DELETE = bridge;
