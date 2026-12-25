// Shop: the new-session form, and the live session (A2A timeline with actor lanes, wire inspector,
// approval panel with countdowns and signature status, receipt). console-ux §4.

import { ApiError, get, openEvents, post } from "../api.js";
import {
  COPY, LANE_LABELS, STATE_LABELS, STATE_TONE, TERMINAL_STATES, TERMINAL_TYPES,
  detailParts, eventKind, eventTarget, nextState, t,
} from "../copy.js";
import { $, $$, busy, clear, h, prefersReducedMotion, replace, storage } from "../dom.js";
import { currencySymbol, dateTime, day, kidFingerprint, mmss, money, discount, secondsUntil, shortId, timeSec } from "../format.js";
import { badge, httpChip, isProblemStatus, verifiedVendorBadge } from "../ui/badges.js";
import { jsonPane } from "../ui/json.js";
import * as toast from "../ui/toast.js";

const SESSION_KEY = "ashre-console-session";
const PREFILL_KEY = "ashre-console-prefill";
const sessionStore = storage("session");
const BUDGET_RE = /^\d{1,3}(\.\d{1,2})?$/;

// =================================================================== form (#/shop)

export async function renderForm(view, ctx) {
  const cfg = ctx.config;
  const cur = cfg.currency || "EUR";
  const limits = cfg.budget_limits || { min: "0.01", max: "5.00" };
  const prefill = sessionStore.get(PREFILL_KEY);
  sessionStore.remove(PREFILL_KEY);

  const intent = h("textarea", {
    id: "intent", rows: "2", maxlength: "300", placeholder: t("shop.intent.placeholder"),
    "aria-describedby": "intent-error", autocomplete: "off",
  });
  if (prefill) intent.value = prefill;
  const intentErr = h("p", { id: "intent-error", class: "field-error" });

  const examples = h("div", { class: "examples" },
    h("span", { class: "muted small", text: "Try:" }),
    COPY["shop.examples"].map((text) => h("button", {
      type: "button", class: "intent-example", dataset: { example: text }, text,
      onclick: () => { intent.value = text; intent.focus(); },
    })),
  );

  const shipsTo = h("select", { id: "ships-to", "aria-describedby": "ships-to-error" },
    (cfg.countries || []).map((c) => h("option", { value: c.code, text: `${c.name} (${c.code})`, selected: c.code === cfg.defaults.ships_to })));
  const shipsErr = h("p", { id: "ships-to-error", class: "field-error" });

  const budget = h("input", {
    id: "query-budget", type: "text", inputmode: "decimal", autocomplete: "off", value: cfg.defaults.query_budget,
    "aria-describedby": "query-budget-help query-budget-error",
  });
  const budgetWrap = h("span", { class: "prefixed" }, h("span", { "aria-hidden": "true", text: currencySymbol(cur) }), budget);
  const budgetErr = h("p", { id: "query-budget-error", class: "field-error" });

  const approve = h("input", { id: "budget-approve", type: "checkbox", "aria-describedby": "budget-approve-error" });
  const approveText = h("span");
  const approveErr = h("p", { id: "budget-approve-error", class: "field-error" });
  const paintApprove = () => {
    const value = BUDGET_RE.test(budget.value.trim()) ? budget.value.trim() : cfg.defaults.query_budget;
    approveText.textContent = t("shop.budget.approve", { budget: money(value, cur) });
  };
  budget.addEventListener("input", paintApprove);
  paintApprove();

  const submit = h("button", { id: "start-session", class: "btn btn-primary", type: "submit" }, t("shop.submit"), h("span", { "aria-hidden": "true", text: " →" }));
  const resume = h("p", { class: "resume", hidden: true });

  const form = h("form", { id: "shop-form", class: "shop-form", novalidate: true },
    h("div", { class: "card" },
      h("div", { class: "field" },
        h("label", { for: "intent", class: "label", text: t("shop.intent.label") }),
        intent, intentErr),
      examples,
      h("div", { class: "form-row" },
        h("div", { class: "field" }, h("label", { for: "ships-to", text: t("shop.shipsTo.label") }), shipsTo, shipsErr),
        h("div", { class: "field" },
          h("label", { for: "query-budget", text: t("shop.budget.label") }),
          budgetWrap,
          h("span", { id: "query-budget-help", class: "help", text: t("shop.budget.help") }),
          budgetErr),
      ),
      h("div", { class: "form-foot" },
        h("div", {},
          h("label", { class: "check" }, approve, approveText),
          approveErr),
        submit),
    ),
  );

  view.append(
    h("h1", { text: t("shop.title") }),
    h("p", { class: "lede", text: t("shop.lede") }),
    resume,
    form,
  );
  if (cfg.agent_available === false) {
    form.prepend(h("p", { class: "notice-box", "data-tone": "warn", text: "The buyer agent is not available in this console, so sessions cannot start." }));
  }

  const fields = { intent: [intent, intentErr], ships_to: [shipsTo, shipsErr], query_budget: [budget, budgetErr], budget_approve: [approve, approveErr] };
  const setError = (name, message) => {
    const [field, err] = fields[name];
    err.textContent = message || "";
    if (message) field.setAttribute("aria-invalid", "true"); else field.removeAttribute("aria-invalid");
    if (name === "query_budget") budgetWrap.classList.toggle("invalid", Boolean(message));
  };

  const validate = () => {
    const errors = {};
    if (intent.value.trim().length < 3) errors.intent = t("error.intent.required");
    const b = budget.value.trim();
    if (!BUDGET_RE.test(b)) errors.query_budget = t("error.budget.format");
    else if (Number(b) < Number(limits.min) || Number(b) > Number(limits.max)) {
      errors.query_budget = t("error.budget.range", { min: money(limits.min, cur), max: money(limits.max, cur) });
    }
    if (!approve.checked) errors.budget_approve = t("error.budget.approve");
    return errors;
  };

  const showErrors = (errors) => {
    for (const name of Object.keys(fields)) setError(name, errors[name]);
    const first = Object.keys(fields).find((n) => errors[n]);
    if (first) fields[first][0].focus();
  };

  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    const errors = validate();
    showErrors(errors);
    if (Object.keys(errors).length) return;
    const restore = busy(submit, t("shop.submitting"));
    const inputs = [intent, shipsTo, budget, approve];
    inputs.forEach((i) => { i.disabled = true; });
    try {
      const session = await post("/api/sessions", { intent: intent.value.trim(), ships_to: shipsTo.value, query_budget: budget.value.trim() });
      sessionStore.set(SESSION_KEY, session.session_id);
      ctx.navigate(`#/shop/${encodeURIComponent(session.session_id)}`);
    } catch (err) {
      inputs.forEach((i) => { i.disabled = false; });
      restore();
      if (err instanceof ApiError && err.status === 400 && err.details && err.details.fields) {
        const mapped = {};
        for (const [name, msg] of Object.entries(err.details.fields)) {
          if (name === "intent") mapped.intent = t("error.intent.required");
          else if (name === "query_budget") mapped.query_budget = `${msg}`.includes("between")
            ? t("error.budget.range", { min: money(limits.min, cur), max: money(limits.max, cur) }) : t("error.budget.format");
          else if (name === "ships_to") mapped.ships_to = `Ship to ${msg}.`;
        }
        if (Object.keys(mapped).length) { showErrors(mapped); return; }
      }
      toast.error(err.message || String(err));
    }
  });

  // "Resume your running session →"
  const running = sessionStore.get(SESSION_KEY);
  if (running) {
    get(`/api/sessions/${encodeURIComponent(running)}`).then((s) => {
      if (TERMINAL_STATES.has(s.state)) { sessionStore.remove(SESSION_KEY); return; }
      replace(resume, h("a", { id: "resume-session", href: `#/shop/${encodeURIComponent(running)}`, text: t("shop.resume") }));
      resume.hidden = false;
    }).catch(() => sessionStore.remove(SESSION_KEY));
  }
  return {};
}

