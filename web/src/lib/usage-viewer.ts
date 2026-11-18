import { withAuth } from "@workos-inc/authkit-nextjs";

import { workosEnabled } from "@/lib/auth-config";
import { devUserFor, loopbackCaller } from "@/lib/dev-bridge";

/** The signed-in account a usage beacon names: the WorkOS user id, or the dev bridge's user. */
export async function usageViewer(request: Request): Promise<string | null> {
  if (workosEnabled()) return (await withAuth()).user?.id ?? null;
  return loopbackCaller(request) ? devUserFor(request) : null;
}
