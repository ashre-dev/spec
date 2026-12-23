// ASHRE docs — sidebar scrollspy, filter, mobile drawer, quickstart tabs, copy buttons, protocol explorer.
import exchanges from "../assets/exchanges.js";
import { mountExplorer } from "../assets/explorer.js";

/* ── protocol explorer ── */
const explorerRoot = document.querySelector("[data-explorer]");
if (explorerRoot) mountExplorer(explorerRoot, exchanges);

/* ── scrollspy: highlight the section being read ── */
const links = [...document.querySelectorAll('.side-nav a[href^="#"]')];
const byId = new Map(links.map((a) => [a.getAttribute("href").slice(1), a]));
const sections = [...byId.keys()].map((id) => document.getElementById(id)).filter(Boolean);
function setActive(id) {
  links.forEach((a) => {
    const on = a.getAttribute("href") === `#${id}`;
    a.classList.toggle("active", on);
    if (on) a.setAttribute("aria-current", "location"); else a.removeAttribute("aria-current");
  });
}
// the section that contains a reading line just under the top bar is the current one
let spyQueued = false;
function spy() {
  spyQueued = false;
  const line = 130;
  let current = sections[0];
  for (const sec of sections) if (sec.getBoundingClientRect().top <= line) current = sec;
  const atEnd = window.innerHeight + window.scrollY >= document.documentElement.scrollHeight - 4;
  setActive((atEnd ? sections[sections.length - 1] : current).id);
}
window.addEventListener("scroll", () => { if (!spyQueued) { spyQueued = true; requestAnimationFrame(spy); } }, { passive: true });
window.addEventListener("load", spy);
spy();

/* ── sidebar filter ── */
const filter = document.getElementById("nav-filter");
const empty = document.getElementById("side-empty");
const groups = [...document.querySelectorAll(".side-group")];
if (filter) {
  filter.addEventListener("input", () => {
    const q = filter.value.trim().toLowerCase();
    let shown = 0;
    document.querySelectorAll(".side-nav a").forEach((a) => {
      const hit = !q || `${a.textContent} ${a.dataset.k || ""}`.toLowerCase().includes(q);
      a.hidden = !hit;
      if (hit) shown += 1;
    });
    // hide a group heading when none of its links match
    groups.forEach((g) => {
      let n = g.nextElementSibling, any = false;
      while (n && n.tagName === "A") { if (!n.hidden) any = true; n = n.nextElementSibling; }
      g.hidden = !any;
    });
    empty.hidden = shown > 0;
  });
  filter.addEventListener("keydown", (e) => {
    if (e.key === "Enter") {
      const first = document.querySelector(".side-nav a:not([hidden])");
      if (first) { first.click(); filter.blur(); }
    } else if (e.key === "Escape") {
      filter.value = ""; filter.dispatchEvent(new Event("input")); filter.blur();
    }
  });
  document.addEventListener("keydown", (e) => {
    const typing = /^(INPUT|TEXTAREA|SELECT)$/.test(document.activeElement?.tagName || "");
    if (e.key === "/" && !typing && !e.metaKey && !e.ctrlKey) { e.preventDefault(); openNav(true); filter.focus(); }
  });
}

/* ── mobile drawer ── */
const toggle = document.getElementById("nav-toggle");
const sidebar = document.getElementById("sidebar");
const scrim = document.getElementById("scrim");
const mobile = window.matchMedia("(max-width: 960px)");
function openNav(open) {
  if (!mobile.matches) return;
  sidebar.classList.toggle("open", open);
  scrim.hidden = !open;
  toggle.setAttribute("aria-expanded", String(open));
  toggle.setAttribute("aria-label", open ? "Close navigation" : "Open navigation");
}
toggle?.addEventListener("click", () => openNav(!sidebar.classList.contains("open")));
scrim?.addEventListener("click", () => openNav(false));
links.forEach((a) => a.addEventListener("click", () => openNav(false)));
document.addEventListener("keydown", (e) => { if (e.key === "Escape") openNav(false); });
mobile.addEventListener?.("change", () => { sidebar.classList.remove("open"); scrim.hidden = true; toggle.setAttribute("aria-expanded", "false"); });

/* ── quickstart tabs ── */
document.querySelectorAll("[data-tabs]").forEach((root) => {
  const tabs = [...root.querySelectorAll('[role="tab"]')];
  const select = (i) => tabs.forEach((t, j) => {
    const on = i === j;
    t.setAttribute("aria-selected", String(on));
    t.tabIndex = on ? 0 : -1;
    document.getElementById(t.getAttribute("aria-controls")).hidden = !on;
  });
  tabs.forEach((t, i) => {
    t.addEventListener("click", () => select(i));
    t.addEventListener("keydown", (e) => {
      if (e.key !== "ArrowRight" && e.key !== "ArrowLeft") return;
      e.preventDefault();
      const n = (i + (e.key === "ArrowRight" ? 1 : -1) + tabs.length) % tabs.length;
      select(n); tabs[n].focus();
    });
  });
});

/* ── copy buttons on static code cards (the text, without the "# comment" lines) ── */
document.querySelectorAll(".code-copy").forEach((btn) => {
  btn.addEventListener("click", async () => {
    const code = btn.closest(".code-card").querySelector("pre").innerText;
    const text = code.split("\n").filter((l) => !/^\s*#/.test(l)).join("\n").trim();
    try { await navigator.clipboard.writeText(text); btn.textContent = "Copied"; }
    catch { btn.textContent = "Select & copy"; }
    setTimeout(() => (btn.textContent = "Copy"), 1600);
  });
});
