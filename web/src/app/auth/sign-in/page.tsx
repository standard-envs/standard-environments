import { Boxes } from "lucide-react";
import { notFound } from "next/navigation";

import { buttonVariants } from "@/components/ui/button";
import { safeReturnPath, workosEnabled } from "@/lib/auth-config";
import { cn } from "@/lib/utils";
import { SITE_NAME, TERMS_URL } from "@/lib/site";

export default async function SignIn({ searchParams }: { searchParams: Promise<{ returnTo?: string }> }) {
  if (!workosEnabled()) notFound();
  const returnTo = safeReturnPath((await searchParams).returnTo ?? null);
  return <main className="app-atmosphere grid min-h-screen place-items-center px-4">
    <section className="w-full max-w-sm rounded-2xl border border-border bg-panel/80 p-8 shadow-[0_24px_64px_color-mix(in_oklab,var(--bg)_70%,transparent)] backdrop-blur-xl">
      <span className="grid h-10 w-10 place-items-center rounded-xl border border-accent/45 bg-accent-dim text-accent shadow-[0_0_26px_var(--accent-dim)]">
        <Boxes size={18} strokeWidth={2.2} />
      </span>
      <h1 className="mt-6 text-xl font-semibold tracking-[-0.02em]">Sign in to {SITE_NAME.toLowerCase()}</h1>
      <p className="mt-2 text-sm text-muted">
        Access is by invitation. Use the email your invite went to, or the Google or GitHub account with that email.
      </p>
      {/* Review note (rejected): the Terms link keeps the neutral default variant, not Continue's accent primary,
          so it reads as a link to the agreement, not a second primary action (UI rule 1: it is still a button). */}
      <p className="mt-3 text-sm text-muted">
        By signing in you agree to the{" "}
        <a href={TERMS_URL} className={cn(buttonVariants({ variant: "default", size: "sm" }), "align-middle")}>
          Terms
        </a>
      </p>
      {/* A plain anchor: prefetching the handoff would start a WorkOS sign-in. */}
      <a
        href={`/auth/start?returnTo=${encodeURIComponent(returnTo)}`}
        className={cn(buttonVariants({ variant: "primary" }), "mt-6 h-10 w-full text-sm")}
      >
        Continue
      </a>
    </section>
  </main>;
}
