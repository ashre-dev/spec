// Read-only JSON viewer built from text nodes only (no HTML parsing), with light syntax colouring and Copy.

import { copyText, h } from "../dom.js";
import { ok as toastOk, error as toastError } from "./toast.js";

const TOKEN = /("(?:\\.|[^"\\])*")(\s*:)?|\b(true|false|null)\b|(-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)/g;

export function prettyJson(value) {
  if (value === undefined) return "";
  try { return JSON.stringify(value, null, 2); } catch { return String(value); }
}

/** A <pre> with spans for keys, strings, numbers and literals. */
export function jsonCode(value) {
  const text = prettyJson(value);
  const pre = h("pre", { tabindex: "0" });
  const code = h("code");
  let last = 0;
  for (const m of text.matchAll(TOKEN)) {
    if (m.index > last) code.append(document.createTextNode(text.slice(last, m.index)));
    if (m[1] !== undefined) {
      code.append(h("span", { class: m[2] ? "j-key" : "j-str", text: m[1] }));
      if (m[2]) code.append(document.createTextNode(m[2]));
    } else if (m[3] !== undefined) {
      code.append(h("span", { class: "j-lit", text: m[3] }));
    } else {
      code.append(h("span", { class: "j-num", text: m[4] }));
    }
    last = m.index + m[0].length;
  }
  if (last < text.length) code.append(document.createTextNode(text.slice(last)));
  pre.append(code);
  return pre;
}

/** `.json-pane[data-part]` with a header and a Copy button (copies the redacted JSON). */
export function jsonPane(value, part, label) {
  const text = value === null || value === undefined ? "null" : prettyJson(value);
  return h("div", { class: "json-pane", dataset: { part } },
    h("div", { class: "json-pane-head" },
      h("span", { text: label || (part === "request" ? "Request" : part === "response" ? "Response" : part) }),
      h("button", {
        class: "btn btn-ghost btn-sm", type: "button", dataset: { action: "copy" }, text: "Copy",
        "aria-label": `Copy ${label || part} JSON`,
        onclick: async () => { (await copyText(text)) ? toastOk("Copied") : toastError("Could not copy"); },
      }),
    ),
    jsonCode(value === undefined ? null : value),
  );
}
