// Orders: list (filter, polling, refresh all), detail (status timeline, items, receipt, refresh) and
// reorder with the substitution dialog. console-ux §5.

import { ApiError, get, post } from "../api.js";
import { ACTIVE_ORDER, ORDER_STATUS, t } from "../copy.js";
import { $, busy, clear, h, replace } from "../dom.js";
import { dateTime, day, kidFingerprint, money, discount, shortId, time, timeSec } from "../format.js";
import { orderStatus } from "../ui/badges.js";
import { openDialog, closeDialog } from "../ui/dialog.js";
import { jsonPane } from "../ui/json.js";
import * as toast from "../ui/toast.js";

const FILTERS = [["all", "All"], ["active", "Active"], ["delivered", "Delivered"], ["cancelled", "Cancelled"]];

function matches(filter, status) {
  if (filter === "all") return true;
  if (filter === "active") return ACTIVE_ORDER.has(status);
  return status === filter;
}

function itemsSummary(order) {
  const lines = order.lines || [];
  if (!lines.length) return "—";
  const first = lines[0];
  const qty = first.quantity > 1 ? ` × ${first.quantity}` : "";
  return `${first.name}${qty}${lines.length > 1 ? ` + ${lines.length - 1} more` : ""}`;
}

// =================================================================== list

export async function renderList(view, ctx) {
  let filter = ctx.query.get("filter") || "all";
  let orders = null;
  let failed = false;
  const tbody = h("tbody");
  const refreshAll = h("button", { id: "orders-refresh-all", class: "btn btn-secondary", type: "button" }, h("span", { "aria-hidden": "true", text: "⟳ " }), t("orders.refreshAll"));
  const filterGroup = h("div", { id: "orders-filter", class: "segmented", role: "radiogroup", "aria-label": "Filter orders" },
    FILTERS.map(([value, label]) => {
      const input = h("input", { type: "radio", name: "orders-filter", value, dataset: { filter: value }, checked: value === filter });
      input.addEventListener("change", () => { filter = value; paint(); });
      return h("label", {}, input, h("span", { text: label }));
    }));
  const table = h("table", { id: "orders-table" },
    h("caption", { class: "sr-only", text: "Your orders, newest first" }),
    h("thead", {}, h("tr", {},
      h("th", { scope: "col", text: "Order" }), h("th", { scope: "col", text: "Vendor" }), h("th", { scope: "col", text: "Items" }),
      h("th", { scope: "col", class: "num", text: "Total" }), h("th", { scope: "col", text: "Status" }), h("th", { scope: "col", text: "Placed" }))),
    tbody);
  const status = h("div");

  view.append(
    h("div", { class: "screen-head" }, h("h1", { text: t("orders.title") }), h("span", { class: "spacer" }), refreshAll),
    h("div", { class: "filters" }, filterGroup),
    h("div", { class: "table-wrap" }, table),
    status,
  );

  const skeleton = () => {
    replace(tbody, Array.from({ length: 4 }, () => h("tr", { class: "skeleton-row" },
      Array.from({ length: 6 }, () => h("td", {}, h("div", { class: "skeleton" }))))));
  };

  const paint = () => {
    clear(status);
    if (failed && !orders) {
      clear(tbody);
      status.append(h("p", { class: "notice-box", "data-tone": "danger" }, `✕ ${t("orders.loadError")} `,
        h("button", { class: "btn-link", type: "button", text: t("generic.retry"), onclick: () => load(true) })));
      return;
    }
    if (!orders) { skeleton(); return; }
    const rows = orders.filter((o) => matches(filter, o.status));
    if (!orders.length) {
      clear(tbody);
      status.append(h("p", { class: "empty" }, "No orders yet. Start in ", h("a", { href: "#/shop", text: "Shop" }), " — orders you approve appear here."));
      return;
    }
    if (!rows.length) {
      clear(tbody);
      status.append(h("p", { class: "empty", text: "No orders match this filter." }));
      return;
    }
    replace(tbody, rows.map((o) => {
      const ord = o.order || {};
      const href = `#/orders/${encodeURIComponent(ord.order_id)}`;
      const tr = h("tr", { class: "order-row", dataset: { orderId: ord.order_id, status: o.status } },
        h("td", {}, h("a", { href, title: ord.order_id, text: shortId(ord.order_id) })),
        h("td", { text: o.vendor_name || ord.vendor_id }),
        h("td", { class: "truncate", title: itemsSummary(ord), text: itemsSummary(ord) }),
        h("td", { class: "num", text: money(ord.total, ord.currency) }),
        h("td", {}, orderStatus(o.status),
          !o.receipt_verified && o.status !== "pending_payment" && o.status !== "cancelled"
            ? h("span", { class: "receipt-warning", title: "Receipt signature not verified", "aria-label": "Receipt signature not verified", text: "✕" }) : null),
        h("td", { title: o.created_at, text: time(o.created_at) }));
      tr.addEventListener("click", (e) => { if (!e.target.closest("a")) ctx.navigate(href); });
      return tr;
    }));
  };

  const load = async (showSkeleton = false) => {
    if (showSkeleton) { orders = null; failed = false; paint(); }
    try {
      const body = await get("/api/orders?limit=200");
      orders = body.orders;
      failed = false;
    } catch {
      failed = true;
    }
    paint();
  };

  refreshAll.addEventListener("click", async () => {
    const active = (orders || []).filter((o) => ACTIVE_ORDER.has(o.status)).slice(0, 10);
    const restore = busy(refreshAll, "Refreshing…");
    let changed = 0;
    let errors = 0;
    for (const o of active) {
      try {
        const out = await post(`/api/orders/${encodeURIComponent(o.order.order_id)}/refresh`);
        if (out.changed) changed += 1;
      } catch { errors += 1; }
    }
    restore();
    await load();
    if (errors) toast.error(`${errors} order${errors === 1 ? "" : "s"} could not be refreshed. ${t("orders.vendorDown")}`);
    else toast.ok(changed ? `${changed} order${changed === 1 ? "" : "s"} updated` : t("orders.noChange"));
  });

  paint();
  await load();
  const poll = setInterval(() => { if (document.visibilityState === "visible") load(); }, 10000);
  return { cleanup: () => clearInterval(poll) };
}

