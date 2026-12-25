import { Composition, registerRoot } from "remotion";
import { Park, TOTAL } from "./Park";

const Root = () => (
  <Composition id="Park" component={Park} durationInFrames={TOTAL} fps={30} width={1920} height={1080} />
);

registerRoot(Root);
