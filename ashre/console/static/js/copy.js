// Copy deck (console-ux §13), state labels, the agent event contract (§10) and event detail lines.

import { kidFingerprint, money, timeSec } from "./format.js";

export const COPY = {
  "shop.title": "Shop",
  "shop.lede": "Ask an agent to find it. It pays for catalog access within your budget, compares verified vendors and asks you before it buys anything.",
  "shop.intent.label": "What do you need?",
  "shop.intent.placeholder": "e.g. waterproof jacket under 200 EUR, size M",
  "shop.examples": ["waterproof jacket under €200", "USB-C power bank 20000mAh", "100 × 10k ohm resistor"],
  "shop.shipsTo.label": "Ship to",
  "shop.budget.label": "Query budget (paid catalog access)",
  "shop.budget.help": "Each vendor charges a small fee to search its catalog. The agent never spends more than this without asking.",
  "shop.budget.approve": "I approve spending up to {budget} on catalog access for this search.",
  "shop.submit": "Start shopping",
  "shop.submitting": "Starting…",
  "shop.resume": "Resume your running session →",
  "error.intent.required": "Tell the agent what you are looking for (at least 3 characters).",
  "error.budget.format": "Enter an amount like 0.50.",
  "error.budget.range": "Choose a budget between {min} and {max}.",
  "error.budget.approve": "Please approve the query budget to start.",
  "session.connecting": "Connecting to the agent…",
  "session.paused": "Live updates paused. Reconnecting…",
  "session.notFound": "This session does not exist or has expired.",
  "session.failed": "The agent could not finish.",
  "session.cancelled": "Session cancelled. Nothing was bought.",
  "session.spent": "Spent on catalog access: {spent} of {limit}",
  "session.cancel": "Cancel session",
  "session.cancel.confirm": "Cancel this session?",
  "session.newSearch": "Start a new search",
  "approval.title": "Choose an offer",
  "approval.lede": "The agent found {n} verified offers. Nothing is bought until you approve one.",
  "approval.approve": "Approve and pay {total}",
  "approval.decline": "Decline all offers",
  "approval.decline.confirm": "Decline every offer and end the session?",
  "approval.expiresIn": "Quote expires in {mmss}",
  "approval.expiringSoon": "Expires in {mmss} — approve soon",
  "approval.expired": "Expired. The agent will fetch a fresh quote.",
  "approval.validFor": "Offers valid for {mmss}",
  "approval.sigOk": "Signature verified",
  "approval.sigBad": "Signature not verified — {reason}",
  "approval.unverifiedVendor": "Cannot buy from an unverified vendor",
  "approval.why": "Why: {reasons}",
  "approval.empty": "No vendor had a matching item within your limits.",
  "approval.buying": "Buying {item} from {vendor} for {total}…",
  "approval.expiredToast": "That offer expired. The agent is fetching a fresh quote…",
  "approval.notWaiting": "This session is no longer waiting for approval.",
  "approval.network": "Could not reach the console. Your approval was not sent.",
  "receipt.title": "Order placed ✓",
  "receipt.pending": "Order placed — payment pending",
  "receipt.pendingHelp": "Bank transfer is processing. The receipt arrives when the payment settles.",
  "receipt.ok": "Receipt signature verified",
  "receipt.bad": "Receipt signature NOT verified — {reason}. Do not rely on this receipt.",
  "receipt.tokenHint": "Order token {hint} (kept by the console, never shown)",
  "orders.title": "Orders",
  "orders.empty": "No orders yet. Start in Shop — orders you approve appear here.",
  "orders.refresh": "Refresh status",
  "orders.refreshAll": "Refresh all",
  "orders.reorder": "Reorder",
  "orders.updated": "Status updated: {status}",
  "orders.noChange": "No change",
  "orders.vendorDown": "The vendor could not be reached. Try again later.",
  "orders.loadError": "Could not load orders.",
  "orders.notFound": "We have no order with id {id}.",
  "reorder.title": "Reorder from {vendor}",
  "reorder.lede": "Some items have changed since you bought them.",
  "reorder.vendorSays": "{vendor} says: “{notice}”",
  "reorder.noSuccessor": "Discontinued, no direct successor",
  "reorder.pickAlt": "Pick an alternative:",
  "reorder.skip": "Skip this item",
  "reorder.footer": "The agent will get fresh signed quotes. You approve before anything is paid.",
  "reorder.continue": "Continue to quotes",
  "reorder.unchanged": "Unchanged",
  "reorder.unavailable": "Not available any more",
  "reorder.altInfo": "The agent offers these as separate options in the approval step.",
  "reorder.confirm": "Reorder from {vendor}? The agent may spend up to {budget} on catalog access to get fresh quotes.",
  "merchants.title": "Merchants",
  "merchants.search": "Search SKU, name, tag…",
  "merchants.count": "{total} products · page {page}/{pages}",
  "merchants.priceSaved": "Price saved — {sku} now v{version}",
  "merchants.stockSaved": "Stock saved",
  "merchants.deprecate.title": "Deprecate {sku}",
  "merchants.deprecate.lede": "It stays purchasable until the sunset date, hidden from search.",
  "merchants.deprecate.submit": "Deprecate product",
  "merchants.discontinue.title": "Discontinue {sku}",
  "merchants.discontinue.warning": "Discontinuing is permanent. The SKU stays resolvable for past orders and mirrors, but it can never be sold again.",
  "merchants.discontinue.ack": "I understand this cannot be undone",
  "merchants.discontinue.submit": "Discontinue product",
  "merchants.reactivated": "{sku} is active again (v{version})",
  "merchants.deprecated": "{sku} deprecated (v{version})",
  "merchants.discontinued": "{sku} discontinued (v{version})",
  "merchants.tombstone": "Tombstone — kept forever",
  "merchants.feed.empty": "No catalog changes yet.",
  "merchants.feed.lost": "Older history is no longer retained.",
  "merchants.refresh.button": "Run seasonal refresh",
  "merchants.refresh.title": "Run “{name}” on {vendor}?",
  "merchants.refresh.titleFallback": "Run the seasonal refresh on {vendor}?",
  "merchants.refresh.body": "This changes the live catalog: {additions} additions · {price_changes} price changes · {deprecations} deprecations (with successors) · {discontinuations} discontinuations. Buyers' mirrors will pick it up through the change feed.",
  "merchants.refresh.fallback": "This applies the seasonal range refresh (additions, price changes, deprecations with successors and discontinuations) to the live catalog.",
  "merchants.refresh.apply": "Apply refresh",
  "merchants.refresh.applying": "Applying…",
  "merchants.refresh.done": "Refresh applied: catalog v{old} → v{new}",
  "merchants.callback.ok": "Callback delivered (HTTP {status}, seq {sequence})",
  "merchants.callback.failed": "Callback failed: {error} — the vendor will retry",
  "merchants.callback.none": "No callback URL",
  "merchants.empty": "No products match “{q}”.",
  "merchants.loadError": "Could not load products from {vendor}.",
  "merchants.offline": "{vendor}'s admin API is not reachable.",
  "merchants.orders.empty": "No orders yet.",
  "merchants.none": "No merchants are configured in this console.",
  "registry.title": "Registry",
  "registry.empty": "No vendors are registered yet. Run `uv run ashre up` to seed and register the reference vendors.",
  "registry.down": "The registry at {url} is not reachable.",
  "registry.inSync": "In sync with the live catalog",
  "registry.stale": "Stale: registry has v{a}, vendor is at v{b}",
  "registry.unknown": "Live catalog not reachable",
  "registry.verify": "Verify again",
  "registry.refresh": "Refresh",
  "registry.verified": "Verified {name}",
  "registry.refreshed": "Refreshed {name}",
  "generic.retry": "Retry",
  "generic.cancel": "Cancel",
  "generic.notFound": "Page not found",
  "generic.network": "Could not reach the console. Check that `ashre up` is running.",
};

