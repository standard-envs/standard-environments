import { UNAVAILABLE } from "@/components/workflow-refinement";
import { DatasetRequestError } from "@/data/dataset-client";

/** Describe an artifact write failure and the recovery that preserves its intent. */
export function artifactWriteFailure(error: Error): { message: string; recovery?: "retry" | "reload" } {
  if (error instanceof TypeError) return { message: UNAVAILABLE, recovery: "retry" };
  if (!(error instanceof DatasetRequestError)) return { message: "Could not complete this change." };

  const { status, message } = error;
  if (status >= 200 && status < 300) {
    return { message: "Could not confirm this change. Retry to recover the result.", recovery: "retry" };
  }
  if (status === 408 || status === 429 || status >= 500) return { message: UNAVAILABLE, recovery: "retry" };
  if (status === 401) return { message: "Sign in to make this change." };
  if (status === 404) return { message: "The item could not be found." };
  if (status === 409) {
    switch (message) {
      case "revision_changed":
        return { message: "This artifact changed. Reload its manifest to review the latest revision.", recovery: "reload" };
      case "artifact_in_use":
        return { message: "This artifact is in use." };
      case "artifact_unavailable":
        return { message: "This artifact is unavailable." };
      case "request_conflict":
        return { message: "This request conflicts with an earlier change." };
    }
  }
  return { message };
}
