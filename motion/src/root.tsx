import "./style.css";
import { Composition } from "remotion";
import { GridTest } from "./compositions/grid-test";

/** Every composition the motion package can render. */
export function Root() {
  return <Composition id="grid-test" component={GridTest} durationInFrames={300} fps={30} width={1280} height={720} />;
}
