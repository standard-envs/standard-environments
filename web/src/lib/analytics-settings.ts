/** The key of each analytics service this deployment uses; null when it has none. */
export interface AnalyticsSettings {
  readonly gtmId: string | null;
  readonly posthogKey: string | null;
}

/** Read the keys from the running server's environment; with none set, no bar shows and nothing loads. */
export function analyticsSettings(): AnalyticsSettings {
  return {
    gtmId: process.env.GE_WEB_GTM_ID?.trim() || null,
    posthogKey: process.env.GE_WEB_POSTHOG_KEY?.trim() || null,
  };
}
