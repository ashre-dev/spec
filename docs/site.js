// ashre.dev — landing page interactions. No dependencies, no build step.
import exchanges from "./assets/exchanges.js";
import { mountExplorer } from "./assets/explorer.js";

const reduceMotion = window.matchMedia("(prefers-reduced-motion: reduce)").matches;

/* ── header: solid once the page scrolls ── */
const header = document.getElementById("site-header");
const onScroll = () => header && header.classList.toggle("scrolled", window.scrollY > 24);
window.addEventListener("scroll", onScroll, { passive: true });
onScroll();

/* ── reveal on scroll ── */
const reveals = document.querySelectorAll(".reveal");
if ("IntersectionObserver" in window && !reduceMotion) {
  const io = new IntersectionObserver((entries) => {
    for (const e of entries) if (e.isIntersecting) { e.target.classList.add("in"); io.unobserve(e.target); }
  }, { rootMargin: "0px 0px -8% 0px", threshold: 0.08 });
  reveals.forEach((el, i) => { el.style.transitionDelay = `${(i % 4) * 70}ms`; io.observe(el); });
} else {
  reveals.forEach((el) => el.classList.add("in"));
}

/* ── counters: count up once when they enter the viewport ── */
function animateCount(el) {
  const target = Number(el.dataset.count);
  const suffix = el.dataset.suffix || "";
  if (!Number.isFinite(target) || reduceMotion || target === 0) { el.textContent = `${target}${suffix}`; return; }
  const start = performance.now(), dur = 1300;
  const tick = (now) => {
    const p = Math.min(1, (now - start) / dur);
    const eased = 1 - Math.pow(1 - p, 3);
    el.textContent = `${Math.round(target * eased)}${suffix}`;
    if (p < 1) requestAnimationFrame(tick);
  };
  requestAnimationFrame(tick);
}
const counters = document.querySelectorAll("[data-count]");
if ("IntersectionObserver" in window) {
  const cio = new IntersectionObserver((entries) => {
    for (const e of entries) if (e.isIntersecting) { animateCount(e.target); cio.unobserve(e.target); }
  }, { threshold: 0.6 });
  counters.forEach((c) => cio.observe(c));
}

/* ── copy buttons ── */
document.querySelectorAll("[data-copy]").forEach((btn) => {
  btn.addEventListener("click", async () => {
    try { await navigator.clipboard.writeText(btn.dataset.copy); btn.textContent = "Copied"; }
    catch { btn.textContent = "Select & copy"; }
    setTimeout(() => (btn.textContent = "Copy"), 1600);
  });
});

/* ── protocol explorer (real exchanges) ── */
const explorerRoot = document.querySelector("[data-explorer]");
if (explorerRoot) mountExplorer(explorerRoot, exchanges);

/* ── lifecycle demo: replays the recorded seasonal refresh ── */
(function lifecycleDemo() {
  const d = exchanges.lifecycle_demo;
  const btn = document.getElementById("life-run");
  if (!d || !btn) return;
  const $ = (id) => document.getElementById(id);
  const euro = (v) => `€${v}`;
  let refreshed = false;
  function countVersion(from, to) {
    const el = $("life-version");
    if (reduceMotion) { el.textContent = `v${to}`; return; }
    const start = performance.now(), dur = 900;
    const tick = (now) => {
      const p = Math.min(1, (now - start) / dur);
      el.textContent = `v${Math.round(from + (to - from) * (1 - Math.pow(1 - p, 3)))}`;
      if (p < 1) requestAnimationFrame(tick);
    };
    requestAnimationFrame(tick);
  }
  function render() {
    const status = $("life-status");
    $("life-sku").textContent = d.product.sku;
    $("life-name").textContent = d.product.name;
    $("life-price").textContent = euro(d.product.price);
    if (refreshed) {
      status.textContent = "deprecated";
      status.className = "tag tag-deprecated";
      $("life-note").textContent = `“${d.product.lifecycle_note.replace(/ %/g, "\u00a0%")}”  ·  sunset_at ${d.product.sunset_at.slice(0, 10)}`;
      $("life-note").hidden = false;
      $("life-old").classList.add("is-old");
      $("life-arrow").hidden = false;
      $("life-new").hidden = false;
      $("life-new-sku").textContent = d.successor.sku;
      $("life-new-name").textContent = d.successor.name;
      $("life-new-price").textContent = euro(d.successor.price);
      $("life-digest").textContent = `${d.counts.deprecations} deprecated · ${d.counts.additions} added · mirror ${d.after.digest} ✓ in sync`;
      btn.textContent = "Reset";
    } else {
      status.textContent = "active";
      status.className = "tag tag-active";
      $("life-note").hidden = true;
      $("life-old").classList.remove("is-old");
      $("life-arrow").hidden = true;
      $("life-new").hidden = true;
      $("life-version").textContent = `v${d.before.version}`;
      $("life-digest").textContent = `mirror digest ${d.before.digest} ✓ in sync`;
      btn.textContent = "Run the seasonal refresh";
    }
  }
  btn.addEventListener("click", () => {
    refreshed = !refreshed;
    if (refreshed) countVersion(d.before.version, d.after.version);
    render();
  });
  render();
})();