// =================================================================== detail

const SOURCE_LABEL = { checkout: "checkout", poll: "status check", callback: "callback" };

export async function renderDetail(view, orderId, ctx) {
  const head = h("h1", { title: orderId, text: `Order ${shortId(orderId)}` });
  const body = h("div", { class: "detail-grid" }, h("div", { class: "skeleton", style: { height: "120px" } }));
  view.append(h("div", { class: "screen-head" }, head), body);

  let order;
  try {
    order = await get(`/api/orders/${encodeURIComponent(orderId)}`);
  } catch (err) {
    clear(body);
    if (err instanceof ApiError && err.status === 404) {
      body.append(h("section", { class: "panel" }, h("p", { text: t("orders.notFound", { id: orderId }) }),
        h("div", { class: "panel-actions" }, h("a", { class: "btn btn-secondary", href: "#/orders", text: "All orders" }))));
    } else {
      body.append(h("section", { class: "panel", "data-tone": "danger" }, h("p", { text: `✕ ${err.message}` }),
        h("div", { class: "panel-actions" }, h("button", { class: "btn btn-secondary", type: "button", text: t("generic.retry"), onclick: () => ctx.navigate(location.hash, { replace: true }) }))));
    }
    return {};
  }

  const refresh = h("button", { id: "order-refresh", class: "btn btn-secondary", type: "button" }, h("span", { "aria-hidden": "true", text: "⟳ " }), t("orders.refresh"));
  const reorder = h("button", { id: "order-reorder", class: "btn btn-primary", type: "button" }, h("span", { "aria-hidden": "true", text: "↻ " }), t("orders.reorder"));
  const reorderArea = h("div");
  head.parentElement.append(h("span", { class: "spacer" }), refresh, reorder);
  head.parentElement.after(reorderArea);

  const paint = () => {
    const o = order.order || {};
    const cur = o.currency || ctx.config.currency || "EUR";
    const ship = o.shipping_address || {};
    const rcpt = order.receipt || {};
    const rawToggle = h("button", { id: "receipt-raw-toggle", class: "btn btn-ghost btn-sm", type: "button", "aria-expanded": "false", "aria-controls": "receipt-raw", text: "Show raw receipt" });
    const raw = h("div", { id: "receipt-raw", hidden: true });
    rawToggle.addEventListener("click", () => {
      const show = raw.hidden;
      raw.hidden = !show;
      rawToggle.setAttribute("aria-expanded", show ? "true" : "false");
      rawToggle.textContent = show ? "Hide raw receipt" : "Show raw receipt";
      if (show && !raw.firstChild) raw.append(jsonPane(order.receipt, "receipt", "Signed receipt"));
    });
    const items = h("table", { id: "order-items" },
      h("thead", {}, h("tr", {}, h("th", { scope: "col", text: "Item" }), h("th", { scope: "col", class: "num", text: "Qty" }),
        h("th", { scope: "col", class: "num", text: "Unit" }), h("th", { scope: "col", class: "num", text: "Total" }))),
      h("tbody", {},
        (o.lines || []).map((ln) => h("tr", {},
          h("td", {}, h("div", { text: ln.name }), h("div", { class: "mono small muted", text: ln.sku })),
          h("td", { class: "num", text: String(ln.quantity) }), h("td", { class: "num", text: money(ln.unit_price, cur) }),
          h("td", { class: "num", text: money(ln.line_total, cur) }))),
        Number(o.discount) > 0 ? h("tr", {}, h("td", { colspan: "3", text: "Discount" }), h("td", { class: "num", text: discount(o.discount, cur) })) : null,
        h("tr", {}, h("td", { colspan: "3", text: "Shipping" }), h("td", { class: "num", text: money(o.shipping, cur) })),
        h("tr", {}, h("td", { colspan: "3" }, h("strong", { text: "Total" })), h("td", { class: "num" }, h("strong", { text: money(o.total, cur) })))));

    replace(body,
      h("p", { class: "meta-line" },
        h("span", {}, h("strong", { text: order.vendor_name || o.vendor_id }), order.receipt_verified ? h("span", { class: "muted", text: " ✓" }) : null),
        h("span", { text: `placed ${dateTime(order.created_at)}` }),
        orderStatus(order.status),
        order.tracking_number ? h("span", { class: "mono", text: `Tracking ${order.tracking_number}` }) : null,
        h("span", { id: "order-token-hint", class: "mono small", title: "The order token is kept by the console and never shown", text: `Order token ${order.order_token_hint || "—"}` })),
      h("section", { class: "card" },
        h("h2", { class: "hashed", text: "Status" }),
        h("ol", { id: "order-timeline", class: "status-list" },
          (order.history || []).map((entry) => {
            const label = (ORDER_STATUS[entry.status] || { label: entry.status }).label;
            const sig = entry.source === "checkout" ? "✓ signed receipt"
              : entry.verified ? "✓ signature" : entry.source === "poll" ? "" : "✕ signature not verified";
            return h("li", { class: "status-entry", dataset: { status: entry.status, source: entry.source, applied: entry.applied ? "true" : "false" } },
              h("span", { class: "icon", "aria-hidden": "true", text: entry.applied ? "●" : "○" }),
              h("span", { class: "when", title: entry.at, text: timeSec(entry.at) }),
              h("span", { class: "what" },
                entry.applied ? h("strong", { text: label }) : h("span", { text: `${label} ignored` }),
                ` · ${SOURCE_LABEL[entry.source] || entry.source}`,
                sig ? ` · ${sig}` : "",
                entry.payload && entry.payload.sequence ? ` · seq ${entry.payload.sequence}` : "",
                entry.payload && entry.payload.tracking_number ? ` · tracking ${entry.payload.tracking_number}` : "",
                !entry.applied && entry.reason ? h("span", { class: "muted", text: ` — ✕ ${entry.reason}` }) : null));
          }))),
      h("section", { class: "card" }, h("h2", { class: "hashed", text: "Items" }), h("div", { class: "table-wrap" }, items)),
      h("section", { class: "card" },
        h("h2", { class: "hashed", text: "Receipt" }),
        h("p", { id: "order-receipt", dataset: { verified: order.receipt_verified ? "true" : "false" } },
          h("span", { class: "mono", title: rcpt.receipt_id || "", text: `${shortId(rcpt.receipt_id) || "—"} ` }),
          h("span", { class: "verify-text", text: order.receipt_verified
            ? `✓ signature verified (${kidFingerprint(order.receipt_kid)})`
            : `✕ ${t("receipt.bad", { reason: order.receipt_reason || "not verified" })}` }), " ",
          order.receipt ? rawToggle : null),
        raw,
        h("p", { class: "mid", text: `Ship to ${[ship.name, ship.line1, ship.line2, `${ship.postal_code || ""} ${ship.city || ""}`.trim(), ship.country].filter(Boolean).join(", ")}` }),
        h("p", { class: "mid mono small", text: `Payment ${o.payment_reference || "—"}` })),
    );
  };
  paint();

  refresh.addEventListener("click", async () => {
    const restore = busy(refresh, "Refreshing…");
    try {
      const out = await post(`/api/orders/${encodeURIComponent(orderId)}/refresh`);
      order = out;
      paint();
      toast.ok(out.changed ? t("orders.updated", { status: (ORDER_STATUS[out.status] || { label: out.status }).label }) : t("orders.noChange"));
    } catch (err) {
      toast.error(err.status === 503 ? t("orders.vendorDown") : err.message);
    } finally {
      restore();
    }
  });

  reorder.addEventListener("click", () => {
    const budget = ctx.config.defaults.query_budget;
    const keep = h("button", { class: "btn btn-secondary btn-sm", type: "button", text: "Not now" });
    const go = h("button", { class: "btn btn-primary btn-sm", type: "button", text: `Approve ${money(budget)} and reorder` });
    replace(reorderArea, h("div", { id: "reorder-confirm", class: "inline-confirm", role: "group", "aria-label": "Confirm reorder" },
      h("span", { text: t("reorder.confirm", { vendor: order.vendor_name || order.order.vendor_id, budget: money(budget) }) }), keep, go));
    go.focus();
    keep.addEventListener("click", () => { clear(reorderArea); reorder.focus(); });
    go.addEventListener("click", async () => {
      const restore = busy(go, "Preparing…");
      keep.disabled = true;
      reorder.disabled = true;
      try {
        const plan = await post(`/api/orders/${encodeURIComponent(orderId)}/reorder`, { query_budget: budget });
        clear(reorderArea);
        reorder.disabled = false;
        showReorderPlan(plan, order, ctx, reorder);
      } catch (err) {
        restore();
        keep.disabled = false;
        reorder.disabled = false;
        toast.error(err.status === 503 ? t("orders.vendorDown") : err.message);
      }
    });
  });
  return {};
}

