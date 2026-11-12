import { useCurrentFrame } from "remotion";
import { CampaignSetupFields } from "@/components/campaign-board/campaign-setup";
import raw from "../../fixtures/randombench-convert-filling.raw.json";

/** Setups that ran RandomBench, as its leaderboard lists them. */
const SETUPS = [
  { provider: "antigravity", model: "gemini-3.8-flash", harness: "antigravity-cli", harnessVersion: "1.4.12", reasoningEffort: "high" },
  { provider: "openai", model: "gpt-6.1-terra", harness: "codex", harnessVersion: "0.165.0", reasoningEffort: "xhigh" },
  { provider: "xai", model: "grok-4.7", harness: "grok-build", harnessVersion: "1.0.70", reasoningEffort: "xhigh" },
  { provider: "anthropic", model: "claude-haiku-5-5", harness: "claude-code", harnessVersion: "2.1.309", reasoningEffort: "medium" },
];

/** The board's setup band, stepping through every setup in turn. */
export function SetupBand({ every = 22 }: { every?: number }) {
  const frame = useCurrentFrame();
  const setup = SETUPS[Math.floor(frame / every) % SETUPS.length];
  return (
    <div className="absolute left-1/2 top-[30%] w-[760px]" style={{ transform: "translateX(-50%) scale(1.45)", transformOrigin: "50% 0%" }}>
      <div className="rounded-lg border border-border bg-panel p-4">
        <CampaignSetupFields
          campaign={{
            benchmark: raw.campaign.benchmark,
            benchmarkOrg: raw.campaign.benchmark_org,
            datasetId: raw.campaign.dataset_id,
            customBenchmarkId: raw.campaign.custom_benchmark_id,
            ...setup,
          }}
        />
      </div>
    </div>
  );
}
