import defaultsDocument from "./loop-settings-defaults.json";
import { parseRefinementSettings, type RefinementSettings } from "./refinement-client";

/** Verbatim dev Loop settings defaults (`print_settings.py`), shown read-only before refinement is switched on. */
export const DEFAULT_LOOP_SETTINGS: RefinementSettings = parseRefinementSettings(defaultsDocument, "new");
