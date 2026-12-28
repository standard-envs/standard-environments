import type { Metadata } from "next";

import { AnalyticsConsentProvider } from "@/components/analytics-consent";
import { Providers } from "@/components/providers";
import { analyticsSettings } from "@/lib/analytics-settings";
import { authConfiguration } from "@/lib/auth-config";
import { SITE_DESCRIPTION, SITE_NAME } from "@/lib/site";

import "./globals.css";

// The build has no deployed origin, so a prerendered page (the 404) would bake localhost
// into its preview tags; every page renders per request instead.
export const dynamic = "force-dynamic";

/** Link previews need absolute image URLs, and the deployed origin is known only at runtime. */
export function generateMetadata(): Metadata {
  return {
    metadataBase: new URL(authConfiguration().origin),
    title: SITE_NAME,
    description: SITE_DESCRIPTION,
    openGraph: { type: "website", siteName: SITE_NAME, title: SITE_NAME, description: SITE_DESCRIPTION },
    twitter: { card: "summary_large_image", title: SITE_NAME, description: SITE_DESCRIPTION },
  };
}

/**
 * Applied before first paint so a light-theme user never sees a dark flash.
 * Dark is the default when nothing is stored (dark-first, SPEC §6.4).
 */
const THEME_SCRIPT = `
try {
  var t = localStorage.getItem("ge.theme");
  document.documentElement.dataset.theme = t === "light" ? "light" : "dark";
} catch (e) {
  document.documentElement.dataset.theme = "dark";
}`;

export default function RootLayout({
  children,
}: Readonly<{ children: React.ReactNode }>) {
  return (
    <html lang="en" data-theme="dark" suppressHydrationWarning>
      <head>
        <script dangerouslySetInnerHTML={{ __html: THEME_SCRIPT }} />
      </head>
      <body className="antialiased">
        <AnalyticsConsentProvider settings={analyticsSettings()}>
          <Providers>{children}</Providers>
        </AnalyticsConsentProvider>
      </body>
    </html>
  );
}
