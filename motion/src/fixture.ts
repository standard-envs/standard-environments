import { campaignTaskWireSchema, taskFromWire, type CampaignTask } from "@/data/campaigns-client";
import raw from "../fixtures/randombench-convert-filling.raw.json";

/** The recorded campaign's tiles, parsed and named exactly as the app does. */
export const recordedTiles: readonly CampaignTask[] = raw.tasks.items.map(/** Parse one recorded wire item into an app tile. */ (item) => taskFromWire(campaignTaskWireSchema.parse(item)));

/** The recorded campaign's task total. */
export const recordedTaskTotal: number = raw.tasks.total;
