import type { AnchorHTMLAttributes, ReactNode } from "react";

type LinkProps = Omit<AnchorHTMLAttributes<HTMLAnchorElement>, "href"> & { href: string | { pathname?: string }; prefetch?: boolean; children?: ReactNode };

/** Next's Link as a plain anchor, since a video follows no links. */
export default function Link({ href, prefetch: _prefetch, children, ...anchor }: LinkProps) {
  return <a href={typeof href === "string" ? href : href.pathname} {...anchor}>{children}</a>;
}
