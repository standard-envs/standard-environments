// The ge-coming-soon Worker: /api/contact runs here, every other path is a static asset from dist/.
import { handleContact, type ContactEnv } from "./contact.ts";

interface Env extends ContactEnv {
  ASSETS: { fetch(request: Request): Promise<Response> };
}

export default {
  /** Routes the contact endpoint and hands everything else to the assets binding. */
  async fetch(request: Request, env: Env): Promise<Response> {
    if (new URL(request.url).pathname === "/api/contact") return handleContact(request, env);
    return env.ASSETS.fetch(request);
  },
};
