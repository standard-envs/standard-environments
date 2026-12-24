import Link from "next/link";

/**
 * The app's one wording for what a press that starts a machine costs; *what* names the work (STA-1402's ruling).
 * *model* is false for work that runs none.
 */
export function MachineCost({ id, what, model = true }: { id?: string; what: string; model?: boolean }) {
  return (
    <p id={id} className="text-[11px] text-muted">
      {what} runs on a new machine. Its time is charged to your balance
      {model ? (
        <>
          , and the model runs on your saved{" "}
          {/* Review note: a plain address, as the app writes `/settings?section=…` elsewhere (workflow-repository.tsx). */}
          <Link className="underline" href="/settings?section=credentials">key or sign-in</Link>.
        </>
      ) : ". No model runs."}
    </p>
  );
}