/** t("approval.approve", {total: "€65.90"}) */
export function t(key, vars = {}) {
  const template = COPY[key];
  if (typeof template !== "string") return key;
  return template.replace(/\{(\w+)\}/g, (_, name) => (vars[name] ?? `{${name}}`));
}

export const STATE_LABELS = {
  discovering: "Discovering vendors",
  connecting: "Connecting to vendors",
  paying_access: "Paying for access",
  searching: "Searching catalogs",
  quoting: "Getting signed quotes",
  awaiting_approval: "Waiting for your approval",
  purchasing: "Buying",
  completed: "Completed",
  failed: "Failed",
  cancelled: "Cancelled",
};

export const STATE_TONE = {
  discovering: "info", connecting: "info", paying_access: "info", searching: "info", quoting: "info",
  awaiting_approval: "warn", purchasing: "info", completed: "ok", failed: "danger", cancelled: "muted",
};

export const STATE_ORDER = ["discovering", "connecting", "paying_access", "searching", "quoting", "awaiting_approval",
  "purchasing", "completed", "failed", "cancelled"];

export const EVENT_TYPES = [
  "session.started", "registry.discovered", "vendor.connected", "vendor.payment_required", "payment.access_paid",
  "vendor.access_granted", "vendor.search_results", "vendor.skipped", "quote.received", "quote.verified",
  "quote.rejected", "approval.required", "approval.granted", "approval.declined", "reservation.held",
  "payment.order_paid", "order.placed", "receipt.verified", "session.completed", "session.failed",
  "session.cancelled", "wire",
];

