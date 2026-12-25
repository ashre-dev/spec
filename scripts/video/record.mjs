// Render the explainer frame by frame through Chrome DevTools Protocol.
//   node record.mjs <cdpPort> <playerUrl> <outDir> stills <t1,t2,...>   → PNG stills for review
//   node record.mjs <cdpPort> <playerUrl> <outDir> frames <fps>         → JPEG frames f_00000.jpg … for ffmpeg
// The player exposes startPlayer() → total seconds and renderAt(t) (a pure function of t), so every frame is
// deterministic regardless of how long a screenshot takes.
import { mkdirSync, writeFileSync } from "node:fs";

const [, , port, url, outDir, mode, arg] = process.argv;
mkdirSync(outDir, { recursive: true });
const target = await (await fetch(`http://127.0.0.1:${port}/json/new?about:blank`, { method: "PUT" })).json();
const ws = new WebSocket(target.webSocketDebuggerUrl);
let id = 0; const pending = new Map(); const errors = [];
const call = (method, params = {}) => new Promise((res) => { const i = ++id; pending.set(i, res); ws.send(JSON.stringify({ id: i, method, params })); });
ws.onmessage = (m) => {
  const msg = JSON.parse(m.data);
  if (msg.id && pending.has(msg.id)) { pending.get(msg.id)(msg.result); pending.delete(msg.id); }
  if (msg.method === "Runtime.exceptionThrown") errors.push(msg.params.exceptionDetails.exception?.description || msg.params.exceptionDetails.text);
};
await new Promise((r) => (ws.onopen = r));
await call("Page.enable"); await call("Runtime.enable"); await call("Network.enable");
await call("Network.setCacheDisabled", { cacheDisabled: true });
await call("Emulation.setDeviceMetricsOverride", { width: 1280, height: 720, deviceScaleFactor: 1.5, mobile: false });
await call("Page.navigate", { url });
await new Promise((r) => setTimeout(r, 2500));
const { result: tot } = await call("Runtime.evaluate", { expression: "startPlayer()", awaitPromise: true, returnByValue: true });
const total = tot.value;
console.log("total seconds:", total, "errors:", errors.length ? errors : "none");

async function shot(t, file, format) {
  await call("Runtime.evaluate", { expression: `renderAt(${t})` });
  const s = await call("Page.captureScreenshot", format === "png" ? { format: "png" } : { format: "jpeg", quality: 92 });
  writeFileSync(file, Buffer.from(s.data, "base64"));
}

if (mode === "stills") {
  for (const t of arg.split(",").map(Number)) await shot(t, `${outDir}/still_${String(t).padStart(6, "0")}.png`, "png");
} else {
  const fps = Number(arg || 30), n = Math.ceil(total * fps);
  for (let i = 0; i < n; i++) {
    await shot(i / fps, `${outDir}/f_${String(i).padStart(5, "0")}.jpg`, "jpeg");
    if (i % 300 === 0) console.log(`frame ${i}/${n}`);
  }
  console.log(`wrote ${n} frames`);
}
if (errors.length) console.log("JS errors:", errors);
await fetch(`http://127.0.0.1:${port}/json/close/${target.id}`); ws.close();
process.exit(0);
