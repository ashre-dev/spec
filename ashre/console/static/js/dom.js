// Tiny DOM helpers. Everything is built with createElement/textContent: vendor-controlled strings
// (product names, notices, error messages, raw JSON) are never parsed as HTML.

const BOOL_PROPS = new Set(["disabled", "hidden", "checked", "selected", "required", "readOnly", "multiple"]);

/**
 * h("button", {class: "btn", dataset: {sku}, "aria-label": "…", onclick: fn}, "text", child, [more])
 * Attributes: `class`, `text` (textContent), `dataset`, `style` (object of CSS properties),
 * `on<event>` (listener), boolean properties, anything else → setAttribute (null/false skipped).
 */
export function h(tag, attrs = {}, ...children) {
  const el = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs || {})) {
    if (value === null || value === undefined || value === false) continue;
    if (key === "class") el.className = Array.isArray(value) ? value.filter(Boolean).join(" ") : value;
    else if (key === "text") el.textContent = String(value);
    else if (key === "dataset") for (const [k, v] of Object.entries(value)) { if (v !== null && v !== undefined) el.dataset[k] = String(v); }
    else if (key === "style") for (const [k, v] of Object.entries(value)) { if (k.startsWith("--")) el.style.setProperty(k, v); else el.style[k] = v; }
    else if (key.startsWith("on") && typeof value === "function") el.addEventListener(key.slice(2), value);
    else if (BOOL_PROPS.has(key)) el[key] = Boolean(value);
    else if (key === "value") el.value = value;
    else el.setAttribute(key, value === true ? "" : String(value));
  }
  append(el, children);
  return el;
}

export function append(el, children) {
  for (const child of children.flat(Infinity)) {
    if (child === null || child === undefined || child === false) continue;
    el.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return el;
}

export function clear(el) {
  while (el && el.firstChild) el.removeChild(el.firstChild);
  return el;
}

export function replace(el, ...children) {
  clear(el);
  return append(el, children);
}

export const $ = (sel, root = document) => root.querySelector(sel);
export const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

export function spinner(label) {
  return h("span", { class: "spinner", role: label ? "status" : null, "aria-label": label || null, "aria-hidden": label ? null : "true" });
}

/** Set a button into a busy state (spinner + label) and return a function that restores it. */
export function busy(button, label) {
  const saved = Array.from(button.childNodes);
  const wasDisabled = button.disabled;
  button.disabled = true;
  button.setAttribute("aria-busy", "true");
  replace(button, spinner(), label);
  return () => {
    replace(button, ...saved);
    button.disabled = wasDisabled;
    button.removeAttribute("aria-busy");
  };
}

export function prefersReducedMotion() {
  return window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
}

export function debounce(fn, ms) {
  let t = null;
  const wrapped = (...args) => { clearTimeout(t); t = setTimeout(() => fn(...args), ms); };
  wrapped.cancel = () => clearTimeout(t);
  return wrapped;
}

/** Focus the screen heading (route change rule). */
export function focusHeading(root) {
  const h1 = root.querySelector("h1");
  if (h1) { h1.setAttribute("tabindex", "-1"); h1.focus({ preventScroll: true }); }
}

export async function copyText(text) {
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch {
    const ta = h("textarea", { class: "sr-only" });
    ta.value = text;
    document.body.append(ta);
    ta.select();
    let ok = false;
    try { ok = document.execCommand("copy"); } catch { ok = false; }
    ta.remove();
    return ok;
  }
}

export function storage(kind = "local") {
  const get = () => { try { return kind === "local" ? window.localStorage : window.sessionStorage; } catch { return null; } };
  return {
    get(key) { try { return get()?.getItem(key) ?? null; } catch { return null; } },
    set(key, value) { try { get()?.setItem(key, value); } catch { /* private mode */ } },
    remove(key) { try { get()?.removeItem(key); } catch { /* private mode */ } },
  };
}
