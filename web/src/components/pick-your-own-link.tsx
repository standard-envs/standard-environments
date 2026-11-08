import Link from "next/link";

/** Where a person with no pick of their own for a plugin goes to choose one. */
export function PickYourOwnLink({ label }: { label: string }) {
  return (
    <Link href="/settings?section=plugins" title="Choose your own CLI, model and credential" className="font-mono text-[11px] text-accent underline">
      Set up {label}
    </Link>
  );
}