// =================================================================== live session (#/shop/{id})

export async function renderSession(view, sessionId, ctx) {
  const cfg = ctx.config;
  let snapshot;
  view.append(h("h1", { text: `Shop › ${shortId(sessionId)}` }), h("p", { class: "muted", text: t("session.connecting") }));
  try {
    snapshot = await get(`/api/sessions/${encodeURIComponent(sessionId)}`);
  } catch (err) {
    clear(view);
    if (err instanceof ApiError && err.status === 404) {
      if (sessionStore.get(SESSION_KEY) === sessionId) sessionStore.remove(SESSION_KEY);
      view.append(h("h1", { text: "Shop" }), h("section", { class: "panel" },
        h("p", { text: t("session.notFound") }),
        h("div", { class: "panel-actions" }, h("a", { class: "btn btn-primary", href: "#/shop", text: t("session.newSearch") }))));
    } else {
      view.append(h("h1", { text: "Shop" }), h("section", { class: "panel", "data-tone": "danger" },
        h("p", { text: `✕ ${err.message}` }),
        h("div", { class: "panel-actions" }, h("button", { class: "btn btn-secondary", type: "button", text: t("generic.retry"), onclick: () => ctx.navigate(location.hash, { replace: true }) }))));
    }
    return {};
  }
  clear(view);
  const live = new LiveSession(view, sessionId, snapshot, ctx);
  live.mount();
  return { cleanup: () => live.destroy() };
}

class LiveSession {
  constructor(view, id, snapshot, ctx) {
    this.view = view;
    this.id = id;
    this.snapshot = snapshot;
    this.ctx = ctx;
    this.cur = snapshot.query_budget.currency || ctx.config.currency || "EUR";
    this.limit = snapshot.query_budget.limit;
    this.spent = snapshot.spent.access;
    this.state = "discovering";
    this.events = [];          // non-wire events in arrival order
    this.wires = new Map();    // seq → wire event
    this.pendingWire = {};     // actor → [seq]
    this.attached = new Map(); // event seq → [wire seq]
    this.expanded = new Set();
    this.lanes = ["shopper", "buyer-agent", "registry", "psp"];
    this.vendorNames = {};
    this.vendorVerified = {};
    this.offers = [];
    this.phase = "idle";
    this.timers = [];
    this.announced = new Set();
    this.replayUntil = snapshot.last_seq;
    this.orderPayment = null;
    this.destroyed = false;
  }

  // ------------------------------------------------------------- layout

  mount() {
    const s = this.snapshot;
    this.statePill = h("span", { id: "session-state", class: "pill", dataset: { state: "discovering" }, "data-tone": "info" },
      h("span", { class: "dot", "aria-hidden": "true" }), h("span", { class: "pill-text", text: STATE_LABELS.discovering }));
    this.meterText = h("span");
    this.meterFill = h("div", { class: "meter-fill" });
    this.meter = h("span", { id: "budget-meter", class: "meter", role: "meter", "aria-valuemin": "0", "aria-valuemax": this.limit, "aria-valuenow": this.spent },
      this.meterText, h("span", { class: "meter-bar", "aria-hidden": "true" }, this.meterFill));
    this.vendorCount = h("span");
    this.cancelArea = h("span", { class: "cancel-area" });
    this.wireToggle = h("button", { id: "wire-toggle", class: "btn btn-secondary btn-sm", type: "button", "aria-expanded": "false", "aria-controls": "wire-drawer", text: "Wire inspector (0)" });
    this.streamStatus = h("p", { id: "stream-status", class: "notice-box", "data-tone": "warn", role: "status", hidden: true, text: t("session.paused") });
    this.panelArea = h("div", { class: "panel-area" });
    this.timeline = h("div", { id: "timeline", role: "list", "aria-live": "off", "aria-relevant": "additions", "aria-label": "Agent-to-agent timeline" });

    this.view.append(
      h("div", { class: "session-head" },
        h("h1", { title: this.id, text: `Shop › ${shortId(this.id)}` }),
        h("p", { id: "session-header" },
          h("span", { class: "sid", title: this.id, text: shortId(this.id) }), "  ",
          h("span", { text: `“${s.intent}”` }), h("span", { class: "muted", text: ` → ${s.ships_to || "—"}` }),
          s.mode === "reorder" ? h("span", { class: "badge", "data-tone": "info", text: `Reorder of ${shortId(s.reorder_of)}` }) : null),
        h("div", { class: "status-row" },
          this.statePill, this.meter, this.vendorCount,
          h("span", { title: s.created_at, text: `started ${timeSec(s.created_at)}` }),
          h("span", { class: "spacer" }),
          this.cancelArea, this.wireToggle),
      ),
      this.streamStatus,
      this.panelArea,
      h("div", { class: "timeline-wrap" }, this.timeline),
    );
    this.paintMeter();
    this.paintVendors();
    this.paintCancel();
    this.renderTimeline();
    this.timeline.append(h("div", { class: "timeline-loading", id: "timeline-loading" },
      h("div", { class: "skeleton", style: { width: "40%" } }), h("span", { text: t("session.connecting") })));
    this.initDrawer();
    this.stream = openEvents(this.id, {
      onEvent: (ev) => this.ingest(ev),
      onStatus: (status) => { this.streamStatus.hidden = status !== "paused"; },
    });
    this.timers.push(setInterval(() => this.tick(), 1000));
  }

