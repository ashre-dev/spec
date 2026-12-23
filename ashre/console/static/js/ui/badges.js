// Status chips and badges. Status is always text + icon + colour, never colour alone.

import { h } from "../dom.js";
import { ORDER_STATUS } from "../copy.js";

const HTTP_TEXT = { 200: "200", 201: "201", 402: "402 Payment Required", 404: "404", 500: "500" };

/** `.http-chip[data-http-status]`: 2xx ok, 402 warning, other 4xx/5xx danger, none muted. */
export function httpChip(status) {
  if (status === null || status === undefined) {
    return h("span", { class: "http-chip", dataset: { httpStatus: "none" }, "data-tone": "muted", text: "no response" });
  }
  const s = Number(status);
  const tone = s >= 200 && s < 300 ? "ok" : s === 402 ? "warn" : "danger";
  return h("span", { class: "http-chip", dataset: { httpStatus: String(s) }, "data-tone": tone, text: HTTP_TEXT[s] || String(s) });
}

export function badge(kind, text, tone, icon) {
  return h("span", { class: "badge", dataset: { badge: kind }, "data-tone": tone }, icon ? h("span", { "aria-hidden": "true", text: icon }) : null, text);
}

export function verifiedVendorBadge(verified) {
  return verified
    ? badge("verified-vendor", "Verified vendor", "ok", "✓")
    : badge("unverified-vendor", "Not verified", "danger", "✕");
}

export function orderStatus(status) {
  const meta = ORDER_STATUS[status] || { label: status, tone: "muted" };
  return h("span", { class: "order-status", dataset: { status }, "data-tone": meta.tone },
    h("span", { class: "dot", "aria-hidden": "true" }), meta.label);
}

export function productStatus(status) {
  const tones = { active: ["Active", "ok", "●"], deprecated: ["Deprecated", "warn", "⚠"], discontinued: ["Discontinued", "muted", "○"] };
  const [label, tone, icon] = tones[status] || [status, "muted", "○"];
  return h("span", { class: "status-chip", "data-tone": tone }, h("span", { "aria-hidden": "true", text: icon }), label);
}

export function isProblemStatus(status) {
  return status === null || status === undefined || Number(status) >= 400;
}
