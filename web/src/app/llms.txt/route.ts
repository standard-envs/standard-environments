import { LANDING_ORIGIN } from "@/lib/site";

/** Send readers to the landing site's copy without forwarding the request query. */
export function GET() {
  return Response.redirect(`${LANDING_ORIGIN}/llms.txt`, 308);
}
