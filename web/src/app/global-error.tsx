"use client";

import { ErrorFallback } from "./error-fallback";

interface GlobalErrorProps {
  error: Error & { digest?: string };
  reset: () => void;
}

export default function GlobalError({ reset }: GlobalErrorProps) {
  return (
    <html lang="en" data-theme="dark">
      <body>
        <ErrorFallback reset={reset} scope="application" />
      </body>
    </html>
  );
}
