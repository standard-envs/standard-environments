import "./style.css";
import { Composition } from "remotion";
import { HowItStarts } from "./compositions/how-it-starts";

/** Every composition the motion package can render. */
export function Root() {
  return <Composition id="how-it-starts" component={HowItStarts} durationInFrames={900} fps={30} width={1280} height={720} />;
}
