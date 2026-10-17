/** Lucide's Boxes glyph on its 24-unit grid, as plain paths: lucide-react's icons are client-only. */
const BOXES_PATHS = [
  "M2.97 12.92A2 2 0 0 0 2 14.63v3.24a2 2 0 0 0 .97 1.71l3 1.8a2 2 0 0 0 2.06 0L12 19v-5.5l-5-3-4.03 2.42Z",
  "m7 16.5-4.74-2.85",
  "m7 16.5 5-3",
  "M7 16.5v5.17",
  "M12 13.5V19l3.97 2.38a2 2 0 0 0 2.06 0l3-1.8a2 2 0 0 0 .97-1.71v-3.24a2 2 0 0 0-.97-1.71L17 10.5l-5 3Z",
  "m17 16.5-5-3",
  "m17 16.5 4.74-2.85",
  "M17 16.5v5.17",
  "M7.97 4.42A2 2 0 0 0 7 6.13v4.37l5 3 5-3V6.13a2 2 0 0 0-.97-1.71l-3-1.8a2 2 0 0 0-2.06 0l-3 1.8Z",
  "M12 8 7.26 5.15",
  "m12 8 4.74-2.85",
  "M12 13.5V8",
];

/** The header's mark for next/og image routes; the hex values are the dark theme's accent tile, as next/og has no CSS variables. */
export function BrandMark({ size }: { size: number }) {
  return (
    <div
      style={{
        display: "flex",
        alignItems: "center",
        justifyContent: "center",
        width: size,
        height: size,
        borderRadius: size * 0.375,
        border: `${size / 32}px solid #3d7e9c`,
        background: "#29414e",
      }}
    >
      <svg
        width={size * 0.74}
        height={size * 0.74}
        viewBox="0 0 24 24"
        fill="none"
        stroke="#56c9fb"
        strokeWidth={2.4}
        strokeLinecap="round"
        strokeLinejoin="round"
      >
        {BOXES_PATHS.map((d) => <path key={d} d={d} />)}
      </svg>
    </div>
  );
}
