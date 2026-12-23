// Toasts: max 3, newest on top, auto-dismiss after 5 s (errors stay until closed).

import { h } from "../dom.js";

const ICONS = { ok: "✓", error: "✕", info: "ⓘ" };
const MAX = 3;

export function toast(kind, text, { action = null, timeout = 5000 } = {}) {
  const host = document.getElementById("toasts");
  if (!host) return null;
  const close = () => el.remove();
  const el = h("div", { class: "toast", dataset: { kind }, role: kind === "error" ? "alert" : null },
    h("span", { class: "toast-icon", "aria-hidden": "true", text: ICONS[kind] || "•" }),
    h("span", { class: "toast-text", text }),
    action ? h("button", { class: "btn-link", type: "button", text: action.label, onclick: () => { close(); action.onClick(); } }) : null,
    h("button", { class: "btn btn-ghost btn-sm", type: "button", "aria-label": "Dismiss", text: "✕", onclick: close }),
  );
  host.prepend(el);
  while (host.children.length > MAX) host.lastElementChild.remove();
  if (kind !== "error" && timeout) setTimeout(close, timeout);
  return el;
}

export const ok = (text, opts) => toast("ok", text, opts);
export const error = (text, opts) => toast("error", text, opts);
export const info = (text, opts) => toast("info", text, opts);
