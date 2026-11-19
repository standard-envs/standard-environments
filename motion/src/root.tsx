import "./style.css";
import { Composition } from "remotion";
import { HowItStarts } from "./compositions/how-it-starts";
import { LandingCampaignsLoop } from "./compositions/landing-loops";

/** Every composition the motion package can render. */
export function Root() {
  return (
    <>
      <Composition id="how-it-starts" component={HowItStarts} durationInFrames={900} fps={30} width={1280} height={720} />
      <Composition id="landing-campaigns" component={LandingCampaignsLoop} durationInFrames={240} fps={30} width={1280} height={800} />
    </>
  );
}