  destroy() {
    this.destroyed = true;
    if (this.stream) this.stream.close();
    this.timers.forEach(clearInterval);
    const drawer = $("#wire-drawer");
    if (drawer) drawer.hidden = true;
  }

  laneLabel(lane) {
    return LANE_LABELS[lane] || this.vendorNames[lane] || lane;
  }

  ensureLane(vendorId, name, verified) {
    if (name) this.vendorNames[vendorId] = name;
    if (verified !== undefined) this.vendorVerified[vendorId] = verified;
    if (this.lanes.includes(vendorId)) return false;
    this.lanes.splice(this.lanes.length - 1, 0, vendorId);
    return true;
  }

  // ------------------------------------------------------------- events

  ingest(ev) {
    if (this.destroyed) return;
    const loading = $("#timeline-loading", this.timeline);
    if (loading) loading.remove();
    if (ev.seq > this.replayUntil) this.timeline.setAttribute("aria-live", "polite");

    if (ev.type === "wire") {
      this.wires.set(ev.seq, ev);
      (this.pendingWire[ev.actor] = this.pendingWire[ev.actor] || []).push(ev.seq);
      this.addDrawerRow(ev);
      return;
    }

    const d = ev.data || {};
    let relayout = false;
    if (ev.type === "registry.discovered") {
      for (const v of d.vendors || []) relayout = this.ensureLane(v.vendor_id, v.name, v.verified) || relayout;
    }
    if (!LANE_LABELS[ev.actor] && !this.lanes.includes(ev.actor)) relayout = this.ensureLane(ev.actor) || relayout;
    if (d.vendor_id && d.name) this.vendorNames[d.vendor_id] = d.name;
    const target = eventTarget(ev);
    if (target && !LANE_LABELS[target] && !this.lanes.includes(target)) relayout = this.ensureLane(target) || relayout;

    const wireSeqs = Array.isArray(d.wire_seqs) ? d.wire_seqs : (this.pendingWire[ev.actor] || []);
    if (!Array.isArray(d.wire_seqs)) this.pendingWire[ev.actor] = [];
    this.attached.set(ev.seq, wireSeqs);
    this.events.push(ev);

    if (ev.type === "payment.access_paid" && d.budget_spent !== undefined) { this.spent = d.budget_spent; this.paintMeter(); }
    if (TERMINAL_TYPES.has(ev.type) && d.access_spent !== undefined) { this.spent = d.access_spent; this.paintMeter(); }
    if (ev.type === "payment.order_paid") this.orderPayment = d;

    const nearBottom = window.innerHeight + window.scrollY >= document.documentElement.scrollHeight - 120;
    if (relayout) this.renderTimeline();
    else this.appendCard(ev, this.events.length - 1);
    this.paintVendors();

    const previous = this.state;
    this.state = nextState(this.state, ev);
    if (this.state !== previous) this.onState(previous);
    this.onEvent(ev);

    if (nearBottom && ev.seq > this.replayUntil) {
      const card = this.timeline.querySelector(`.event-card[data-event-seq="${ev.seq}"]`);
      if (card) card.scrollIntoView({ block: "nearest", behavior: prefersReducedMotion() ? "auto" : "smooth" });
    }
  }

  onState(previous) {
    const st = this.state;
    this.statePill.dataset.state = st;
    this.statePill.setAttribute("data-tone", STATE_TONE[st] || "info");
    this.statePill.querySelector(".pill-text").textContent = STATE_LABELS[st] || st;
    const announcer = $("#session-announcer");
    if (announcer) announcer.textContent = `Session ${(STATE_LABELS[st] || st).toLowerCase()}`;
    this.paintCancel();
    if (TERMINAL_STATES.has(st) && sessionStore.get(SESSION_KEY) === this.id) sessionStore.remove(SESSION_KEY);
    if (!TERMINAL_STATES.has(st)) sessionStore.set(SESSION_KEY, this.id);
    if (previous === "awaiting_approval" && st === "quoting") this.phase = "requoting";
  }

  onEvent(ev) {
    switch (ev.type) {
      case "approval.required": this.showApproval(ev); break;
      case "approval.granted": this.showPurchasing(ev.data || {}); break;
      case "session.completed": this.showReceipt(ev.data || {}); break;
      case "session.failed": this.showFailed(ev.data || {}); break;
      case "session.cancelled": this.showCancelled(ev.data || {}); break;
      default: break;
    }
  }

  paintMeter() {
    const limit = Number(this.limit) || 0;
    const spent = Number(this.spent) || 0;
    const pct = limit ? Math.min(100, (spent / limit) * 100) : 0;
    this.meterText.textContent = `Budget ${money(this.spent, this.cur)} of ${money(this.limit, this.cur)} used`;
    this.meterFill.style.width = `${pct}%`;
    this.meter.setAttribute("aria-valuenow", String(spent));
    this.meter.setAttribute("aria-valuetext", `${money(this.spent, this.cur)} of ${money(this.limit, this.cur)}`);
    this.meter.dataset.level = pct >= 80 ? "warn" : "ok";
  }

