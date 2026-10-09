/** The skill overlay a run injected, as its job config froze it: a leaf module, so
 *  the runs and run-group clients read it without importing the upload client. */
import { z } from "zod";

/** The overlay a run injected, as its job config froze it at launch. */
export interface RunSkillOverlay {
  readonly overlayId: string;
  readonly label: string | null;
  readonly folders: readonly string[];
  readonly manifestDigest: string;
}

export const runSkillOverlayWireSchema = z.object({
  overlay_id: z.string().uuid(),
  label: z.string().nullable(),
  folders: z.array(z.string()),
  manifest_digest: z.string(),
});

/** The wire record of a run's overlay, or null for the image's own skills. */
export function runSkillOverlayFromWire(
  wire: z.infer<typeof runSkillOverlayWireSchema> | null,
): RunSkillOverlay | null {
  return wire === null
    ? null
    : {
        overlayId: wire.overlay_id,
        label: wire.label,
        folders: wire.folders,
        manifestDigest: wire.manifest_digest,
      };
}

/** How a picker names an overlay: its label, else its folders. */
export function skillOverlayName(overlay: RunSkillOverlay): string {
  return overlay.label ?? overlay.folders.join(", ");
}
