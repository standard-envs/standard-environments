import Link from "next/link";
import type { ComponentProps } from "react";

/** A link in a long table: rows start no route prefetch, and `ReadIntentPrefetch` reads on hover. */
export function RowLink(props: Omit<ComponentProps<typeof Link>, "prefetch">) {
  return <Link {...props} prefetch={false} />;
}
