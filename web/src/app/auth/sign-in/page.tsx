import { Boxes } from "lucide-react";
import Link from "next/link";
import { notFound } from "next/navigation";

import { buttonVariants } from "@/components/ui/button";
import { safeReturnPath, workosEnabled } from "@/lib/auth-config";
import { cn } from "@/lib/utils";

export default async function SignIn({ searchParams }: { searchParams: Promise<{ returnTo?: string }> }) {
  if (!workosEnabled()) notFound();
  const returnTo = safeReturnPath((await searchParams).returnTo ?? null);
  return <main className="app-atmosphere grid min-h-screen place-items-center px-4">
    <section className="w-full max-w-sm rounded-2xl border border-border bg-panel/80 p-8 shadow-[0_24px_64px_color-mix(in_oklab,var(--bg)_70%,transparent)] backdrop-blur-xl">
      <span className="grid h-10 w-10 place-items-center rounded-xl border border-accent/45 bg-accent-dim text-accent shadow-[0_0_26px_var(--accent-dim)]">
        <Boxes size={18} strokeWidth={2.2} />
      </span>
      <h1 className="mt-6 text-xl font-semibold tracking-[-0.02em]">Sign in to general environments</h1>
      <p className="mt-2 text-sm text-muted">
        Access is by invitation. Use the email your invite went to, or the Google or GitHub account with that email.
      </p>
      {/* A plain anchor: prefetching the handoff would start a WorkOS sign-in. */}
      <a
        href={`/auth/start?returnTo=${encodeURIComponent(returnTo)}`}
        className={cn(buttonVariants({ variant: "primary" }), "mt-6 h-10 w-full text-sm")}
      >
        Continue
      </a>
      <p className="mt-6 border-t border-border pt-4 text-xs text-muted">
        Just looking? <Link href="/benchmarks" className="text-accent">Browse benchmarks</Link> and their leaderboards without an account.
      </p>
    </section>
  </main>;
}
