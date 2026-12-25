// Render review stills: node stills.mjs 3 9 14.5 ...   (seconds) -> out/still_<s>.png at half size
import path from "node:path";
import { bundle } from "@remotion/bundler";
import { renderStill, selectComposition } from "@remotion/renderer";

const secs = process.argv.slice(2).map(Number);
const serveUrl = await bundle({ entryPoint: path.resolve("src/index.jsx") });
const composition = await selectComposition({ serveUrl, id: "Park" });
console.log("duration", composition.durationInFrames / composition.fps, "s");
for (const s of secs) {
  await renderStill({ composition, serveUrl, output: `out/still_${String(s).padStart(5, "0")}.png`, frame: Math.round(s * composition.fps), scale: 0.5 });
}
console.log("ok", secs.length);