  paintVendors() {
    const n = this.lanes.length - 4;
    this.vendorCount.textContent = n > 0 ? `${n} vendor${n === 1 ? "" : "s"}` : "";
  }

  paintCancel() {
    clear(this.cancelArea);
    if (TERMINAL_STATES.has(this.state) || this.state === "purchasing") return;
    const btn = h("button", { id: "cancel-session", class: "btn btn-ghost btn-sm", type: "button", text: t("session.cancel") });
    btn.addEventListener("click", () => {
      const keep = h("button", { class: "btn btn-secondary btn-sm", type: "button", text: "Keep going" });
      const yes = h("button", { class: "btn btn-danger btn-sm", type: "button", text: t("session.cancel") });
      const confirm = h("span", { id: "cancel-confirm", class: "inline-confirm", role: "group", "aria-label": t("session.cancel.confirm") },
        h("span", { text: t("session.cancel.confirm") }), keep, yes);
      replace(this.cancelArea, confirm);
      keep.focus();
      keep.addEventListener("click", () => { this.paintCancel(); $("#cancel-session")?.focus(); });
      yes.addEventListener("click", async () => {
        busy(yes, "Cancelling…");
        keep.disabled = true;
        try {
          await post(`/api/sessions/${encodeURIComponent(this.id)}/decision`, { approve: false, offer_id: null });
        } catch (err) {
          toast.error(err.status === 409 ? "This session can no longer be cancelled." : err.message);
          this.paintCancel();
        }
      });
    });
    this.cancelArea.append(btn);
  }

  // ------------------------------------------------------------- timeline

  renderTimeline() {
    clear(this.timeline);
    this.timeline.style.setProperty("--lanes", String(this.lanes.length));
    this.lanes.forEach((lane, i) => {
      const verified = this.vendorVerified[lane];
      this.timeline.append(h("div", {
        class: "lane-header", dataset: { lane }, style: { gridColumn: String(i + 1) }, role: "presentation",
      }, h("span", { class: "lane-name", title: this.laneLabel(lane), text: this.laneLabel(lane) }),
      !LANE_LABELS[lane] && verified !== undefined
        ? h("span", { class: verified ? "badge" : "badge", "data-tone": verified ? "ok" : "danger", title: verified ? "Verified vendor" : "Not verified", text: verified ? "✓" : "✕" })
        : null));
    });
    this.events.forEach((ev, i) => this.appendCard(ev, i));
  }

  appendCard(ev, index) {
    const row = index + 2;
    const col = this.lanes.indexOf(ev.actor) + 1 || 2;
    const target = eventTarget(ev);
    const tcol = target ? this.lanes.indexOf(target) + 1 : 0;
    if (tcol && tcol !== col) {
      const lo = Math.min(col, tcol);
      const hi = Math.max(col, tcol);
      this.timeline.append(h("div", {
        class: "arrow", "aria-hidden": "true", dataset: { dir: tcol > col ? "right" : "left" },
        style: { gridRow: String(row), gridColumn: `${lo} / ${hi + 1}`, "--span": String(hi - lo + 1) },
      }));
    }
    const card = this.buildCard(ev, target);
    card.style.gridRow = String(row);
    card.style.gridColumn = String(col);
    this.timeline.append(card);
  }

  buildCard(ev, target) {
    const wires = (this.attached.get(ev.seq) || []).map((s) => this.wires.get(s)).filter(Boolean);
    const last = wires[wires.length - 1];
    const ctx = { currency: this.cur, budgetLimit: this.limit, shipsTo: this.snapshot.ships_to, vendorNames: this.vendorNames };
    const parts = detailParts(ev, ctx);
    const card = h("div", {
      class: "event-card", role: "listitem",
      dataset: { eventType: ev.type, eventSeq: ev.seq, lane: ev.actor, kind: eventKind(ev) },
    },
    h("div", { class: "event-head" },
      h("span", { class: "actor-chip chip", dataset: { lane: ev.actor }, text: this.laneLabel(ev.actor) }),
      h("span", { class: "actor", text: this.laneLabel(ev.actor) }),
      h("span", { title: ev.ts, text: timeSec(ev.ts) }),
      h("span", { class: "spacer" }),
      last ? httpChip((last.wire || {}).http_status ?? (last.data || {}).http_status) : null),
    h("p", { class: "event-summary", text: ev.summary }),
    parts ? h("p", { class: "event-detail" }, parts.map((p) => h("span", { class: p.tone || null, text: p.text }))) : null,
    target ? h("span", { class: "arrow-text small", text: `→ ${this.laneLabel(target)}` }) : null,
    this.extras(ev),
    wires.length ? this.wireExpander(ev, wires) : null,
    );
    return card;
  }

  extras(ev) {
    const d = ev.data || {};
    if (ev.type === "vendor.search_results" && Array.isArray(d.results) && d.results.length) {
      const items = d.results.map((r) => h("li", { text: `${r.name} · ${money(r.price, r.currency || this.cur)}` }));
      const list = h("ul", { class: "event-list" }, items.slice(0, 3));
      if (items.length <= 3) return list;
      const more = h("button", { class: "btn-link small", type: "button", "aria-expanded": "false", text: "▸ Show all" });
      more.addEventListener("click", () => {
        const open = more.getAttribute("aria-expanded") === "true";
        replace(list, open ? items.slice(0, 3) : items);
        more.setAttribute("aria-expanded", open ? "false" : "true");
        more.textContent = open ? "▸ Show all" : "▾ Show fewer";
      });
      return h("div", {}, list, more);
    }
    if (ev.type === "quote.rejected" && d.rejection && Array.isArray(d.rejection.lines)) {
      return h("ul", { class: "event-list" }, d.rejection.lines.map((ln) =>
        h("li", { text: `${ln.sku}: ${ln.reason}${ln.replaced_by ? ` → ${ln.replaced_by}` : ""}` })));
    }
    return null;
  }

