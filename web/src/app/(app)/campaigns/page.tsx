import type { Metadata } from "next";

import { CampaignsIndex } from "./campaigns-index";

export const metadata: Metadata = { title: "Campaigns" };

/** The Campaigns tab. */
export default function CampaignsPage() {
  return <CampaignsIndex />;
}
