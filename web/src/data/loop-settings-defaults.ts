// Printed verbatim by trace-to-skill scripts/print_settings.py at commit f0984926 (PR 203); delete this copy after the refinement service's first release.
import defaultsDocument from "./loop-settings-defaults.json";
import { parseRefinementSettings, type RefinementSettings } from "./refinement-client";

/** Default workflow and lane loop settings shown only while the refinement service is not switched on yet. */
export const DEFAULT_LOOP_SETTINGS: RefinementSettings = parseRefinementSettings(defaultsDocument, "new");