  wireExpander(ev, wires) {
    const panelId = `wire-panel-${ev.seq}`;
    const n = wires.length;
    const btn = h("button", { class: "btn btn-ghost btn-sm wire-expander", type: "button", "aria-expanded": "false", "aria-controls": panelId, text: `▸ Show wire (${n})` });
    const panel = h("div", { id: panelId, hidden: true });
    const open = (show) => {
      btn.setAttribute("aria-expanded", show ? "true" : "false");
      btn.textContent = show ? `▾ Hide wire (${n})` : `▸ Show wire (${n})`;
      panel.hidden = !show;
      if (show && !panel.firstChild) panel.append(...wires.map((w) => wireExchange(w)));
      if (show) this.expanded.add(ev.seq); else this.expanded.delete(ev.seq);
    };
    btn.addEventListener("click", () => open(panel.hidden));
    if (this.expanded.has(ev.seq)) queueMicrotask(() => open(true));
    return h("div", {}, btn, panel);
  }

  // ------------------------------------------------------------- wire drawer

  initDrawer() {
    const drawer = $("#wire-drawer");
    this.drawer = drawer;
    this.wireList = $("#wire-list");
    this.wireEmpty = $("#wire-empty");
    this.actorFilter = $("#wire-filter-actor");
    this.errorFilter = $("#wire-filter-errors");
    clear(this.wireList);
    replace(this.actorFilter, h("option", { value: "", text: "All actors" }));
    this.errorFilter.checked = false;
    this.wireEmpty.hidden = false;
    const close = () => {
      drawer.hidden = true;
      this.wireToggle.setAttribute("aria-expanded", "false");
      this.wireToggle.focus();
    };
    this.wireToggle.onclick = () => {
      if (!drawer.hidden) { close(); return; }
      drawer.hidden = false;
      this.wireToggle.setAttribute("aria-expanded", "true");
      $("#wire-title").focus();
    };
    $("#wire-close").onclick = close;
    drawer.onkeydown = (e) => { if (e.key === "Escape") { e.stopPropagation(); close(); } };
    this.actorFilter.onchange = () => this.filterDrawer();
    this.errorFilter.onchange = () => this.filterDrawer();
  }

  addDrawerRow(ev) {
    const w = ev.wire || {};
    const status = w.http_status ?? (ev.data || {}).http_status;
    const detail = h("div", { hidden: true });
    const btn = h("button", { class: "wire-row-btn", type: "button", "aria-expanded": "false" },
      h("span", { class: "mono small", title: ev.ts, text: timeSec(ev.ts) }),
      h("span", { class: "wire-what", title: w.endpoint || "" }, h("strong", { text: `${this.laneLabel(ev.actor)} ` }), `${w.method || ""}${w.tool ? ` ${w.tool}` : ""}`),
      httpChip(status),
      h("span", { class: "muted small num", text: w.elapsed_ms !== undefined && w.elapsed_ms !== null ? `${Number(w.elapsed_ms).toFixed(1)} ms` : "" }),
    );
    btn.addEventListener("click", () => {
      const show = detail.hidden;
      detail.hidden = !show;
      btn.setAttribute("aria-expanded", show ? "true" : "false");
      if (show && !detail.firstChild) detail.append(wireExchange(ev));
    });
    const li = h("li", { class: "wire-row", dataset: { seq: ev.seq, actor: ev.actor, httpStatus: status === null || status === undefined ? "none" : String(status) } }, btn, detail);
    this.wireList.append(li);
    if (![...this.actorFilter.options].some((o) => o.value === ev.actor)) {
      this.actorFilter.append(h("option", { value: ev.actor, text: this.laneLabel(ev.actor) }));
    }
    this.wireToggle.textContent = `Wire inspector (${this.wires.size})`;
    this.filterDrawer();
  }

  filterDrawer() {
    const actor = this.actorFilter.value;
    const onlyErrors = this.errorFilter.checked;
    let visible = 0;
    for (const li of this.wireList.children) {
      const st = li.dataset.httpStatus;
      const show = (!actor || li.dataset.actor === actor) && (!onlyErrors || st === "none" || isProblemStatus(Number(st)));
      li.hidden = !show;
      if (show) visible += 1;
    }
    this.wireEmpty.hidden = visible > 0;
  }

  // ------------------------------------------------------------- approval

  async showApproval(ev) {
    let offers = null;
    let links = (ev.data || {}).shop_links || [];
    try {
      const snap = await get(`/api/sessions/${encodeURIComponent(this.id)}`);
      offers = snap.offers;
      links = snap.shop_links || links;
    } catch {
      offers = (ev.data || {}).offers || [];
    }
    if (this.destroyed || this.state !== "awaiting_approval") return;
    this.offers = offers;
    this.phase = "idle";
    this.announced.clear();
    const panel = h("section", { id: "approval-panel", class: "panel", "aria-labelledby": "approval-title" });
    const expiry = h("span", { id: "approval-expiry" });
    panel.append(
      h("div", { class: "approval-head" }, h("h2", { id: "approval-title", class: "hashed", tabindex: "-1", text: t("approval.title") }), expiry),
      h("p", { class: "mid", text: t("approval.lede", { n: offers.filter((o) => o.vendor_verified).length }) }),
    );
    if (!offers.length) {
      panel.append(h("div", { id: "approval-empty", class: "empty" },
        h("p", { text: t("approval.empty") }),
        h("a", { class: "btn btn-primary", href: "#/shop", text: t("session.newSearch") })));
    } else {
      panel.append(h("ul", { class: "offers", role: "list" }, offers.map((o) => h("li", {}, this.offerCard(o)))));
    }
    if (links.length) panel.append(this.shopLinks(links, "Also sold on the merchants' own webshops"));
    panel.append(this.declineRow());
    replace(this.panelArea, panel);
    $("#approval-title").focus();
    this.tick();
  }