// =================================================================== reorder dialog

function showReorderPlan(plan, order, ctx, opener) {
  const session = plan.session || {};
  const go = () => ctx.navigate(`#/shop/${encodeURIComponent(session.session_id)}`);
  const subs = plan.substitutions || [];
  if (!subs.length || subs.every((s) => s.kind === "same")) { go(); return; }

  const dialog = $("#reorder-dialog");
  const vendor = order.vendor_name || order.order.vendor_id;
  const cur = order.order.currency || "EUR";
  $("#reorder-title").textContent = t("reorder.title", { vendor });
  const bodyEl = $("#reorder-body");
  const choices = {};
  const cont = $("#reorder-continue");
  const cancel = $("#reorder-cancel");
  const needs = Boolean(plan.needs_choice);

  const syncContinue = () => {
    const missing = needs && subs.some((s) => s.kind === "alternatives" && !(s.sku in choices));
    cont.disabled = missing;
  };

  replace(bodyEl, subs.map((s) => {
    const row = h("div", { class: "substitution", dataset: { sku: s.sku, kind: s.kind } });
    const rep = s.replacement || {};
    if (s.kind === "same") {
      row.append(h("p", {}, h("strong", { text: s.name || s.sku }), ` — ${t("reorder.unchanged")} · ${money(s.previous_unit_price, cur)}`));
    } else if (s.kind === "successor") {
      row.append(h("div", { class: "sub-change" },
        h("div", {}, h("p", { text: s.name || s.sku }), h("p", { class: "small muted", text: money(s.previous_unit_price, cur) })),
        h("span", { "aria-hidden": "true", text: "→" }),
        h("div", {}, h("p", {}, h("strong", { text: rep.name || rep.sku })), h("p", { class: "small", text: money(rep.unit_price, cur) }))));
      if (s.notice) row.append(h("blockquote", { class: "vendor-notice", text: t("reorder.vendorSays", { vendor, notice: s.notice }) }));
      if (s.sunset_at) row.append(h("p", { class: "small muted", text: `Sold until ${day(s.sunset_at)}` }));
    } else if (s.kind === "alternatives") {
      row.append(h("p", {}, h("strong", { text: s.name || s.sku }), h("span", { class: "muted", text: ` ✕ ${t("reorder.noSuccessor")}` })));
      if (s.notice) row.append(h("blockquote", { class: "vendor-notice", text: t("reorder.vendorSays", { vendor, notice: s.notice }) }));
      if (needs) {
        const group = h("div", { class: "alt-options", role: "radiogroup", "aria-label": `${t("reorder.pickAlt")} ${s.name || s.sku}` },
          h("span", { class: "small", text: t("reorder.pickAlt") }));
        const opt = (value, label) => {
          const input = h("input", { type: "radio", name: `alt-${s.sku}`, value: value ?? "", dataset: value ? { altSku: value } : {} });
          input.addEventListener("change", () => { choices[s.sku] = value; syncContinue(); });
          return h("label", { class: "check" }, input, h("span", { text: label }));
        };
        for (const alt of s.alternatives || []) group.append(opt(alt.sku, `${alt.name || alt.sku}${alt.unit_price ? ` ${money(alt.unit_price, cur)}` : ""}`));
        group.append(opt(null, t("reorder.skip")));
        row.append(group);
      } else if ((s.alternatives || []).length) {
        row.append(h("ul", { class: "event-list" }, s.alternatives.map((alt) =>
          h("li", { dataset: { altSku: alt.sku }, text: `${alt.name || alt.sku}${alt.unit_price ? ` ${money(alt.unit_price, cur)}` : ""}` }))),
        h("p", { class: "small muted", text: t("reorder.altInfo") }));
      }
    } else {
      row.append(h("p", {}, h("strong", { text: s.name || s.sku }), h("span", { class: "muted", text: ` ✕ ${t("reorder.unavailable")}` })));
    }
    return row;
  }));
  syncContinue();

  let continued = false;
  cont.onclick = async () => {
    const restore = busy(cont, "Continuing…");
    try {
      if (needs) await post(`/api/sessions/${encodeURIComponent(session.session_id)}/reorder-choices`, { choices });
      continued = true;
      closeDialog(dialog);
      go();
    } catch (err) {
      toast.error(err.message);
    } finally {
      restore();
      syncContinue();
    }
  };
  cancel.onclick = () => closeDialog(dialog);
  openDialog(dialog, {
    opener,
    onClose: async () => {
      if (continued) return;
      try { await post(`/api/sessions/${encodeURIComponent(session.session_id)}/decision`, { approve: false, offer_id: null }); } catch { /* already ended */ }
      toast.info("Reorder cancelled. Nothing was bought.");
    },
  });
}
