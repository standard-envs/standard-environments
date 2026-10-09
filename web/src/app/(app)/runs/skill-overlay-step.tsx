"use client";

import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";

import { skillOverlayName } from "@/data/run-skill-overlay";
import {
  fetchSkillOverlays,
  uploadSkillOverlay,
  type PickedFile,
} from "@/data/skill-overlays-client";

/** The launch's Prompts step: run the image's own skills, or an uploaded overlay,
 *  optionally beside the image's skills as a comparison. */
export function SkillOverlayStep({
  devUserId,
  overlayId,
  compare,
  canCompare,
  disabled,
  onChange,
}: {
  readonly devUserId: string;
  readonly overlayId: string;
  readonly compare: boolean;
  /** A prompt comparison needs a single version; a version comparison carries the overlay. */
  readonly canCompare: boolean;
  readonly disabled: boolean;
  readonly onChange: (next: { overlayId: string; compare: boolean }) => void;
}) {
  const queryClient = useQueryClient();
  const overlays = useQuery({
    queryKey: ["skill-overlays", devUserId],
    queryFn: ({ signal }) => fetchSkillOverlays(signal),
  });
  const [uploading, setUploading] = useState(false);
  const [uploadError, setUploadError] = useState<string | null>(null);

  /** Pack and upload the picked folder, then select the new overlay. */
  async function upload(list: FileList | null) {
    if (!list || list.length === 0) return;
    const picked: PickedFile[] = Array.from(list, (file) => ({
      path: file.webkitRelativePath || file.name,
      file,
    }));
    setUploading(true);
    setUploadError(null);
    try {
      const overlay = await uploadSkillOverlay({ picked, label: picked[0]?.path.split("/")[0] });
      await queryClient.invalidateQueries({ queryKey: ["skill-overlays", devUserId] });
      onChange({ overlayId: overlay.overlayId, compare });
    } catch (cause) {
      setUploadError(cause instanceof Error ? cause.message : "Skill upload failed");
    } finally {
      setUploading(false);
    }
  }

  const chosen = overlays.data?.find((overlay) => overlay.overlayId === overlayId);
  return (
    <div data-launch-step="prompts" className="grid justify-items-start gap-1 sm:col-span-2 lg:col-span-3">
      <label className="grid gap-1 font-mono text-[11px] text-faint">
        Prompts
        <select
          aria-label="Prompts"
          className="input w-72"
          disabled={disabled || uploading}
          value={overlayId}
          onChange={(event) => onChange({ overlayId: event.target.value, compare })}
        >
          <option value="">The task image&apos;s own skills</option>
          {(overlays.data ?? []).map((overlay) => (
            <option key={overlay.overlayId} value={overlay.overlayId}>
              {`${skillOverlayName(overlay)} · ${overlay.folders.length} ${overlay.folders.length === 1 ? "folder" : "folders"} · ${overlay.createdAt.slice(0, 10)}`}
            </option>
          ))}
        </select>
      </label>
      <label className="flex items-center gap-1.5 font-mono text-[11px] text-muted">
        Upload a skills folder
        <input
          type="file"
          aria-label="Upload a skills folder"
          disabled={disabled || uploading}
          // Folder pickers are not in React's input types yet.
          {...{ webkitdirectory: "", directory: "" }}
          onChange={(event) => {
            void upload(event.target.files);
            event.target.value = "";
          }}
        />
      </label>
      {uploading ? <span className="font-mono text-[11px] text-faint">uploading…</span> : null}
      {uploadError ? <span role="alert" className="font-mono text-[11px] text-warn">{uploadError}</span> : null}
      {chosen ? (
        <span className="font-mono text-[11px] text-muted">
          {`Replaces ${chosen.folders.join(", ")} in each task image; other skills stay as built.`}
        </span>
      ) : null}
      {overlayId && canCompare ? (
        <label className="flex items-center gap-1.5 font-mono text-[11px] text-muted">
          <input
            type="checkbox"
            aria-label="Also run the image's own skills to compare"
            checked={compare}
            // An upload's completion writes back the choice it started with.
            disabled={disabled || uploading}
            onChange={(event) => onChange({ overlayId, compare: event.target.checked })}
          />
          Also run the image&apos;s own skills to compare
        </label>
      ) : null}
    </div>
  );
}
