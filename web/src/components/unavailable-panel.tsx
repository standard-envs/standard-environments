import { Chip } from "@/components/ui/chip";

/**
 * The one honest shape for "this endpoint does not exist yet".
 *
 * It names the method and path rather than saying "coming soon", because the
 * reader's next question is always *what is missing*, and because a panel that
 * names its own gap is a panel that disappears when the gap closes. Three
 * surfaces render this, which is why it is a component and not three ad-hoc
 * paragraphs that would drift apart.
 */
export function UnavailablePanel({
  endpoint,
  children,
}: {
  /** e.g. `GET /tasks/{id}/tree`. */
  endpoint: string;
  /** One sentence: what would appear here. */
  children: React.ReactNode;
}) {
  return (
    <div className="m-3 rounded-[var(--radius)] border border-border bg-panel p-3">
      <div className="flex items-center gap-2">
        <Chip tone="warn">api gap</Chip>
        <code className="font-mono text-[11.5px] text-muted">{endpoint}</code>
      </div>
      <p className="mt-1.5 text-[12.5px] leading-relaxed text-faint">{children}</p>
    </div>
  );
}
