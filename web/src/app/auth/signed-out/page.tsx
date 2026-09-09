import Link from "next/link";

export default async function SignedOut({ searchParams }: { searchParams: Promise<{ reason?: string }> }) {
  const unverified = (await searchParams).reason === "unverified";
  return <main className="mx-auto max-w-lg p-12">
    <h1 className="text-xl font-semibold">{unverified ? "Your account could not be verified" : "You’re signed out"}</h1>
    <p className="my-4">{unverified
      ? "Your sign-in succeeded, but this GE deployment no longer recognizes that account. Sign in with another account or ask the operator to restore it."
      : "Already authorized runs continue. Sign in to view or cancel them."}</p>
    <Link href="/auth/sign-in" className="text-accent">Sign in</Link>
  </main>;
}
