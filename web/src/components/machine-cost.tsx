import Link from "next/link";

/** The app's one wording for what a press that starts a machine costs; *what* names the work (STA-1402's ruling). */
export function MachineCost({ id, what }: { id?: string; what: string }) {
  return (
    <p id={id} className="text-[11px] text-muted">
      {what} runs on a new machine. Its time is charged to your balance, and the model runs on your saved{" "}
      {/* Review note: a plain address, as the app writes `/settings?section=…` elsewhere (workflow-repository.tsx). */}
      <Link className="underline" href="/settings?section=credentials">key or sign-in</Link>.
    </p>
  );
}
