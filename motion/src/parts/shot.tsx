import { AbsoluteFill, Img, interpolate, staticFile, useCurrentFrame, useVideoConfig } from "remotion";
import screens from "../../fixtures/screens.json";

type ScreenName = keyof typeof screens;

/** A recorded screen that pans its first target toward the centre, zooms in, and rings every target. */
export function Shot({ name, zoomTo = 1.45, pan: panning = true }: { name: ScreenName; zoomTo?: number; pan?: boolean }) {
  const frame = useCurrentFrame();
  const { width, height, durationInFrames } = useVideoConfig();
  const screen = screens[name];
  const fit = Math.min(width / screen.w, height / screen.h);
  const left = (width - screen.w * fit) / 2;
  const top = (height - screen.h * fit) / 2;
  const [focus] = screen.targets;
  const originX = left + (focus.x + focus.width / 2) * fit;
  const originY = top + (focus.y + focus.height / 2) * fit;
  const zoom = interpolate(frame, [0, durationInFrames], [1, zoomTo], { extrapolateRight: "clamp" });
  const pan = panning ? interpolate(frame, [0, durationInFrames], [0, 1], { extrapolateRight: "clamp" }) : 0;
  const shiftX = (width / 2 - originX) * pan;
  const shiftY = (height * 0.42 - originY) * pan;
  const ring = interpolate(frame % 30, [0, 15, 30], [0.55, 1, 0.55]);
  const fade = interpolate(frame, [0, 8, durationInFrames - 8, durationInFrames], [0, 1, 1, 0]);
  return (
    <AbsoluteFill className="bg-bg" style={{ opacity: fade }}>
      <div className="absolute inset-0" style={{ transform: `translate(${shiftX}px, ${shiftY}px) scale(${zoom})`, transformOrigin: `${originX}px ${originY}px` }}>
        <Img src={staticFile(screen.file)} className="absolute" style={{ left, top, width: screen.w * fit, height: screen.h * fit }} />
        {screen.targets.map(/** Draw one focus ring over the screen. */ (target, index) => (
          <div
            key={index}
            className="absolute rounded-md border-2 border-accent"
            style={{ left: left + target.x * fit - 6, top: top + target.y * fit - 6, width: target.width * fit + 12, height: target.height * fit + 12, opacity: ring, boxShadow: "0 0 24px var(--accent)" }}
          />
        ))}
      </div>
    </AbsoluteFill>
  );
}
