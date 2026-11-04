import Link from "next/link";
import { redirect } from "next/navigation";
import { SITE_NAME } from "@/lib/site";

/** Keeps WorkOS's registered logout URI valid while ordinary sign-outs follow the site's entry route. */
export default async function SignedOut({ searchParams }: { searchParams: Promise<{ reason?: string }> }) {
  if ((await searchParams).reason !== "unverified") redirect("/");
  return <main className="mx-auto max-w-lg p-12">
    <h1 className="text-xl font-semibold">Your account could not be verified</h1>
    <p className="my-4">Your sign-in succeeded, but this {SITE_NAME} deployment no longer recognizes that account. Sign in with another account or ask the operator to restore it.</p>
    <Link href="/auth/sign-in" className="text-accent">Sign in</Link>
  </main>;
}
