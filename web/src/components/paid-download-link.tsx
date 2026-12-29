"use client";

import { useRef, useState, type MouseEvent, type ReactNode } from "react";

import { CreditRefusalText } from "@/components/credit-refusal-text";
import { isApiDownloadUrl, isPlainLeftClick, savePaidDownload } from "@/lib/download";

/** A download failure that ends when *scopeKey* changes; a setter from an earlier scope does nothing. */
export function useScopedDownloadError<Failure = string>(scopeKey: string | undefined) {
  const [held, setHeld] = useState<{ scopeKey: string | undefined; failure: Failure | null }>({ scopeKey, failure: null });
  if (held.scopeKey !== scopeKey) setHeld({ scopeKey, failure: null });
  /** Record or clear the failure while this render's scope is still the shown one. */
  const setFailure = (failure: Failure | null) =>
    setHeld((current) => (current.scopeKey === scopeKey ? { scopeKey, failure } : current));
  return [held.scopeKey === scopeKey ? held.failure : null, setFailure] as const;
}

/** Anchor for API downloads that preserves link semantics and surfaces HTTP 402/error text inline. */
export function PaidDownloadLink({
  href,
  fallbackFilename,
  className,
  ariaLabel,
  download,
  onError,
  children,
}: {
  href: string;
  fallbackFilename: string;
  className?: string;
  ariaLabel?: string;
  download?: boolean | string;
  /** Receives the failure message (or null on retry) when rendered outside the link. */
  onError?: (message: string | null) => void;
  children: ReactNode;
}) {
  const busyRef = useRef<string | null>(null);
  const [error, setError] = useScopedDownloadError(href);

  /** Intercept unmodified primary clicks on API URLs so refusals stay on the page. */
  async function handleClick(event: MouseEvent<HTMLAnchorElement>) {
    if (!isApiDownloadUrl(href) || !isPlainLeftClick(event)) return;
    event.preventDefault();
    if (busyRef.current === href) return;
    busyRef.current = href;
    setError(null);
    onError?.(null);
    try {
      await savePaidDownload(href, fallbackFilename);
    } catch (cause) {
      const message = cause instanceof Error ? cause.message : "Download failed";
      if (onError) onError(message);
      else setError(message);
    } finally {
      if (busyRef.current === href) busyRef.current = null;
    }
  }

  return (
    <>
      <a
        href={href}
        download={download}
        aria-label={ariaLabel}
        className={className}
        onClick={(event) => void handleClick(event)}
      >
        {children}
      </a>
      {!onError && error ? (
        <span role="alert" className="text-xs text-err">
          <CreditRefusalText text={error} />
        </span>
      ) : null}
    </>
  );
}