  offerCard(o) {
    const cur = o.currency || this.cur;
    const canBuy = o.vendor_verified && o.signature && o.signature.verified;
    const lines = o.lines || [];
    const single = lines.length === 1;
    const amounts = h("dl", { class: "amounts" });
    const row = (label, field, value, cls) => {
      amounts.append(h("dt", { class: cls || null, text: label }), h("dd", { class: ["amount", cls].filter(Boolean).join(" "), dataset: { field }, text: value }));
    };
    if (single) {
      const ln = lines[0];
      row("Qty", "quantity", String(ln.quantity));
      row("Unit price", "unit_price", money(ln.unit_price, cur));
      row("Discount", "discount", discount(o.discount || ln.line_discount || "0.00", cur));
    } else {
      row("Subtotal", "subtotal", money(o.subtotal, cur));
      row("Discount", "discount", discount(o.discount || "0.00", cur));
    }
    row("Shipping", "shipping", money(o.shipping, cur));
    row("Total", "total", money(o.total, cur), "total-row");

    const sig = o.signature || {};
    const sigEl = sig.verified
      ? h("p", { class: "sig-status", dataset: { verified: "true" } }, `✓ ${t("approval.sigOk")}`, h("span", { class: "kid", title: sig.kid || "", text: kidFingerprint(sig.kid) }))
      : h("p", { class: "sig-status", dataset: { verified: "false" }, text: `✕ ${t("approval.sigBad", { reason: sig.reason || "unknown reason" })}` });

    const card = h("article", {
      class: "offer-card", dataset: { offerId: o.offer_id, vendorId: o.vendor_id, recommended: o.recommended ? "true" : "false" },
      "aria-label": `${o.vendor_name}: ${o.title || ""}, ${money(o.total, cur)}`,
    },
    h("div", { class: "offer-vendor" },
      h("span", {}, h("span", { class: "vendor-name", text: o.vendor_name || o.vendor_id }), " ", verifiedVendorBadge(o.vendor_verified)),
      o.recommended ? badge("recommended", "Best match", "ok", "★") : null),
    h("p", { class: "offer-title", text: o.title || "" }),
    lines.map((ln) => this.offerLine(ln, cur, single)),
    (o.substitutions || []).filter((s) => s.kind !== "same").map((s) => substitutionNote(s, cur, o.vendor_name)),
    amounts,
    sigEl,
    h("p", { class: "quote-countdown", dataset: { expiresAt: o.expires_at || "" }, text: "" }),
    o.score && o.score.reasons && o.score.reasons.length ? h("p", { class: "offer-why", text: t("approval.why", { reasons: o.score.reasons.join("; ") }) }) : null,
    );
    if (!o.vendor_verified) card.append(h("p", { class: "sig-status", dataset: { verified: "false" }, text: `✕ ${t("approval.unverifiedVendor")}` }));
    if (canBuy) {
      const btn = h("button", { class: "btn btn-primary", type: "button", dataset: { action: "approve", offerId: o.offer_id }, text: t("approval.approve", { total: money(o.total, cur) }) });
      btn.addEventListener("click", () => this.approve(o, btn));
      card.append(h("div", { class: "approve-wrap" }, btn));
    }
    return card;
  }

  offerLine(ln, cur, single) {
    const el = h("div", { class: "offer-line", dataset: { sku: ln.sku } },
      single ? null : h("p", { text: ln.name }),
      h("p", { class: "sku", text: ln.sku }),
      single ? null : h("p", { class: "small mid" },
        `${ln.quantity} × ${money(ln.unit_price, cur)}`,
        Number(ln.line_discount) > 0 ? ` · ${discount(ln.line_discount, cur)}` : "",
        ` = ${money(ln.line_total, cur)}`),
    );
    if (ln.status === "deprecated" || ln.notice) {
      const bits = [ln.status === "deprecated" ? "Deprecated" : "Notice"];
      if (ln.replaced_by) bits.push(`replaced by ${ln.replaced_by}`);
      if (ln.sunset_at) bits.push(`sold until ${day(ln.sunset_at)}`);
      el.append(h("p", { class: "notice", dataset: { status: ln.status || "active" } }, `${bits.join(" — ")}${ln.notice ? `. ${ln.notice}` : ""}`));
    }
    return el;
  }

  declineRow() {
    const wrap = h("div", { class: "decline-row" });
    const paint = () => {
      const btn = h("button", { id: "decline-offers", class: "btn btn-ghost", type: "button", text: t("approval.decline") });
      btn.addEventListener("click", () => {
        const keep = h("button", { class: "btn btn-secondary btn-sm", type: "button", text: "Keep offers" });
        const yes = h("button", { class: "btn btn-danger btn-sm", type: "button", text: "Decline" });
        replace(wrap, h("span", { id: "decline-confirm", class: "inline-confirm", role: "group", "aria-label": t("approval.decline.confirm") },
          h("span", { text: t("approval.decline.confirm") }), keep, yes));
        keep.focus();
        keep.addEventListener("click", () => { paint(); $("#decline-offers")?.focus(); });
        yes.addEventListener("click", async () => {
          busy(yes, "Declining…");
          keep.disabled = true;
          try {
            await post(`/api/sessions/${encodeURIComponent(this.id)}/decision`, { approve: false, offer_id: null });
          } catch (err) {
            toast.error(err.status === 409 ? t("approval.notWaiting") : err.message);
            paint();
          }
        });
      });
      replace(wrap, btn);
    };
    paint();
    return wrap;
  }

  async approve(offer, btn) {
    if (this.phase !== "idle") return;
    this.phase = "approving";
    const buttons = $$('button[data-action="approve"]', this.panelArea);
    buttons.forEach((b) => { b.disabled = true; });
    const restore = busy(btn, t("approval.approve", { total: money(offer.total, offer.currency || this.cur) }));
    try {
      await post(`/api/sessions/${encodeURIComponent(this.id)}/decision`, { approve: true, offer_id: offer.offer_id });
      this.showPurchasing({ offer_id: offer.offer_id, vendor_id: offer.vendor_id, total: offer.total });
    } catch (err) {
      restore();
      if (err.code === "quote_expired") {
        toast.info(t("approval.expiredToast"));
        this.phase = "requoting";
        return; // stays disabled until the next approval.required replaces the offers
      }
      this.phase = "idle";
      if (err.code === "conflict") {
        toast.error(t("approval.notWaiting"));
        try { this.snapshot = await get(`/api/sessions/${encodeURIComponent(this.id)}`); } catch { /* keep */ }
        return;
      }
      buttons.forEach((b) => { b.disabled = false; });
      this.tick();
      toast.error(err.network ? t("approval.network") : err.message);
    }
  }

