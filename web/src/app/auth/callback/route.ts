import { handleAuth } from "@workos-inc/authkit-nextjs";
import type { NextRequest } from "next/server";

import { authConfiguration, workosEnabled } from "@/lib/auth-config";

export async function GET(request: NextRequest) {
  if (!workosEnabled()) return new Response(null, { status: 404 });
  return handleAuth({
    baseURL: authConfiguration().origin,
    returnPathname: "/tasks",
    onError: async () => new Response("Sign-in failed. Return to /auth/sign-in to try again.", {
      status: 400, headers: { "Cache-Control": "no-store" },
    }),
  })(request);
}
