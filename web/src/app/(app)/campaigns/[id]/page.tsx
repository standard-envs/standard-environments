import type { Metadata } from "next";

import { CampaignBoard } from "./campaign-board";

export const metadata: Metadata = { title: "Campaign" };

/** One campaign's board, told what differed when a duplicate start landed on it. */
export default async function CampaignPage({
  params,
  searchParams,
}: {
  params: Promise<{ id: string }>;
  searchParams: Promise<{ duplicate?: string | string[] }>;
}) {
  const [{ id }, { duplicate }] = await Promise.all([params, searchParams]);
  return (
    <CampaignBoard
      campaignId={id}
      duplicateOf={duplicate === undefined ? null : [duplicate].flat().join(",").split(",").filter(Boolean)}
    />
  );
}