export const TERMINAL_TYPES = new Set(["session.completed", "session.failed", "session.cancelled"]);
export const TERMINAL_STATES = new Set(["completed", "failed", "cancelled"]);

const STATE_AFTER = {
  "session.started": "discovering",
  "registry.discovered": "connecting", "vendor.connected": "connecting",
  "vendor.payment_required": "paying_access", "payment.access_paid": "paying_access", "vendor.access_granted": "paying_access",
  "vendor.search_results": "searching", "vendor.skipped": "searching",
  "quote.received": "quoting", "quote.verified": "quoting", "quote.rejected": "quoting",
  "approval.required": "awaiting_approval",
  "approval.granted": "purchasing", "reservation.held": "purchasing", "payment.order_paid": "purchasing",
  "order.placed": "purchasing", "receipt.verified": "purchasing",
  "session.completed": "completed", "session.failed": "failed", "session.cancelled": "cancelled",
};

/** Next state per §10.4: `data.state` wins; never backwards except awaiting_approval → quoting (re-quote). */
export function nextState(current, event) {
  const explicit = event.data && STATE_LABELS[event.data.state] ? event.data.state : null;
  const next = explicit || STATE_AFTER[event.type];
  if (!next) return current;
  if (TERMINAL_STATES.has(current)) return current;
  const ci = STATE_ORDER.indexOf(current);
  const ni = STATE_ORDER.indexOf(next);
  if (explicit || TERMINAL_STATES.has(next)) return next;
  if (next === "quoting" && current === "awaiting_approval") return next;
  return ni >= ci ? next : current;
}

/** Target lane of an event (the arrow), from §10.3. */
export function eventTarget(event) {
  const d = event.data || {};
  switch (event.type) {
    case "session.started": return "buyer-agent";
    case "registry.discovered": case "vendor.connected": case "vendor.payment_required": case "payment.access_paid":
    case "vendor.access_granted": case "vendor.search_results": case "quote.received": case "reservation.held":
    case "order.placed":
      return event.actor === "buyer-agent" ? null : "buyer-agent";
    case "vendor.skipped": return d.vendor_id || null;
    case "approval.required": return "shopper";
    case "approval.granted": case "approval.declined": return "buyer-agent";
    case "payment.order_paid": return d.vendor_id || null;
    case "session.completed": case "session.failed": case "session.cancelled": return "shopper";
    case "quote.rejected": return event.actor === "buyer-agent" ? null : "buyer-agent";
    default: return null;
  }
}

/** Card kind (left border colour), §4.2.1. */
export function eventKind(event) {
  const d = event.data || {};
  if (["vendor.skipped", "quote.rejected", "session.failed"].includes(event.type)) return "danger";
  if (event.type === "receipt.verified") return d.verified === false ? "danger" : "ok";
  if (["vendor.payment_required", "approval.required"].includes(event.type)) return d.matches_registry === false ? "danger" : "warning";
  if (["quote.verified", "session.completed"].includes(event.type)) return "ok";
  return "default";
}

export const SKIP_REASONS = {
  not_verified: () => "Not verified by the registry",
  challenge_mismatch: () => "Payment request did not match the registry",
  budget_exhausted: () => "Query budget used up",
  unreachable: () => "Vendor unreachable",
  ships_to_unsupported: (_d, ctx) => `Does not ship to ${ctx.shipsTo || "your country"}`,
  no_results: () => "No matching products",
  error: (d) => d.message || "error",
};

/**
 * Detail line below the summary (§13.3). Returns an array of {text, tone?} parts, or null.
 * `ctx` carries currency, budget limit and the lane names.
 */
