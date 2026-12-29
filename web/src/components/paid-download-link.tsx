"use client";

import { useRef, useState, type MouseEvent, type ReactNode } from "react";

import { isApiDownloadUrl, isPlainLeftClick, savePaidDownload } from "@/lib/download";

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
  const busyRef = useRef(false);
  const [error, setError] = useState<string | null>(null);

  /** Intercept unmodified primary clicks on API URLs so refusals stay on the page. */
  async function handleClick(event: MouseEvent<HTMLAnchorElement>) {
    if (!isApiDownloadUrl(href) || !isPlainLeftClick(event)) return;
    event.preventDefault();
    if (busyRef.current) return;
    busyRef.current = true;
    setError(null);
    onError?.(null);
    try {
      await savePaidDownload(href, fallbackFilename);
    } catch (cause) {
      const message = cause instanceof Error ? cause.message : "Download failed";
      if (onError) onError(message);
      else setError(message);
    } finally {
      busyRef.current = false;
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
          {error}
        </span>
      ) : null}
    </>
  );
}
