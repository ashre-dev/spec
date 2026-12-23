// Console bootstrap: theme, tab bar, hash router, stack status and the global banner.

import { get } from "./api.js";
import { t } from "./copy.js";
import { $, clear, focusHeading, h, storage } from "./dom.js";
import * as shop from "./views/shop.js";
import * as orders from "./views/orders.js";
import * as merchants from "./views/merchants.js";
import * as registry from "./views/registry.js";

const THEME_KEY = "ashre-console-theme";
const local = storage("local");

const FALLBACK_CONFIG = {
  currency: "EUR", defaults: { ships_to: "FI", query_budget: "0.50" }, budget_limits: { min: "0.01", max: "5.00" },
  countries: [{ code: "FI", name: "Finland" }], registry_url: "", merchants_enabled: true, agent_available: true,
};

const app = { config: null, current: null, routeKey: null };

// ------------------------------------------------------------------ theme

function effectiveTheme() {
  const attr = document.documentElement.dataset.theme;
  if (attr) return attr;
  return window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
}

function paintThemeToggle() {
  const btn = $("#theme-toggle");
  const dark = effectiveTheme() === "dark";
  btn.setAttribute("aria-label", dark ? "Switch to light theme" : "Switch to dark theme");
  btn.querySelector(".theme-icon").textContent = dark ? "☀" : "☾";
}

function initTheme() {
  const saved = local.get(THEME_KEY);
  if (saved === "light" || saved === "dark") document.documentElement.dataset.theme = saved;
  paintThemeToggle();
  $("#theme-toggle").addEventListener("click", () => {
    const next = effectiveTheme() === "dark" ? "light" : "dark";
    document.documentElement.dataset.theme = next;
    local.set(THEME_KEY, next);
    paintThemeToggle();
  });
  if (window.matchMedia) window.matchMedia("(prefers-color-scheme: dark)").addEventListener?.("change", paintThemeToggle);
}

// ------------------------------------------------------------------ tabs

function initTabs() {
  const tabs = Array.from(document.querySelectorAll("#tabs [role=tab]"));
  $("#tabs").addEventListener("keydown", (e) => {
    const i = tabs.indexOf(document.activeElement);
    if (i < 0) return;
    let next = null;
    if (e.key === "ArrowRight") next = tabs[(i + 1) % tabs.length];
    else if (e.key === "ArrowLeft") next = tabs[(i - 1 + tabs.length) % tabs.length];
    else if (e.key === "Home") next = tabs[0];
    else if (e.key === "End") next = tabs[tabs.length - 1];
    if (next) {
      e.preventDefault();
      tabs.forEach((tab) => tab.setAttribute("tabindex", tab === next ? "0" : "-1"));
      next.focus();
    }
  });
}

function selectTab(name) {
  for (const tab of document.querySelectorAll("#tabs [role=tab]")) {
    const selected = tab.id === `tab-${name}`;
    tab.setAttribute("aria-selected", selected ? "true" : "false");
    tab.setAttribute("tabindex", selected ? "0" : "-1");
  }
}

// ------------------------------------------------------------------ banner and stack status

export function banner(text, kind = "warn") {
  const el = $("#global-banner");
  if (!text) { el.hidden = true; clear(el); return; }
  el.dataset.kind = kind;
  el.textContent = text;
  el.hidden = false;
}

function setStackStatus(status, label) {
  const el = $("#stack-status");
  el.dataset.status = status;
  el.querySelector(".stack-label").textContent = label;
}

async function checkStack() {
  try {
    app.config = await get("/api/config");
  } catch {
    setStackStatus("down", "Console unreachable");
    banner(t("generic.network"), "danger");
    return;
  }
  try {
    await get("/api/registry/vendors");
    setStackStatus("ok", "Stack OK");
    banner(app.config.agent_available === false ? "The buyer agent is not available in this console; shopping is disabled." : null);
  } catch {
    setStackStatus("down", "Registry unreachable");
    banner("⚠ Registry unreachable — discovery will fail. Retrying in 30 s.");
  }
}

// ------------------------------------------------------------------ router

function parseHash() {
  const raw = (location.hash || "#/shop").replace(/^#\/?/, "");
  const [path, query = ""] = raw.split("?");
  const parts = path.split("/").filter(Boolean).map(decodeURIComponent);
  return { parts, query: new URLSearchParams(query), path };
}

export function navigate(hash, { replace = false } = {}) {
  if (replace) { history.replaceState(null, "", hash); route(); }
  else location.hash = hash;
}

const TITLES = { shop: "Shop", orders: "Orders", merchants: "Merchants", registry: "Registry" };

function notFound(view) {
  view.append(h("section", { class: "panel" },
    h("h1", { text: t("generic.notFound") }),
    h("p", {}, h("a", { href: "#/shop", text: "Go to Shop" })),
  ));
  return {};
}

async function route() {
  const { parts, query, path } = parseHash();
  const [screen = "shop", id] = parts;
  const routeKey = path;
  const view = $("#view");

  if (app.current && app.routeKey === routeKey.split("?")[0] && typeof app.current.update === "function") {
    app.current.update(query);
    return;
  }
  if (app.current && typeof app.current.cleanup === "function") app.current.cleanup();
  app.current = null;
  clear(view);
  closeDrawer();

  const ctx = { config: app.config || FALLBACK_CONFIG, query, navigate, banner };
  let handle = null;
  selectTab(TITLES[screen] ? screen : "");
  document.title = `${TITLES[screen] || "Not found"} · ASHRE Console`;
  try {
    if (screen === "shop" && parts.length <= 2) handle = id ? await shop.renderSession(view, id, ctx) : await shop.renderForm(view, ctx);
    else if (screen === "orders" && parts.length <= 2) handle = id ? await orders.renderDetail(view, id, ctx) : await orders.renderList(view, ctx);
    else if (screen === "merchants" && parts.length <= 2) handle = await merchants.render(view, id, ctx);
    else if (screen === "registry" && parts.length === 1) handle = await registry.render(view, ctx);
    else { selectTab(""); document.title = "Not found · ASHRE Console"; handle = notFound(view); }
  } catch (err) {
    clear(view);
    view.append(h("section", { class: "panel", "data-tone": "danger" },
      h("h1", { text: "Something went wrong" }),
      h("p", { text: err && err.message ? err.message : String(err) }),
    ));
    handle = {};
  }
  app.current = handle || {};
  app.routeKey = routeKey.split("?")[0];
  if (!handle || !handle.noFocus) focusHeading(view);
}

function closeDrawer() {
  const drawer = $("#wire-drawer");
  if (drawer && !drawer.hidden) drawer.hidden = true;
}

// ------------------------------------------------------------------ boot

async function boot() {
  initTheme();
  initTabs();
  setStackStatus("checking", "Checking…");
  await checkStack();
  setInterval(checkStack, 30000);
  window.addEventListener("hashchange", route);
  if (!location.hash) history.replaceState(null, "", "#/shop");
  await route();
}

boot();
