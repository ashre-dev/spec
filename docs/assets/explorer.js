// Protocol explorer: tabs of real ASHRE exchanges (data from exchanges.js, generated from the
// running protocol). Shared by the landing page and the docs. No dependencies.

const esc = (s) => String(s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

/** JSON → highlighted HTML. Input is escaped before any markup is added. */
export function highlightJson(value) {
  const text = esc(JSON.stringify(value, null, 2));
  return text.replace(
    /(&quot;(?:[^&]|&(?!quot;))*?&quot;)(\s*:)?|\b(true|false|null)\b|(-?\b\d+(?:\.\d+)?(?:[eE][+-]?\d+)?\b)/g,
    (m, str, colon, lit, num) => {
      if (str) return colon ? `<span class="j-key">${str}</span>${colon}` : `<span class="j-str">${str}</span>`;
      if (lit) return `<span class="j-lit">${lit}</span>`;
      if (num) return `<span class="j-num">${num}</span>`;
      return m;
    },
  );
}

function statusText(code) {
  return { 200: "200 OK", 201: "201 Created", 402: "402 Payment Required", 404: "404 Not Found" }[code] || String(code);
}

function el(tag, attrs = {}, ...kids) {
  const n = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k === "class") n.className = v;
    else if (k === "html") n.innerHTML = v; // only ever highlightJson() output
    else if (k === "text") n.textContent = v;
    else n.setAttribute(k, v);
  }
  for (const kid of kids) if (kid) n.append(kid);
  return n;
}

async function copy(text, button) {
  try {
    await navigator.clipboard.writeText(text);
    button.textContent = "Copied";
  } catch {
    button.textContent = "Select & copy";
  }
  setTimeout(() => (button.textContent = "Copy"), 1600);
}

function codeBlock(label, value, extra) {
  const raw = typeof value === "string" ? value : JSON.stringify(value, null, 2);
  const btn = el("button", { class: "x-copy", type: "button", text: "Copy" });
  btn.addEventListener("click", () => copy(raw, btn));
  const pre = el("pre", { class: "x-pre" }, el("code", typeof value === "string"
    ? { class: "x-line", text: value }
    : { html: highlightJson(value) }));
  return el("div", { class: "x-block" }, el("div", { class: "x-block-head" }, el("span", { class: "x-label", text: label }), extra || null, btn), pre);
}

/**
 * Mount the explorer.
 * @param {HTMLElement} root  container with data-explorer
 * @param {{tabs: Array}} data  default export of exchanges.js
 */
export function mountExplorer(root, data) {
  const reduce = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  const tabs = data.tabs;
  const list = el("div", { class: "x-tabs", role: "tablist", "aria-label": "Protocol steps" });
  const panel = el("div", { class: "x-panel", role: "tabpanel", tabindex: "0" });
  const buttons = tabs.map((tab, i) => {
    const b = el("button", { class: "x-tab", role: "tab", type: "button", id: `x-tab-${tab.id}`, "aria-selected": "false",
                             "aria-controls": "x-panel", tabindex: "-1" },
      el("span", { class: "x-tab-n", text: String(i + 1).padStart(2, "0") }), el("span", { text: tab.label }));
    b.addEventListener("click", () => select(i, true));
    b.addEventListener("keydown", (e) => {
      if (e.key === "ArrowRight" || e.key === "ArrowLeft") {
        e.preventDefault();
        const next = (i + (e.key === "ArrowRight" ? 1 : -1) + tabs.length) % tabs.length;
        select(next, true);
        buttons[next].focus();
      }
    });
    list.append(b);
    return b;
  });
  panel.id = "x-panel";
  root.replaceChildren(list, panel);

  let timers = [];
  function select(i, user) {
    timers.forEach(clearTimeout);
    timers = [];
    buttons.forEach((b, j) => {
      b.setAttribute("aria-selected", String(i === j));
      b.tabIndex = i === j ? 0 : -1;
    });
    const tab = tabs[i];
    panel.setAttribute("aria-labelledby", `x-tab-${tab.id}`);
    const steps = tab.steps.map((step) => {
      const chip = el("span", { class: `x-status s-${step.status}`, text: statusText(step.status) });
      const wrapS = el("div", { class: "x-step" },
        el("div", { class: "x-who", text: step.who }),
        codeBlock(typeof step.request === "string" ? "HTTP" : "JSON-RPC request", step.request),
        codeBlock("response", step.response, chip));
      return wrapS;
    });
    const replay = el("button", { class: "x-replay", type: "button", text: "↻ Replay" });
    replay.addEventListener("click", () => select(i, true));
    panel.replaceChildren(
      el("div", { class: "x-intro" }, el("h3", { text: tab.title }), el("p", { text: tab.text }), replay),
      el("div", { class: "x-steps" }, ...steps),
    );
    steps.forEach((s, k) => {
      if (reduce || !user) { s.classList.add("in"); return; }
      timers.push(setTimeout(() => s.classList.add("in"), 120 + k * 420));
    });
  }
  select(0, false);
  return { select };
}
