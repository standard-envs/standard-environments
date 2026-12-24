import { workosEnabled } from "@/lib/auth-config";
import { devUserFor, loopbackCaller } from "@/lib/dev-bridge";

/** The account a usage beacon names: the dev bridge's user. With OIDC configured this build names nobody. */
export async function usageViewer(request: Request): Promise<string | null> {
  return !workosEnabled() && loopbackCaller(request) ? devUserFor(request) : null;
}
