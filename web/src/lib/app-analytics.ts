import { PostHog, type CaptureResult, type PostHogConfig } from "posthog-js/no-external";
import "posthog-js/dist/posthog-recorder";

export interface AnalyticsPage {
  /** Local comparison only. */
  readonly pathname: string;
  readonly page: string;
  readonly personProperties: {
    email: string | null;
    organization_id: string | null;
    building?: string;
    heard_about?: string;
  };
}

type AllowedPage = () => AnalyticsPage | null;

/** Rebuild the envelope because the SDK adds entry URLs, referrers and initial person properties. */
function cleanEvent({ event, properties, uuid, timestamp }: CaptureResult, current: AnalyticsPage | null): CaptureResult | null {
  if (!current) return null;
  const { token, distinct_id, $session_id, $window_id, $lib, $lib_version, $device_id, $is_identified, $process_person_profile } = properties;
  const base = { token, distinct_id, $session_id, $window_id, $lib, $lib_version, $device_id, $is_identified, $process_person_profile };
  if (event === "$snapshot") {
    const { $snapshot_bytes, $snapshot_data, $snapshot_host } = properties;
    return { event, uuid, timestamp, properties: { ...base, $snapshot_bytes, $snapshot_data, $snapshot_host } };
  }
  const address = { $pathname: current.page, $current_url: location.origin + current.page };
  if (event === "$identify" || event === "$set") {
    return { event, uuid, timestamp, $set: current.personProperties, properties: { ...base, ...address, $anon_distinct_id: properties.$anon_distinct_id } };
  }
  if (event === "$pageview") return { event, uuid, timestamp, properties: { ...base, ...address } };
  if (event === "click") return { event, uuid, timestamp, properties: { ...base, ...address, control: properties.control } };
  return null;
}

/** The recorder has its own URL channel independent of the page view. */
function recordingOptions(allowedPage: AllowedPage): PostHogConfig["session_recording"] {
  return {
    maskAllInputs: true,
    maskTextSelector: "*",
    maskAllElementAttributes: true,
    blockSelector: "script, style, iframe, object, embed, canvas, img, video, audio, select, [contenteditable], [role=dialog], [hidden], [data-analytics-choice]",
    slimDOMOptions: "all",
    captureCanvas: { recordCanvas: false },
    captureJsonLd: false,
    recordCrossOriginIframes: false,
    recordHeaders: false,
    recordBody: false,
    full_snapshot_interval_millis: 0,
    maskCapturedNetworkRequestFn: /** Replace page metadata and discard resource requests. */ (request) => {
      const current = allowedPage();
      if (!current || request.method || request.name !== location.href.split("#")[0] && request.name !== location.href) return null;
      return { ...request, name: location.origin + current.page };
    },
  };
}

/** Describe a click without reading labels, values, addresses, IDs or custom attributes. */
function controlFor(target: EventTarget | null): string {
  if (!(target instanceof Element)) return "page";
  const control = target.closest("button, a, input, select, textarea, [role=button], [role=tab]");
  if (control?.matches("[role=tab]")) return "tab";
  if (control?.matches("[role=button]")) return "button";
  return control?.localName ?? "page";
}

/** Own one SDK instance for the lifetime of a permitted account and route tree. */
export function startAnalytics(project: string, account: string, allowedPage: AllowedPage) {
  const client = new PostHog();
  let previous: AnalyticsPage | undefined;
  /** Update the person independently of navigation, including changes from the live replica. */
  const update = () => {
    const current = allowedPage();
    if (!current) return;
    if (!previous) client.identify(account, current.personProperties);
    else if (previous.personProperties !== current.personProperties) client.setPersonProperties(current.personProperties);
    if (previous?.pathname !== current.pathname) client.capture("$pageview");
    previous = current;
  };
  /** Record the control category while the browser is still on this page. */
  const click = (event: MouseEvent) => {
    if (event.target instanceof Element && event.target.closest("[data-analytics-choice]")) return;
    if (allowedPage()) client.capture("click", { control: controlFor(event.target) });
  };
  /** Stop producers and discard any pending recording after revocation. */
  const stop = () => {
    document.removeEventListener("click", click, true);
    client.stopSessionRecording();
    void client.shutdown();
  };
  try {
    client.init(project, {
      api_host: "https://us.i.posthog.com",
      persistence: "memory",
      disable_persistence: true,
      bootstrap: { distinctID: account, isIdentifiedID: true },
      autocapture: false,
      capture_pageview: false,
      capture_pageleave: false,
      capture_performance: false,
      capture_heatmaps: false,
      capture_dead_clicks: false,
      capture_exceptions: false,
      rageclick: false,
      save_referrer: false,
      save_campaign_params: false,
      disable_external_dependency_loading: true,
      disable_surveys: true,
      disable_conversations: true,
      advanced_disable_feature_flags: true,
      advanced_disable_feature_flags_on_first_load: true,
      remote_config_refresh_interval_ms: 0,
      request_batching: false,
      // Native async request compression can dispatch after the consent check.
      disable_compression: true,
      enable_recording_console_log: false,
      disable_session_recording: true,
      session_recording: recordingOptions(allowedPage),
      before_send: /** Apply current consent to manual events and replay flushes alike. */ (event) => cleanEvent(event, allowedPage()),
    });
    // The pinned SDK retries after before_send, even on shutdown. Use its direct dispatch path.
    client._retryQueue?.unload();
    client._retryQueue = undefined;
    update();
    client.startSessionRecording();
    document.addEventListener("click", click, true);
  } catch (error) {
    stop();
    throw error;
  }
  return { update, stop };
}