  showPurchasing(d) {
    if (TERMINAL_STATES.has(this.state) && this.state !== "purchasing") return;
    if ($("#purchase-summary") || $("#receipt-panel")) return;
    const offer = this.offers.find((o) => o.offer_id === d.offer_id) || {};
    const vendor = offer.vendor_name || this.vendorNames[d.vendor_id] || d.vendor_id || "the vendor";
    replace(this.panelArea, h("section", { id: "purchase-summary", class: "panel purchase-summary", role: "status" },
      h("span", { class: "spinner", "aria-hidden": "true" }),
      h("span", { text: t("approval.buying", { item: offer.title || "the item", vendor, total: money(d.total || offer.total, this.cur) }) })));
    this.phase = "purchasing";
  }

  tick() {
    if (this.destroyed) return;
    const els = $$(".quote-countdown", this.panelArea);
    let earliest = Infinity;
    for (const el of els) {
      const left = secondsUntil(el.dataset.expiresAt);
      const card = el.closest(".offer-card");
      const btn = card && card.querySelector('button[data-action="approve"]');
      const offerId = card ? card.dataset.offerId : "";
      earliest = Math.min(earliest, left);
      if (left <= 0) {
        el.dataset.level = "expired";
        el.textContent = `⏱ ${t("approval.expired")}`;
        if (card) card.dataset.expired = "true";
        if (btn) btn.disabled = true;
        this.announce(`${offerId}:0`, `Offer from ${card ? card.querySelector(".vendor-name")?.textContent : "a vendor"} expired.`);
      } else if (left < 60) {
        el.dataset.level = "warn";
        el.textContent = `⏱ ${t("approval.expiringSoon", { mmss: mmss(left) })}`;
        this.announce(`${offerId}:60`, `Offer from ${card ? card.querySelector(".vendor-name")?.textContent : "a vendor"} expires in under a minute.`);
      } else {
        el.dataset.level = "ok";
        el.textContent = `⏱ ${t("approval.expiresIn", { mmss: mmss(left) })}`;
        if (card) delete card.dataset.expired;
        if (btn && this.phase === "idle") btn.disabled = false;
      }
    }
    const expiry = $("#approval-expiry", this.panelArea);
    if (expiry && Number.isFinite(earliest)) expiry.textContent = earliest > 0 ? t("approval.validFor", { mmss: mmss(earliest) }) : t("approval.expired");
  }

  announce(key, text) {
    if (this.announced.has(key)) return;
    this.announced.add(key);
    const el = $("#countdown-announcer");
    if (el) el.textContent = text;
  }

  // ------------------------------------------------------------- terminal panels

  spendLine() {
    return h("p", { class: "muted", text: t("session.spent", { spent: money(this.spent, this.cur), limit: money(this.limit, this.cur) }) });
  }

  newSearchButton(id = "new-search", prefill = null) {
    return h("button", {
      id, class: "btn btn-secondary", type: "button", text: t("session.newSearch"),
      onclick: () => { if (prefill) sessionStore.set(PREFILL_KEY, prefill); this.ctx.navigate("#/shop"); },
    });
  }