export function detailParts(event, ctx = {}) {
  const d = event.data || {};
  const cur = d.currency || ctx.currency || "EUR";
  const m = (v) => money(v, cur);
  switch (event.type) {
    case "registry.discovered": {
      const names = (d.vendors || []).map((v) => v.name || v.vendor_id).join(", ");
      return [{ text: `${d.count ?? (d.vendors || []).length} verified vendors${names ? `: ${names}` : ""}` }];
    }
    case "vendor.connected": {
      const c = d.catalog || {};
      return [{ text: `catalog v${c.version ?? "?"} · ${c.product_count ?? "?"} products · access ${m((d.access || {}).price)}` }];
    }
    case "vendor.payment_required": {
      const ch = d.challenge || {};
      const parts = [{ text: `${money(ch.price, ch.currency || cur)} to ${(ch.pay_to || {}).account_id || "?"} ` }];
      if (d.matches_registry === false) parts.push({ text: `✕ does not match the registry (${(d.mismatched || []).join(", ")}) — not paid`, tone: "bad" });
      else parts.push({ text: "✓ matches the registry manifest", tone: "ok" });
      return parts;
    }
    case "payment.access_paid":
      return [{ text: `${d.method || "card"} · ${d.payment_reference_hint || "—"} · ${d.status || "—"} · budget ${m(d.budget_spent)}/${m(ctx.budgetLimit)}` }];
    case "vendor.access_granted":
      return [{ text: `token ${d.token_hint || "—"} · valid until ${timeSec(d.expires_at)}` }];
    case "vendor.search_results":
      return [{ text: `${d.total ?? (d.results || []).length} results` }];
    case "vendor.skipped": {
      const fn = SKIP_REASONS[d.reason] || SKIP_REASONS.error;
      return [{ text: `✕ ${fn(d, ctx)}`, tone: "bad" }];
    }
    case "quote.received":
      return [{ text: `${m(d.total)} · expires ${timeSec(d.expires_at)}` }];
    case "quote.verified":
      return [{ text: `✓ ${kidFingerprint(d.kid)}`, tone: "ok" }];
    case "quote.rejected":
      return [{ text: `✕ ${d.message || d.reason || "rejected"}`, tone: "bad" }];
    case "approval.required":
      return [{ text: `${(d.offers || []).length} offers waiting for you` }];
    case "approval.granted": {
      const vendor = (ctx.vendorNames || {})[d.vendor_id] || d.vendor_id;
      return [{ text: `Approved ${m(d.total)} at ${vendor}` }];
    }
    case "approval.declined":
      return [{ text: d.reason === "cancelled" ? "Cancelled by the shopper" : "Declined by the shopper" }];
    case "reservation.held":
      return [{ text: `stock held until ${timeSec(d.expires_at)}` }];
    case "payment.order_paid":
      return [{ text: `${m(d.amount)} · ${d.method || "card"} · ${d.status || "—"}` }];
    case "order.placed":
      return [{ text: `${d.order_id || "—"} · ${d.status || "—"}` }];
    case "receipt.verified":
      return d.verified === false
        ? [{ text: `✕ ${d.reason || "receipt signature not verified"}`, tone: "bad" }]
        : [{ text: `✓ ${kidFingerprint(d.kid)}`, tone: "ok" }];
    case "session.completed":
      return [{ text: `Order ${d.order_id || "—"} · ${m(d.total)}` }];
    case "session.failed": {
      const e = d.error || {};
      return [{ text: `${e.code || "error"}: ${e.message || ""}`, tone: "bad" }];
    }
    case "session.cancelled":
      return [{ text: `Nothing was bought · access spent ${m(d.access_spent)}` }];
    default:
      return null;
  }
}

export const LANE_LABELS = { shopper: "Shopper", "buyer-agent": "Buyer agent", registry: "Registry", psp: "PSP" };

export const ORDER_STATUS = {
  pending_payment: { label: "Payment pending", tone: "warn" },
  confirmed: { label: "Confirmed", tone: "info" },
  packed: { label: "Packed", tone: "info" },
  shipped: { label: "Shipped", tone: "info" },
  delivered: { label: "Delivered", tone: "ok" },
  cancelled: { label: "Cancelled", tone: "muted" },
};

export const ACTIVE_ORDER = new Set(["pending_payment", "confirmed", "packed", "shipped"]);
