interface ErrorFallbackProps {
  reset: () => void;
  scope: "page" | "application";
}

export function ErrorFallback({ reset, scope }: ErrorFallbackProps) {
  return (
    <main className="grid min-h-screen place-items-center bg-bg p-6 text-text">
      <section
        role="alert"
        className="surface-card max-w-lg space-y-3 p-6 text-center"
      >
        <p className="section-label">{scope} error</p>
        <h1 className="text-xl font-semibold">Something went wrong</h1>
        <p className="text-sm text-muted">
          The failure was contained. Retry the last view when you are ready.
        </p>
        <button type="button" className="button-primary" onClick={reset}>
          Try again
        </button>
      </section>
    </main>
  );
}