  // Catalog-profile shops (listing level 1): the shopper buys on the merchant's own webshop. Prices are
  // indicative and the agent never pays these. Links come from vendors: only http(s), set as attributes.
  shopLinks(links, title) {
    const safe = (u) => (/^https?:\/\//i.test(String(u || "")) ? String(u) : null);
    const cards = links.filter((l) => safe(l.url)).map((l) => h("li", {},
      h("article", { class: "offer-card shop-link-card" },
        h("div", { class: "offer-vendor" }, h("span", { class: "vendor-name", text: l.vendor_name }),
          l.operator ? badge("hosted", `hosted · ${l.operator}`, "muted") : null),
        h("div", { class: "offer-title", text: l.name }),
        h("div", { class: "mid small", text: `${money(l.price, l.currency || this.cur)} · indicative price · ${l.in_stock ? "in stock" : "out of stock"}` }),
        h("a", { class: "btn btn-secondary", href: safe(l.url), target: "_blank", rel: "noopener noreferrer",
                 text: `Buy on ${l.vendor_name}` }),
        h("p", { class: "small mid", text: "You buy on the merchant's webshop; the agent pays nothing here." }))));
    return h("section", { class: "shop-links", "aria-label": title },
      h("h3", { class: "shop-links-title", text: title }),
      h("ul", { class: "offers", role: "list" }, cards));
  }

  async showReceipt(d) {
    if (!d.order_id && (d.shop_links || []).length) {  // only catalog-profile shops matched: nothing was bought
      if (this.destroyed) return;
      const panel = h("section", { id: "links-panel", class: "panel", "aria-labelledby": "links-title" },
        h("h2", { id: "links-title", class: "hashed", tabindex: "-1", text: "Found on the merchants' own webshops" }),
        h("p", { class: "mid", text: "These shops sell on their own sites. Open a product to buy it there; nothing was paid." }),
        this.shopLinks(d.shop_links, "Shop links"),
        h("a", { class: "btn btn-primary", href: "#/shop", text: t("session.newSearch") }));
      replace(this.panelArea, panel);
      $("#links-title").focus();
      return;
    }
    let order = null;
    if (d.order_id) {
      try { order = await get(`/api/orders/${encodeURIComponent(d.order_id)}`); } catch { order = null; }
    }
    if (this.destroyed) return;
    const o = (order && order.order) || {};
    const cur = o.currency || d.currency || this.cur;
    const pending = order && order.status === "pending_payment";
    const vendor = (order && order.vendor_name) || this.vendorNames[d.vendor_id] || d.vendor_id;
    const box = h("div", { class: "receipt-box" });
    for (const ln of o.lines || []) {
      box.append(h("div", { class: "receipt-row" }, h("span", { text: ln.name }), h("span", { class: "amount", text: `${ln.quantity} × ${money(ln.unit_price, cur)}` })));
    }
    if (Number(o.discount) > 0) box.append(h("div", { class: "receipt-row" }, h("span", { text: "Discount" }), h("span", { class: "amount", text: discount(o.discount, cur) })));
    if (o.shipping !== undefined) box.append(h("div", { class: "receipt-row" }, h("span", { text: "Shipping" }), h("span", { class: "amount", text: money(o.shipping, cur) })));
    box.append(h("div", { class: "receipt-row total" }, h("span", { text: pending ? "Total" : "Total paid" }), h("span", { class: "amount", text: money(o.total || d.total, cur) })));
    const pay = this.orderPayment || {};
    const ref = o.payment_reference ? `${o.payment_reference.split("_")[0]}_…${o.payment_reference.slice(-4)}` : (pay.payment_reference_hint || "—");
    box.append(h("div", { class: "receipt-row" }, h("span", { text: "Payment" }), h("span", { class: "mono small", text: `${pay.method || "card"} · ${ref} · ${pay.status || (pending ? "processing" : "succeeded")}` })));
    if (order) {
      const rcpt = order.receipt || {};
      box.append(order.receipt_verified
        ? h("p", { id: "receipt-verified", dataset: { verified: "true" } }, `✓ ${t("receipt.ok")}  `,
          h("span", { class: "mono small muted", title: rcpt.receipt_id || "", text: shortId(rcpt.receipt_id) }), "  ",
          h("span", { class: "mono small muted", title: order.receipt_kid || "", text: kidFingerprint(order.receipt_kid) }))
        : h("p", { id: "receipt-verified", dataset: { verified: "false" }, text: pending ? `⏱ ${t("receipt.pendingHelp")}` : `✕ ${t("receipt.bad", { reason: order.receipt_reason || "unknown" })}` }));
      box.append(h("p", { id: "order-token-hint", class: "small mid", text: t("receipt.tokenHint", { hint: order.order_token_hint || "—" }) }));
    }
    replace(this.panelArea, h("section", { id: "receipt-panel", class: "panel", "data-tone": pending ? "warn" : "ok", "aria-labelledby": "receipt-title" },
      h("h2", { id: "receipt-title", tabindex: "-1", text: pending ? t("receipt.pending") : t("receipt.title") }),
      h("p", { class: "mid" }, `${vendor} · `, h("span", { class: "mono", title: d.order_id, text: shortId(d.order_id) }), ` · ${dateTime(o.created_at)}`),
      pending ? h("p", { text: t("receipt.pendingHelp") }) : null,
      box,
      h("div", { class: "panel-actions" },
        h("button", { id: "view-order", class: "btn btn-primary", type: "button", text: "View order", onclick: () => this.ctx.navigate(`#/orders/${encodeURIComponent(d.order_id)}`) }),
        this.newSearchButton("new-search")),
      this.spendLine(),
    ));
    $("#receipt-title")?.focus();
  }

  showFailed(d) {
    const err = d.error || {};
    replace(this.panelArea, h("section", { id: "session-error", class: "panel", "data-tone": "danger", role: "alert" },
      h("h2", { text: `✕ ${t("session.failed")}` }),
      h("p", { text: `${err.code ? `${err.code}: ` : ""}${err.message || "No reason given."}` }),
      h("div", { class: "panel-actions" },
        h("button", {
          id: "restart-session", class: "btn btn-primary", type: "button", text: t("session.newSearch"),
          onclick: () => { sessionStore.set(PREFILL_KEY, this.snapshot.intent || ""); this.ctx.navigate("#/shop"); },
        })),
      this.spendLine()));
  }

  showCancelled(d) {
    replace(this.panelArea, h("section", { id: "session-cancelled", class: "panel", role: "status" },
      h("h2", { text: `○ ${t("session.cancelled")}` }),
      h("p", { class: "muted", text: `Spent on catalog access: ${money(d.access_spent ?? this.spent, this.cur)}` }),
      h("div", { class: "panel-actions" }, this.newSearchButton("new-search", this.snapshot.intent))));
  }
}

// =================================================================== shared

/** One raw exchange: endpoint, method/tool, timing, status, and the redacted request/response JSON. */
export function wireExchange(ev) {
  const w = ev.wire || {};
  const d = ev.data || {};
  const status = w.http_status ?? d.http_status;
  const verb = /^(GET|POST|PUT|PATCH|DELETE)$/i.test(w.method || "") ? w.method.toUpperCase() : "POST";
  const rpc = verb === (w.method || "").toUpperCase() ? "" : ` · ${w.method}${w.tool ? ` ${w.tool}` : ""}`;
  return h("div", { class: "wire-exchange", dataset: { seq: ev.seq } },
    h("div", { class: "wire-head" },
      h("span", { class: "wire-endpoint", text: `${verb} ${w.endpoint || d.endpoint || "?"}${rpc}` }),
      h("span", { text: w.elapsed_ms !== undefined && w.elapsed_ms !== null ? `${Number(w.elapsed_ms).toFixed(1)} ms` : "" }),
      httpChip(status)),
    w.error ? h("p", { class: "small", style: { padding: "4px 8px", color: "var(--danger)" }, text: `✕ ${w.error}` }) : null,
    h("div", { class: "wire-panes" }, jsonPane(w.request ?? null, "request"), jsonPane(w.response ?? null, "response")),
  );
}

/** A substitution notice (reorder): "old → new", vendor notice, sunset. */
export function substitutionNote(s, cur, vendor) {
  const rep = s.replacement || {};
  let text;
  if (s.kind === "successor") text = `${s.name || s.sku} → ${rep.name || rep.sku}${rep.unit_price ? ` (${money(rep.unit_price, cur)})` : ""}`;
  else if (s.kind === "alternatives") text = `${s.name || s.sku}: ${t("reorder.noSuccessor")}`;
  else if (s.kind === "unavailable") text = `${s.name || s.sku}: ${t("reorder.unavailable")}`;
  else text = `${s.name || s.sku}: ${t("reorder.unchanged")}`;
  return h("div", { class: "substitution", dataset: { sku: s.sku || "", kind: s.kind } },
    h("p", { text }),
    s.notice ? h("blockquote", { class: "vendor-notice", text: t("reorder.vendorSays", { vendor: vendor || "The vendor", notice: s.notice }) }) : null,
    s.sunset_at ? h("p", { class: "small muted", text: `Sold until ${day(s.sunset_at)}` }) : null);
}

