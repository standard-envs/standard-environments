import { interpolate, useCurrentFrame } from "remotion";

/** A beat's eyebrow and one short line, rising in over its first half second. */
export function BeatLabel({ step, eyebrow, line }: { step: string; eyebrow: string; line: string }) {
  const frame = useCurrentFrame();
  const shown = interpolate(frame, [0, 15], [0, 1], { extrapolateRight: "clamp" });
  return (
    <>
    <div className="absolute inset-x-0 bottom-0 z-10 h-44 bg-gradient-to-t from-bg via-bg/90 to-transparent" style={{ opacity: shown }} />
    <div className="absolute bottom-10 left-14 z-10" style={{ opacity: shown, transform: `translateY(${(1 - shown) * 10}px)` }}>
      <p className="font-mono text-[11px] uppercase tracking-[0.2em] text-accent">{step} · {eyebrow}</p>
      <p className="mt-1 text-[26px] font-semibold leading-tight text-text">{line}</p>
    </div>
    </>
  );
}
