"use client";

import { ErrorFallback } from "./error-fallback";

interface ErrorBoundaryProps {
  error: Error & { digest?: string };
  reset: () => void;
}

export default function ErrorBoundary({ reset }: ErrorBoundaryProps) {
  return <ErrorFallback reset={reset} scope="page" />;
}
