// Registry: registered vendors with verification status, health, catalog snapshot vs the live
// catalog (freshness), key fingerprint, and Verify / Refresh actions. console-ux §7.

import { get, post } from "../api.js";
import { t } from "../copy.js";
import { append, busy, clear, h, replace } from "../dom.js";
import { dateTime, digestShort, relative } from "../format.js";
import * as toast from "../ui/toast.js";

const STATUS = {
  verified: ["✓ Verified", "ok"],
  pending: ["Pending verification", "warn"],
  failed: ["✕ Verification failed", "danger"],
  suspended: ["Suspended", "muted"],
};
const HEALTH = { healthy: ["Healthy", "ok"], degraded: ["Degraded", "warn"], unreachable: ["Unreachable", "danger"], unknown: ["Unknown", "muted"] };

export async function render(view, ctx) {
  const urlEl = h("span", { class: "mono muted", text: ctx.config.registry_url || "" });
  const reload = h("button", { class: "btn btn-secondary", type: "button" }, h("span", { "aria-hidden": "true", text: "⟳ " }), "Reload");
  const grid = h("div", { id: "registry-vendors", "aria-live": "polite" });
  view.append(h("div", { class: "screen-head" }, h("h1", { text: t("registry.title") }), urlEl, h("span", { class: "spacer" }), reload), grid);

  const skeleton = () => replace(grid, [1, 2].map(() => h("div", { class: "vendor-card" }, h("div", { class: "skeleton", style: { height: "18px", width: "60%" } }), h("div", { class: "skeleton", style: { height: "120px" } }))));

  const load = async () => {
    skeleton();
    let body;
    try {
      body = await get("/api/registry/vendors");
    } catch (err) {
      clear(grid);
      grid.append(h("section", { class: "panel", "data-tone": "danger" },
        h("p", { text: `✕ ${err.status === 503 ? t("registry.down", { url: ctx.config.registry_url || "the configured URL" }) : err.message}` }),
        h("div", { class: "panel-actions" }, h("button", { class: "btn btn-secondary", type: "button", text: t("generic.retry"), onclick: load }))));
      return;
    }
    urlEl.textContent = body.registry_url;
    if (!body.vendors.length) {
      replace(grid, h("p", { class: "empty", text: t("registry.empty") }));
      return;
    }
    replace(grid, body.vendors.map((v) => card(v, load)));
  };
  reload.addEventListener("click", load);
  await load();
  return {};
}

function card(v, reloadAll) {
  const r = v.record || {};
  const m = r.manifest || {};
  const [statusText, statusTone] = STATUS[r.status] || [r.status, "muted"];
  const health = r.health || { status: "unknown" };
  const [healthText, healthTone] = HEALTH[health.status] || HEALTH.unknown;
  const snap = r.catalog || m.catalog || {};
  const live = (v.live && v.live.catalog) || null;
  const kid = (m.public_key || {}).kid || "";
  const name = m.name || r.vendor_id;

  const el = h("article", { class: "vendor-card", dataset: { vendorId: r.vendor_id, status: r.status }, "aria-label": name });
  const verifyBtn = h("button", { class: "btn btn-secondary btn-sm", type: "button", dataset: { action: "verify", vendorId: r.vendor_id }, text: t("registry.verify") });
  const refreshBtn = h("button", { class: "btn btn-ghost btn-sm", type: "button", dataset: { action: "refresh", vendorId: r.vendor_id }, text: t("registry.refresh") });

  let freshText;
  if (v.freshness === "in_sync") freshText = `✓ ${t("registry.inSync")}`;
  else if (v.freshness === "stale") freshText = `⚠ ${t("registry.stale", { a: snap.version ?? "?", b: live ? live.version : "?" })}`;
  else freshText = `○ ${t("registry.unknown")}`;

  append(el, [
    h("div", { class: "vendor-card-head" },
      h("h2", { class: "h3", style: { fontSize: "var(--fs-lg)" }, text: name }),
      h("span", { class: "badge vendor-status", dataset: { status: r.status }, "data-tone": statusTone, text: statusText })),
    h("p", { class: "mono small muted", text: `${r.vendor_id} · ${m.mcp_endpoint || ""}` }),
    r.status === "failed" && r.verification_error ? h("p", { class: "verify-error", text: `✕ ${r.verification_error}` }) : null,
    h("dl", {},
      h("dt", { text: "Health" }),
      h("dd", { class: "vendor-health", dataset: { health: health.status }, "data-tone": healthTone },
        h("span", { class: "dot", "aria-hidden": "true" }), ` ${healthText}`,
        health.latency_ms !== null && health.latency_ms !== undefined ? ` · ${Math.round(health.latency_ms)} ms` : "",
        health.checked_at ? h("span", { class: "muted", title: health.checked_at, text: ` · checked ${relative(health.checked_at)}` }) : null),
      h("dt", { text: "Catalog" }),
      h("dd", { class: "vendor-catalog", title: snap.digest || "", text: snap.version !== undefined ? `v${snap.version} · ${snap.product_count} products · ${digestShort(snap.digest)}` : "No snapshot yet" }),
      h("dt", { text: "Freshness" }),
      h("dd", { class: "vendor-freshness", dataset: { freshness: v.freshness || "unknown" } }, freshText,
        v.freshness === "stale" ? h("button", { class: "btn-link small", type: "button", text: " Refresh", onclick: () => refreshBtn.click() }) : null),
      h("dt", { text: "Key" }),
      h("dd", { class: "vendor-key", title: kid, text: `${r.vendor_id} # ${v.key_fingerprint || "—"}` }),
      h("dt", { text: "Verified" }),
      h("dd", { title: r.verified_at || "", text: r.verified_at ? dateTime(r.verified_at) : "—" }),
      h("dt", { text: "Ships to" }),
      h("dd", { class: "small", text: (m.ships_to || []).join(" ") || "—" })),
    h("div", { class: "panel-actions" }, verifyBtn, refreshBtn),
  ]);

  verifyBtn.addEventListener("click", async () => {
    const restore = busy(verifyBtn, "Verifying…");
    try {
      await post(`/api/registry/vendors/${encodeURIComponent(r.vendor_id)}/verify`);
      toast.ok(t("registry.verified", { name }));
      await reloadAll();
    } catch (err) {
      restore();
      if (err.code === "verification_failed") {
        const box = el.querySelector(".verify-error") || h("p", { class: "verify-error" });
        box.textContent = `✕ ${(err.details && err.details.verification_error) || err.message}`;
        el.querySelector(".vendor-card-head").after(box);
        const badge = el.querySelector(".vendor-status");
        badge.dataset.status = "failed";
        badge.setAttribute("data-tone", "danger");
        badge.textContent = STATUS.failed[0];
        el.dataset.status = "failed";
      }
      toast.error(err.message);
    }
  });
  refreshBtn.addEventListener("click", async () => {
    const restore = busy(refreshBtn, "Refreshing…");
    try {
      await post(`/api/registry/vendors/${encodeURIComponent(r.vendor_id)}/refresh`);
      toast.ok(t("registry.refreshed", { name }));
      await reloadAll();
    } catch (err) {
      restore();
      toast.error(err.message);
    }
  });
  return el;
}
