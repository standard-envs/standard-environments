import type { Metadata } from "next";

import { HarnessLibrary } from "./library";

export const metadata: Metadata = { title: "Harnesses" };

/** The source-focused harness library. */
export default function HarnessesPage() {
  return <HarnessLibrary />;
}