/* ── hero: agents, vendors and the messages between them ── */
(function hero() {
  const canvas = document.getElementById("hero-canvas");
  if (!canvas || !canvas.getContext) return;
  const ctx = canvas.getContext("2d");
  const ACCENT = [255, 106, 61], MINT = [127, 224, 168], GOLD = [242, 212, 121], FG = [234, 241, 237];
  const rgba = (c, a) => `rgba(${c[0]},${c[1]},${c[2]},${a})`;
  // one purchase, per vendor: request out → response back
  const LABELS = [["tools/call", FG, false], ["402", ACCENT, true], ["pay", GOLD, false], ["token", GOLD, true],
                  ["create_quote", FG, false], ["quote ✓", MINT, true], ["checkout", FG, false], ["receipt ✓", MINT, true]];
  let W = 0, H = 0, dpr = 1, nodes = null, packets = [], running = false, last = 0, spawnAt = 0, seq = 0;

  function layout() {
    const rect = canvas.getBoundingClientRect();
    dpr = Math.min(window.devicePixelRatio || 1, 2);
    W = rect.width; H = rect.height;
    canvas.width = Math.round(W * dpr); canvas.height = Math.round(H * dpr);
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    // wide screens: the network sits right of the headline; narrow screens: in the space below the buttons
    const wide = W > 900;
    const cx = wide ? W * 0.77 : W * 0.46, cy = wide ? H * 0.5 : H - 150;
    const r = wide ? Math.min(W, H) * 0.3 : Math.min(W * 0.36, 125);
    nodes = {
      agent: { x: cx, y: cy, r: 9, label: "agent" },
      registry: { x: cx + r * 0.15, y: cy - r * 1.1, r: 6, label: "registry" },
      vendors: [
        { x: cx + r * 0.95, y: cy - r * 0.3, r: 6.5, label: wide ? "Kestrel Outdoor" : "Kestrel", live: true, phase: 0.0 },
        { x: cx + r * 0.5, y: cy + r * 0.95, r: 6.5, label: wide ? "Voltline Components" : "Voltline", live: true, phase: 2.1 },
        { x: cx - r * 0.9, y: cy + r * 0.6, r: 5, label: "your shop?", live: false, phase: 4.2 },
      ],
    };
  }

  function curve(a, b, k, t, phase) {
    // control point: perpendicular offset that breathes over time; k spreads the ribbon
    const mx = (a.x + b.x) / 2, my = (a.y + b.y) / 2;
    const dx = b.x - a.x, dy = b.y - a.y, len = Math.hypot(dx, dy) || 1;
    const nx = -dy / len, ny = dx / len;
    const bow = len * (0.22 + 0.06 * Math.sin(t * 0.0006 + phase));
    const spread = (k - 0.5) * len * 0.55 * (0.65 + 0.35 * Math.sin(t * 0.0008 + phase + k * 2.4));
    return { cx: mx + nx * (bow + spread), cy: my + ny * (bow + spread) };
  }
  const at = (a, c, b, u) => ({
    x: (1 - u) * (1 - u) * a.x + 2 * (1 - u) * u * c.cx + u * u * b.x,
    y: (1 - u) * (1 - u) * a.y + 2 * (1 - u) * u * c.cy + u * u * b.y,
  });

  function draw(t) {
    ctx.clearRect(0, 0, W, H);
    const { agent, registry, vendors } = nodes;
    // ribbons to live vendors
    const STRANDS = 28;
    for (const v of vendors) {
      if (!v.live) continue;
      for (let s = 0; s < STRANDS; s++) {
        const k = s / (STRANDS - 1);
        const c = curve(agent, v, k, t, v.phase);
        const alpha = 0.035 + 0.2 * Math.pow(Math.sin(Math.PI * k), 3);
        ctx.strokeStyle = rgba(ACCENT, alpha);
        ctx.lineWidth = 1;
        ctx.beginPath(); ctx.moveTo(agent.x, agent.y); ctx.quadraticCurveTo(c.cx, c.cy, v.x, v.y); ctx.stroke();
      }
    }
    // registry link and the open slot: dashed
    ctx.setLineDash([3, 6]);
    ctx.strokeStyle = rgba(MINT, 0.5); ctx.lineWidth = 1.2;
    ctx.beginPath(); ctx.moveTo(agent.x, agent.y); ctx.lineTo(registry.x, registry.y); ctx.stroke();
    const open = vendors.find((v) => !v.live);
    ctx.strokeStyle = rgba(FG, 0.18);
    ctx.beginPath(); ctx.moveTo(agent.x, agent.y); ctx.lineTo(open.x, open.y); ctx.stroke();
    ctx.setLineDash([]);
    // packets
    for (const p of packets) {
      const v = vendors[p.vendor];
      const c = curve(agent, v, 0.5, t, v.phase);
      const u = p.back ? 1 - p.u : p.u;
      const pt = at(agent, c, v, Math.max(0, Math.min(1, u)));
      const fade = Math.sin(Math.PI * Math.min(1, p.u));
      ctx.fillStyle = rgba(p.color, 0.18 * fade);
      ctx.beginPath(); ctx.arc(pt.x, pt.y, 9, 0, Math.PI * 2); ctx.fill();
      ctx.fillStyle = rgba(p.color, 0.95 * fade);
      ctx.beginPath(); ctx.arc(pt.x, pt.y, 3, 0, Math.PI * 2); ctx.fill();
      ctx.font = "500 12px 'JetBrains Mono', ui-monospace, monospace";
      ctx.fillText(p.label, pt.x + 10, pt.y - 10);
    }
    // nodes
    const pulse = 0.5 + 0.5 * Math.sin(t * 0.003);
    ctx.strokeStyle = rgba(ACCENT, 0.35 * pulse); ctx.lineWidth = 1;
    ctx.beginPath(); ctx.arc(agent.x, agent.y, agent.r + 8 + pulse * 6, 0, Math.PI * 2); ctx.stroke();
    const dotNode = (n, fill, ring) => {
      ctx.fillStyle = fill; ctx.beginPath(); ctx.arc(n.x, n.y, n.r, 0, Math.PI * 2); ctx.fill();
      if (ring) { ctx.strokeStyle = ring; ctx.lineWidth = 1.2; ctx.beginPath(); ctx.arc(n.x, n.y, n.r + 4, 0, Math.PI * 2); ctx.stroke(); }
    };
    dotNode(agent, rgba(ACCENT, 1), rgba(FG, 0.6));
    dotNode(registry, rgba(MINT, 0.95));
    for (const v of vendors) dotNode(v, v.live ? rgba(FG, 0.95) : rgba(FG, 0.25), v.live ? rgba(MINT, 0.6) : null);
    ctx.font = "500 12px 'JetBrains Mono', ui-monospace, monospace";
    const label = (n, color, dx = 14, dy = 4) => {
      ctx.fillStyle = color;
      const tw = ctx.measureText(n.label).width;
      if (n.x + dx + tw > W - 12) ctx.fillText(n.label, n.x - tw + 6, n.y - 16);   // no room on the right: above
      else ctx.fillText(n.label, n.x + dx, n.y + dy);
    };
    label(agent, rgba(FG, 0.85), 18, -14);
    label(registry, rgba(MINT, 0.85));
    for (const v of vendors) label(v, v.live ? rgba(FG, 0.75) : rgba(FG, 0.35));
  }

  function step(now) {
    if (!running) return;
    const dt = Math.min(64, now - (last || now)); last = now;
    if (now > spawnAt) {
      const vendor = seq % 2;               // alternate the two live vendors
      const [label, color, back] = LABELS[Math.floor(seq / 2) % LABELS.length];
      packets.push({ vendor, label, color, u: 0, back });
      seq += 1; spawnAt = now + 850;
    }
    for (const p of packets) p.u += dt / 1900;
    packets = packets.filter((p) => p.u < 1);
    draw(now);
    requestAnimationFrame(step);
  }

  function start() { if (!running && !reduceMotion) { running = true; last = 0; requestAnimationFrame(step); } }
  function stop() { running = false; }

  layout();
  if (reduceMotion) {
    packets = [
      { vendor: 0, label: "402", color: ACCENT, u: 0.55, back: true },
      { vendor: 1, label: "quote ✓", color: MINT, u: 0.45, back: false },
    ];
    draw(0);
  } else {
    draw(0);
    start();
  }
  window.addEventListener("resize", () => { layout(); draw(performance.now()); }, { passive: true });
  if ("IntersectionObserver" in window) {
    new IntersectionObserver(([e]) => (e.isIntersecting ? start() : stop())).observe(canvas);
  }
  document.addEventListener("visibilitychange", () => (document.hidden ? stop() : start()));
})();
