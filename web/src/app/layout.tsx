import type { Metadata } from "next";

import { Providers } from "@/components/providers";

import "./globals.css";

export const metadata: Metadata = {
  title: "ng",
  description: "Task authoring, execution, and grading.",
};

/**
 * Applied before first paint so a light-theme user never sees a dark flash.
 * Dark is the default when nothing is stored (dark-first, SPEC §6.4).
 */
const THEME_SCRIPT = `
try {
  var t = localStorage.getItem("ng.theme");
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
        <Providers>{children}</Providers>
      </body>
    </html>
  );
}
