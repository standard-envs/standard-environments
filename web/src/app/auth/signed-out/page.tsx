import Link from "next/link";

export default function SignedOut() {
  return <main className="mx-auto max-w-lg p-12">
    <h1 className="text-xl font-semibold">You’re signed out</h1>
    <p className="my-4">Already authorized runs continue. Sign in to view or cancel them.</p>
    <Link href="/auth/sign-in" className="text-accent">Sign in</Link>
  </main>;
}
