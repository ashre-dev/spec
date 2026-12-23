// Merchants back-office: stats, 600-row product table (search, filters, paging, inline price/stock
// edits, lifecycle dialogs), change feed, orders with ship actions, seasonal refresh. console-ux §6.
// Every call goes through the console's merchant proxy; the admin key never reaches the browser.

import { ApiError, get, patch, post, qs } from "../api.js";
import { t } from "../copy.js";
import { $, $$, busy, clear, copyText, debounce, h, prefersReducedMotion, replace } from "../dom.js";
import { dateTime, digestShort, money, shortId, time } from "../format.js";
import { orderStatus, productStatus } from "../ui/badges.js";
import { closeDialog, openDialog } from "../ui/dialog.js";
import * as toast from "../ui/toast.js";

const PAGE_SIZE = 50;
const PRICE_RE = /^\d{1,12}(\.\d{1,2})?$/;
const STATUSES = [["all", "All"], ["active", "Active"], ["deprecated", "Depr."], ["discontinued", "Disc."]];

export async function render(view, vendorId, ctx) {
  let merchants = [];
  try {
    merchants = (await get("/api/merchants")).merchants || [];
  } catch (err) {
    view.append(h("h1", { text: t("merchants.title") }), h("section", { class: "panel", "data-tone": "danger" },
      h("p", { text: `✕ ${err.message}` }),
      h("div", { class: "panel-actions" }, h("button", { class: "btn btn-secondary", type: "button", text: t("generic.retry"), onclick: () => ctx.navigate(location.hash, { replace: true }) }))));
    return {};
  }
  if (!merchants.length) {
    view.append(h("h1", { text: t("merchants.title") }), h("p", { class: "empty", text: t("merchants.none") }));
    return {};
  }
  if (!vendorId) {
    const first = merchants.find((m) => m.available) || merchants[0];
    vendorId = first.vendor_id;
    history.replaceState(null, "", `#/merchants/${encodeURIComponent(vendorId)}`);
  }
  const merchant = merchants.find((m) => m.vendor_id === vendorId);
  if (!merchant) {
    view.append(h("h1", { text: t("merchants.title") }), h("section", { class: "panel" },
      h("p", { text: `No merchant ${vendorId} is configured in this console.` }),
      h("div", { class: "panel-actions" }, h("a", { class: "btn btn-secondary", href: `#/merchants/${encodeURIComponent(merchants[0].vendor_id)}`, text: merchants[0].name }))));
    return {};
  }
  const screen = new MerchantScreen(view, merchant, merchants, ctx);
  await screen.mount();
  return { cleanup: () => screen.destroy(), update: (query) => screen.updateFromQuery(query) };
}

class MerchantScreen {
  constructor(view, merchant, merchants, ctx) {
    this.view = view;
    this.m = merchant;
    this.merchants = merchants;
    this.ctx = ctx;
    this.base = `/api/merchants/${encodeURIComponent(merchant.vendor_id)}`;
    this.cur = merchant.currency || ctx.config.currency || "EUR";
    this.noticeDays = (merchant.policies && merchant.policies.deprecation_notice_days) ?? 30;
    const q = ctx.query;
    this.filters = { q: q.get("q") || "", status: q.get("status") || "all", category: q.get("category") || "", page: Math.max(1, Number(q.get("page")) || 1) };
    this.products = [];
    this.total = 0;
    this.stats = null;
    this.feed = { items: [], last: null, oldest: null, lost: false };
    this.orderCallbacks = new Map();
    this.timers = [];
    this.destroyed = false;
    this.loadSeq = 0;
  }

  // ------------------------------------------------------------- layout

  async mount() {
    const m = this.m;
    this.switcher = h("select", { id: "merchant-switcher", "aria-label": "Vendor" },
      this.merchants.map((x) => h("option", { value: x.vendor_id, disabled: !x.available && x.vendor_id !== m.vendor_id, selected: x.vendor_id === m.vendor_id, text: `${x.name}${x.available ? "" : " (offline)"}` })));
    this.switcher.addEventListener("change", () => this.ctx.navigate(`#/merchants/${encodeURIComponent(this.switcher.value)}`));
    this.refreshBtn = h("button", { id: "run-seasonal-refresh", class: "btn btn-secondary", type: "button", text: t("merchants.refresh.button") });
    this.refreshBtn.addEventListener("click", () => this.openRefresh());
    this.refreshRegion = h("section", { id: "refresh-confirm", class: "panel", role: "region", "aria-live": "polite", "aria-label": "Seasonal refresh", tabindex: "-1", hidden: true });
    this.statsEl = h("div", { id: "merchant-stats", class: "stats" });
    this.body = h("div");

    this.view.append(
      h("div", { class: "screen-head merchant-head" },
        h("h1", { text: t("merchants.title") }),
        h("label", { class: "field-inline" }, "Vendor", this.switcher),
        h("span", { class: "spacer" }),
        this.refreshBtn),
      this.refreshRegion,
      this.statsEl,
      this.body,
    );
    if (!m.available) { this.showOffline(); return; }
    this.buildBody();
    this.paintStatsSkeleton();
    await this.loadStats();
    if (this.destroyed || this.offline) return;
    await Promise.all([this.loadProducts(), this.loadFeed(), this.loadOrders()]);
    this.timers.push(setInterval(() => { if (document.visibilityState === "visible") this.pollFeed(); }, 5000));
    this.timers.push(setInterval(() => { if (document.visibilityState === "visible") this.loadOrders(); }, 10000));
  }

  destroy() {
    this.destroyed = true;
    this.timers.forEach(clearInterval);
    if (this.search) this.search.cancel?.();
    document.removeEventListener("click", this.outsideClick);
  }

  showOffline() {
    this.offline = true;
    this.refreshBtn.disabled = true;
    clear(this.statsEl);
    replace(this.body, h("section", { class: "panel", "data-tone": "danger" },
      h("p", { text: `✕ ${t("merchants.offline", { vendor: this.m.name })}` }),
      h("div", { class: "panel-actions" }, h("button", { class: "btn btn-secondary", type: "button", text: t("generic.retry"), onclick: () => this.ctx.navigate(location.hash, { replace: true }) }))));
  }

  buildBody() {
    this.searchInput = h("input", { id: "product-search", type: "search", placeholder: t("merchants.search"), "aria-label": "Search products", value: this.filters.q, autocomplete: "off" });
    this.search = debounce(() => { this.filters.q = this.searchInput.value.trim(); this.filters.page = 1; this.syncHash(); this.loadProducts(); }, 250);
    this.searchInput.addEventListener("input", this.search);
    this.statusFilter = h("div", { id: "product-status-filter", class: "segmented", role: "radiogroup", "aria-label": "Status" },
      STATUSES.map(([value, label]) => {
        const input = h("input", { type: "radio", name: "product-status", value, dataset: { status: value }, checked: value === this.filters.status });
        input.addEventListener("change", () => { this.filters.status = value; this.filters.page = 1; this.syncHash(); this.loadProducts(); });
        return h("label", { title: value }, input, h("span", { text: label }));
      }));
    this.categorySelect = h("select", { id: "product-category", "aria-label": "Category" }, h("option", { value: "", text: "All categories" }));
    this.categorySelect.addEventListener("change", () => { this.filters.category = this.categorySelect.value; this.filters.page = 1; this.syncHash(); this.loadProducts(); });
    this.countEl = h("span", { id: "product-count", role: "status" });
    this.tbody = h("tbody");
    this.table = h("table", { id: "product-table" },
      h("caption", { class: "sr-only", text: `Products of ${this.m.name}` }),
      h("thead", {}, h("tr", {},
        ["SKU", "Name", "Category"].map((c) => h("th", { scope: "col", text: c })),
        ["Price", "Stock", "Available"].map((c) => h("th", { scope: "col", class: "num", text: c })),
        h("th", { scope: "col", text: "Status" }), h("th", { scope: "col", class: "num", text: "Version" }),
        h("th", { scope: "col" }, h("span", { class: "sr-only", text: "Actions" })))),
      this.tbody);
    this.tableStatus = h("div");
    this.pager = h("nav", { id: "product-pagination", "aria-label": "Pagination" });

    this.feedList = h("ol", { id: "change-feed", "aria-label": "Catalog changes, newest first" });
    this.feedStatus = h("p", { class: "empty", hidden: true });
    this.feedOlder = h("button", { id: "feed-older", class: "btn btn-ghost btn-sm", type: "button", text: "Load older", hidden: true });
    this.feedOlder.addEventListener("click", () => this.loadOlder());

    this.ordersBody = h("tbody");
    this.ordersStatus = h("div");

    replace(this.body,
      h("div", { class: "merchant-grid" },
        h("section", { class: "card", "aria-labelledby": "products-title" },
          h("div", { class: "card-head" }, h("h2", { id: "products-title", class: "hashed", text: "Products" })),
          h("div", { class: "filters" }, this.searchInput, this.statusFilter, this.categorySelect, this.countEl),
          h("div", { class: "table-wrap" }, this.table),
          this.tableStatus,
          this.pager),
        h("section", { class: "card", "aria-labelledby": "feed-title" },
          h("div", { class: "card-head" }, h("h2", { id: "feed-title", class: "hashed", text: "Change feed" })),
          this.feedList, this.feedStatus, this.feedOlder)),
      h("section", { id: "merchant-orders", class: "card", "aria-labelledby": "morders-title" },
        h("div", { class: "card-head" }, h("h2", { id: "morders-title", class: "hashed", text: "Orders" })),
        h("div", { class: "table-wrap" }, h("table", {},
          h("thead", {}, h("tr", {}, ["Order", "Status"].map((c) => h("th", { scope: "col", text: c })),
            h("th", { scope: "col", class: "num", text: "Total" }), ["Ship to", "Created", "Actions"].map((c) => h("th", { scope: "col", text: c })))),
          this.ordersBody)),
        this.ordersStatus),
    );
    this.outsideClick = (e) => {
      for (const menu of $$(".menu:not([hidden])", this.view)) {
        if (!menu.parentElement.contains(e.target)) this.closeMenu(menu);
      }
    };
    document.addEventListener("click", this.outsideClick);
  }

  syncHash() {
    const f = this.filters;
    const query = qs({ q: f.q, status: f.status === "all" ? "" : f.status, category: f.category, page: f.page > 1 ? f.page : "" });
    history.replaceState(null, "", `#/merchants/${encodeURIComponent(this.m.vendor_id)}${query}`);
  }

  updateFromQuery(query) {
    this.filters = { q: query.get("q") || "", status: query.get("status") || "all", category: query.get("category") || "", page: Math.max(1, Number(query.get("page")) || 1) };
    if (this.searchInput) this.searchInput.value = this.filters.q;
    for (const input of $$("input[name=product-status]", this.view)) input.checked = input.value === this.filters.status;
    if (this.categorySelect) this.categorySelect.value = this.filters.category;
    this.loadProducts();
  }

  // ------------------------------------------------------------- stats

  paintStatsSkeleton() {
    replace(this.statsEl, Array.from({ length: 7 }, () => h("div", { class: "stat-tile" }, h("div", { class: "skeleton", style: { height: "34px" } }))));
  }

  async loadStats() {
    try {
      this.stats = await get(`${this.base}/stats`);
    } catch (err) {
      if (err.status === 503 || err.status === 502) { this.showOffline(); return; }
      replace(this.statsEl, h("p", { class: "notice-box", "data-tone": "danger", text: `✕ ${err.message}` }));
      return;
    }
    if (this.destroyed) return;
    const s = this.stats;
    const c = s.catalog || {};
    const by = c.by_status || {};
    const orders = s.orders || {};
    const revenue = s.revenue || {};
    const tile = (stat, label, value, extra = {}) => h("div", { class: "stat-tile", dataset: { stat } },
      h("div", { class: "stat-label", text: label }),
      extra.copy
        ? h("button", { class: "stat-value", type: "button", title: `${extra.copy} (click to copy)`, text: value,
          onclick: async () => { (await copyText(extra.copy)) ? toast.ok("Digest copied") : toast.error("Could not copy"); } })
        : h("div", { class: "stat-value", text: value }));
    replace(this.statsEl,
      tile("catalog_version", "Catalog", `v${c.version ?? "?"}`),
      tile("digest", "Digest", digestShort(c.digest), { copy: c.digest || "" }),
      tile("active", "Active", String(by.active ?? c.active_count ?? "—")),
      tile("deprecated", "Deprecated", String(by.deprecated ?? c.deprecated_count ?? "—")),
      tile("discontinued", "Discontinued", String(by.discontinued ?? c.discontinued_count ?? "—")),
      tile("orders", "Orders", String(orders.count ?? orders.total ?? "—")),
      tile("revenue", "Revenue", money(revenue.total ?? revenue.amount, revenue.currency || this.cur)));
    const cats = c.categories || s.categories || [];
    if (this.categorySelect && this.categorySelect.options.length <= 1 && cats.length) {
      for (const cat of cats) this.categorySelect.append(h("option", { value: cat.name, text: `${cat.name} (${cat.count})` }));
      this.categorySelect.value = this.filters.category;
    }
  }

  // ------------------------------------------------------------- products

  async loadProducts() {
    const seq = ++this.loadSeq;
    const f = this.filters;
    if (!this.products.length) this.skeletonRows();
    clear(this.tableStatus);
    let page;
    try {
      page = await get(`${this.base}/products${qs({ q: f.q, status: f.status === "all" ? "" : f.status, category: f.category, page: f.page, page_size: PAGE_SIZE })}`);
    } catch (err) {
      if (seq !== this.loadSeq || this.destroyed) return;
      clear(this.tbody);
      if (err.status === 503) { this.showOffline(); return; }
      this.tableStatus.append(h("p", { class: "notice-box", "data-tone": "danger" }, `✕ ${t("merchants.loadError", { vendor: this.m.name })} `,
        h("button", { class: "btn-link", type: "button", text: t("generic.retry"), onclick: () => this.loadProducts() })));
      return;
    }
    if (seq !== this.loadSeq || this.destroyed) return;
    this.products = page.items || [];
    this.total = page.total || 0;
    const pages = Math.max(1, Math.ceil(this.total / PAGE_SIZE));
    this.countEl.textContent = t("merchants.count", { total: this.total, page: Math.min(f.page, pages), pages });
    if (!this.products.length) {
      clear(this.tbody);
      this.tableStatus.append(h("p", { class: "empty" }, f.q ? t("merchants.empty", { q: f.q }) : "No products match these filters.", " ",
        h("button", { class: "btn-link", type: "button", text: "Clear filters", onclick: () => this.clearFilters() })));
    } else {
      replace(this.tbody, this.products.map((p) => this.productRow(p)));
    }
    this.paintPager(pages);
  }

  clearFilters() {
    this.filters = { q: "", status: "all", category: "", page: 1 };
    this.searchInput.value = "";
    for (const input of $$("input[name=product-status]", this.view)) input.checked = input.value === "all";
    this.categorySelect.value = "";
    this.syncHash();
    this.loadProducts();
    this.searchInput.focus();
  }

  skeletonRows() {
    replace(this.tbody, Array.from({ length: 10 }, () => h("tr", { class: "skeleton-row" }, Array.from({ length: 9 }, () => h("td", {}, h("div", { class: "skeleton" }))))));
  }

  paintPager(pages) {
    clear(this.pager);
    const cur = Math.min(this.filters.page, pages);
    const go = (p) => { this.filters.page = p; this.syncHash(); this.loadProducts(); this.table.scrollIntoView?.({ block: "nearest" }); };
    const btn = (label, page, attrs = {}) => h("button", { class: "btn btn-ghost btn-sm", type: "button", text: label, onclick: () => go(page), ...attrs });
    this.pager.append(btn("‹ Prev", cur - 1, { disabled: cur <= 1, "aria-label": "Previous page" }));
    const shown = new Set([1, pages, cur - 1, cur, cur + 1].filter((p) => p >= 1 && p <= pages));
    let prev = 0;
    for (const p of [...shown].sort((a, b) => a - b)) {
      if (p - prev > 1) this.pager.append(h("span", { class: "page-gap", "aria-hidden": "true", text: "…" }));
      this.pager.append(btn(String(p), p, { "aria-current": p === cur ? "page" : null, "aria-label": `Page ${p}` }));
      prev = p;
    }
    this.pager.append(btn("Next ›", cur + 1, { disabled: cur >= pages, "aria-label": "Next page" }));
  }

  productRow(p) {
    const tr = h("tr", { class: "product-row", dataset: { sku: p.sku, status: p.status } });
    this.fillRow(tr, p);
    return tr;
  }

  fillRow(tr, p) {
    tr.dataset.status = p.status;
    const readOnly = p.status === "discontinued";
    replace(tr,
      h("td", { class: "mono", dataset: { col: "sku" }, text: p.sku }),
      h("td", { class: "truncate", dataset: { col: "name" }, title: p.name, text: p.name }),
      h("td", { dataset: { col: "category" }, text: p.category }),
      h("td", { class: "num", dataset: { col: "price", label: "Price" } }, readOnly ? money(p.price, p.currency || this.cur) : this.editButton(tr, p, "price")),
      h("td", { class: "num", dataset: { col: "stock", label: "Stock" } }, readOnly ? String(p.stock) : this.editButton(tr, p, "stock")),
      h("td", { class: "num", dataset: { col: "available", label: "Avail." }, text: String(p.available ?? "—") }),
      h("td", { dataset: { col: "status" } }, productStatus(p.status), p.replaced_by ? h("span", { class: "mono small muted", title: `Replaced by ${p.replaced_by}`, text: ` → ${p.replaced_by}` }) : null),
      h("td", { class: "num mono", dataset: { col: "version" }, text: `v${p.version}` }),
      h("td", { dataset: { col: "actions" } }, this.actionsMenu(p, tr)));
  }

  editButton(tr, p, field) {
    const text = field === "price" ? money(p.price, p.currency || this.cur) : String(p.stock);
    const btn = h("button", { class: "cell-edit", type: "button", dataset: { field, sku: p.sku }, "aria-label": `Edit ${field} of ${p.sku}: ${text}`, text });
    btn.addEventListener("click", () => this.editCell(tr, p, field, btn.parentElement));
    return btn;
  }

  editCell(tr, p, field, td) {
    const original = field === "price" ? String(p.price) : String(p.stock);
    const input = h("input", { class: "cell-input", type: "text", inputmode: field === "price" ? "decimal" : "numeric", value: original, "aria-label": `${field === "price" ? "Price" : "Stock"} for ${p.sku}`, "aria-describedby": `err-${field}-${p.sku}` });
    const err = h("div", { id: `err-${field}-${p.sku}`, class: "cell-error", role: "alert" });
    replace(td, input, err);
    input.focus();
    input.select();
    let done = false;
    let saving = false;
    const restore = (focus = true) => {
      done = true;
      replace(td, this.editButton(tr, p, field));
      if (focus) td.querySelector(".cell-edit")?.focus();
    };
    const fail = (message) => {
      saving = false;
      input.disabled = false;
      input.setAttribute("aria-invalid", "true");
      err.textContent = message;
      input.focus();
    };
    const save = async () => {
      if (done || saving) return;
      const value = input.value.trim();
      if (value === original) { restore(); return; }
      if (field === "price" && !PRICE_RE.test(value)) { fail("Enter a price like 12.90."); return; }
      if (field === "stock" && !/^\d{1,9}$/.test(value)) { fail("Enter a whole number, 0 or more."); return; }
      saving = true;
      input.disabled = true;
      td.append(h("span", { class: "spinner", "aria-label": "Saving", role: "status" }));
      try {
        const updated = field === "price"
          ? await patch(`${this.base}/products/${encodeURIComponent(p.sku)}`, { price: value })
          : await post(`${this.base}/products/${encodeURIComponent(p.sku)}/stock`, { set: Number(value) });
        Object.assign(p, updated);
        done = true;
        this.fillRow(tr, p);
        const cell = tr.querySelector(`td[data-col="${field}"]`);
        if (cell && !prefersReducedMotion()) { cell.classList.add("flash-ok"); setTimeout(() => cell.classList.remove("flash-ok"), 650); }
        cell?.querySelector(".cell-edit")?.focus();
        toast.ok(field === "price" ? t("merchants.priceSaved", { sku: p.sku, version: p.version }) : t("merchants.stockSaved"));
        this.afterMutation(field === "price");
      } catch (e) {
        td.querySelector(".spinner")?.remove();
        fail(e.message);
      }
    };
    input.addEventListener("keydown", (e) => {
      if (e.key === "Enter") { e.preventDefault(); save(); }
      else if (e.key === "Escape") { e.preventDefault(); e.stopPropagation(); restore(); }
    });
    input.addEventListener("blur", () => { if (!done && !saving && input.value.trim() !== original) save(); else if (!done && !saving) restore(false); });
  }

  afterMutation(catalogChanged = true) {
    this.loadStats();
    if (catalogChanged) this.pollFeed();
  }

  // ------------------------------------------------------------- row menu

  actionsMenu(p, tr) {
    const btn = h("button", { class: "btn btn-ghost row-actions", type: "button", dataset: { sku: p.sku }, "aria-haspopup": "menu", "aria-expanded": "false", "aria-label": `Actions for ${p.sku}`, text: "⋯" });
    const menu = h("ul", { class: "menu", role: "menu", "aria-label": `Actions for ${p.sku}`, hidden: true });
    const item = (action, label, fn) => {
      const b = h("button", { role: "menuitem", type: "button", tabindex: "-1", dataset: { action }, text: label });
      b.addEventListener("click", () => { this.closeMenu(menu, false); fn(); });
      return h("li", { role: "none" }, b);
    };
    if (p.status === "active") {
      menu.append(item("deprecate", "Deprecate…", () => this.openDeprecate(p, btn)), item("discontinue", "Discontinue…", () => this.openDiscontinue(p, btn)));
    } else if (p.status === "deprecated") {
      menu.append(item("reactivate", "Reactivate", () => this.reactivate(p, tr, btn)), item("discontinue", "Discontinue…", () => this.openDiscontinue(p, btn)));
    } else {
      menu.append(h("li", { role: "none", class: "menu-note", text: t("merchants.tombstone") }));
    }
    const items = () => $$('[role="menuitem"]', menu);
    const open = (focusIndex = 0) => {
      for (const other of $$(".menu:not([hidden])", this.view)) if (other !== menu) this.closeMenu(other, false);
      menu.hidden = false;
      btn.setAttribute("aria-expanded", "true");
      const list = items();
      if (list.length) list[(focusIndex + list.length) % list.length].focus();
    };
    btn.addEventListener("click", (e) => { e.stopPropagation(); menu.hidden ? open(0) : this.closeMenu(menu); });
    btn.addEventListener("keydown", (e) => {
      if (e.key === "ArrowDown" || e.key === "Enter" || e.key === " ") { e.preventDefault(); open(0); }
      else if (e.key === "ArrowUp") { e.preventDefault(); open(-1); }
    });
    menu.addEventListener("keydown", (e) => {
      const list = items();
      const i = list.indexOf(document.activeElement);
      if (e.key === "ArrowDown") { e.preventDefault(); list[(i + 1) % list.length]?.focus(); }
      else if (e.key === "ArrowUp") { e.preventDefault(); list[(i - 1 + list.length) % list.length]?.focus(); }
      else if (e.key === "Home") { e.preventDefault(); list[0]?.focus(); }
      else if (e.key === "End") { e.preventDefault(); list[list.length - 1]?.focus(); }
      else if (e.key === "Escape" || e.key === "Tab") { if (e.key === "Escape") e.preventDefault(); this.closeMenu(menu, e.key === "Escape"); }
    });
    return h("div", { class: "menu-wrap" }, btn, menu);
  }

  closeMenu(menu, focusButton = true) {
    menu.hidden = true;
    const btn = menu.parentElement.querySelector(".row-actions");
    if (btn) {
      btn.setAttribute("aria-expanded", "false");
      if (focusButton) btn.focus();
    }
  }

  // ------------------------------------------------------------- lifecycle dialogs

  combo(input, listbox, chip, excludeSku) {
    const state = { value: null, options: [], active: -1 };
    const close = () => { listbox.hidden = true; input.setAttribute("aria-expanded", "false"); input.removeAttribute("aria-activedescendant"); state.active = -1; };
    const paintChip = () => {
      clear(chip);
      chip.hidden = !state.value;
      if (state.value) {
        chip.append(h("span", { class: "chip", "data-tone": "info" }, h("span", { class: "mono", text: state.value.sku }), ` ${state.value.name || ""}`,
          h("button", { class: "chip-remove", type: "button", "aria-label": `Remove successor ${state.value.sku}`, text: "✕", onclick: () => { state.value = null; paintChip(); input.focus(); } })));
      }
    };
    const choose = (opt) => { state.value = opt; input.value = ""; close(); paintChip(); input.focus(); };
    const paintOptions = () => {
      clear(listbox);
      state.options.forEach((opt, i) => {
        const li = h("li", { id: `${listbox.id}-opt-${i}`, role: "option", dataset: { sku: opt.sku }, "aria-selected": i === state.active ? "true" : "false" },
          h("span", { class: "mono small", text: opt.sku }), h("span", { class: "opt-name", text: opt.name }), h("span", { class: "num small", text: money(opt.price, opt.currency || this.cur) }));
        li.addEventListener("mousedown", (e) => { e.preventDefault(); choose(opt); });
        listbox.append(li);
      });
      if (!state.options.length) listbox.append(h("li", { role: "option", "aria-disabled": "true", class: "muted", text: "No active products match." }));
      listbox.hidden = false;
      input.setAttribute("aria-expanded", "true");
      if (state.active >= 0) input.setAttribute("aria-activedescendant", `${listbox.id}-opt-${state.active}`);
      else input.removeAttribute("aria-activedescendant");
    };
    const lookup = debounce(async () => {
      const q = input.value.trim();
      if (!q) { close(); return; }
      try {
        const page = await get(`${this.base}/products${qs({ q, status: "active", page_size: 10 })}`);
        state.options = (page.items || []).filter((p) => p.sku !== excludeSku);
        state.active = -1;
        paintOptions();
      } catch { close(); }
    }, 250);
    input.value = "";
    input.oninput = lookup;
    input.onkeydown = (e) => {
      if (e.key === "ArrowDown" && state.options.length) { e.preventDefault(); state.active = (state.active + 1) % state.options.length; paintOptions(); }
      else if (e.key === "ArrowUp" && state.options.length) { e.preventDefault(); state.active = (state.active - 1 + state.options.length) % state.options.length; paintOptions(); }
      else if (e.key === "Enter") { if (!listbox.hidden && state.active >= 0) { e.preventDefault(); choose(state.options[state.active]); } else if (!listbox.hidden) e.preventDefault(); }
      else if (e.key === "Escape" && !listbox.hidden) { e.preventDefault(); e.stopPropagation(); close(); }
    };
    input.onblur = () => setTimeout(close, 120);
    close();
    paintChip();
    return {
      get value() { return state.value; },
      set(v) { state.value = v; paintChip(); },
    };
  }

  isoDate(offsetDays) {
    const d = new Date();
    d.setDate(d.getDate() + offsetDays);
    const pad = (n) => String(n).padStart(2, "0");
    return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
  }

  openDeprecate(p, opener, prefill = {}) {
    const dialog = $("#deprecate-dialog");
    $("#deprecate-title").textContent = t("merchants.deprecate.title", { sku: p.sku });
    $("#deprecate-product").textContent = p.name;
    const combo = this.combo($("#successor-search"), $("#successor-options"), $("#successor-chip"), p.sku);
    if (prefill.replaced_by) combo.set({ sku: prefill.replaced_by, name: "" });
    const sunset = $("#sunset-date");
    sunset.min = this.isoDate(1);
    sunset.value = prefill.sunset_at ? prefill.sunset_at.slice(0, 10) : this.isoDate(Math.max(1, this.noticeDays));
    $("#sunset-help").textContent = `Default: today + ${this.noticeDays} days notice.`;
    const note = $("#deprecate-note");
    note.value = prefill.note || "";
    const error = $("#deprecate-error");
    error.textContent = "";
    const submit = $("#deprecate-submit");
    const form = dialog.querySelector("form");
    form.onsubmit = async (e) => {
      e.preventDefault();
      error.textContent = "";
      if (sunset.value && sunset.value < sunset.min) { error.textContent = "The sunset date must be tomorrow or later."; sunset.focus(); return; }
      const restore = busy(submit, "Deprecating…");
      try {
        const body = { replaced_by: combo.value ? combo.value.sku : null, sunset_at: sunset.value ? `${sunset.value}T23:59:59.000Z` : null, reason: note.value.trim() || null };
        const updated = await post(`${this.base}/products/${encodeURIComponent(p.sku)}/deprecate`, body);
        restore();
        closeDialog(dialog);
        toast.ok(t("merchants.deprecated", { sku: p.sku, version: updated.version }));
        this.loadProducts();
        this.afterMutation();
      } catch (err) {
        restore();
        error.textContent = err.message;
      }
    };
    openDialog(dialog, { opener });
  }

  openDiscontinue(p, opener) {
    const dialog = $("#discontinue-dialog");
    $("#discontinue-title").textContent = t("merchants.discontinue.title", { sku: p.sku });
    $("#discontinue-product").textContent = p.name;
    const combo = this.combo($("#discontinue-successor-search"), $("#discontinue-successor-options"), $("#discontinue-successor-chip"), p.sku);
    const note = $("#discontinue-note");
    note.value = "";
    const ack = $("#discontinue-ack");
    ack.checked = false;
    ack.removeAttribute("aria-invalid");
    const error = $("#discontinue-error");
    error.textContent = "";
    const submit = $("#discontinue-submit");
    dialog.querySelector("form").onsubmit = async (e) => {
      e.preventDefault();
      error.textContent = "";
      if (!ack.checked) { ack.setAttribute("aria-invalid", "true"); error.textContent = "Confirm that you understand this cannot be undone."; ack.focus(); return; }
      ack.removeAttribute("aria-invalid");
      const restore = busy(submit, "Discontinuing…");
      try {
        const updated = await post(`${this.base}/products/${encodeURIComponent(p.sku)}/discontinue`, { replaced_by: combo.value ? combo.value.sku : null, reason: note.value.trim() || null });
        restore();
        closeDialog(dialog);
        toast.ok(t("merchants.discontinued", { sku: p.sku, version: updated.version }));
        this.loadProducts();
        this.afterMutation();
      } catch (err) {
        restore();
        error.textContent = err.message;
      }
    };
    openDialog(dialog, { opener });
  }

  async reactivate(p, tr, opener) {
    const before = { replaced_by: p.replaced_by, sunset_at: p.sunset_at, note: p.lifecycle_note };
    try {
      const updated = await post(`${this.base}/products/${encodeURIComponent(p.sku)}/reactivate`, {});
      Object.assign(p, updated);
      this.fillRow(tr, p);
      tr.querySelector(".row-actions")?.focus();
      toast.ok(t("merchants.reactivated", { sku: p.sku, version: updated.version }), {
        action: { label: "Undo", onClick: () => this.openDeprecate(p, tr.querySelector(".row-actions") || opener, before) },
        timeout: 8000,
      });
      this.afterMutation();
    } catch (err) {
      toast.error(err.message);
    }
  }

  // ------------------------------------------------------------- change feed

  feedItem(ev, fresh = false) {
    const type = String(ev.type || "").replace(/^product\./, "");
    const changes = ev.changes || {};
    const fmt = (field, v) => field === "price" ? money(v, this.cur) : (v === null || v === undefined ? "—" : String(typeof v === "object" ? JSON.stringify(v) : v).slice(0, 40));
    const after = (field) => { const pair = changes[field]; return Array.isArray(pair) ? pair[pair.length - 1] : pair; };
    let diffs;
    if (/(added|created)$/.test(type)) {
      // a new product: its name and price say enough
      diffs = [after("name"), after("price") !== undefined ? fmt("price", after("price")) : null].filter(Boolean).map(String);
    } else {
      const noisy = new Set(["description", "attributes", "tags", "updated_at"]);
      const fields = Object.keys(changes);
      const shown = fields.filter((f) => !noisy.has(f));
      diffs = (shown.length ? shown : fields).slice(0, 4).map((field) => {
        const pair = changes[field];
        const [a, b] = Array.isArray(pair) ? pair : [undefined, pair];
        return `${field}: ${fmt(field, a)} → ${fmt(field, b)}`;
      });
      if (fields.length > diffs.length) diffs.push(`+${fields.length - diffs.length} more`);
    }
    return h("li", { class: ["feed-event", fresh && !prefersReducedMotion() ? "new" : null], dataset: { version: ev.version, type: ev.type } },
      h("div", { class: "feed-title" }, `v${ev.version} ${type}`, h("span", { class: "muted small", title: ev.at, text: `  ${time(ev.at)}` })),
      h("div", { class: "feed-sku", text: ev.sku }),
      diffs.length ? h("div", { class: "feed-diff", text: diffs.join(" · ") }) : null,
      ev.replaced_by ? h("div", { class: "feed-diff mono", text: `→ ${ev.replaced_by}` }) : null);
  }

  paintFeed() {
    const f = this.feed;
    replace(this.feedList, f.items.map((ev) => this.feedItem(ev, ev._fresh)));
    f.items.forEach((ev) => { delete ev._fresh; });
    this.feedStatus.hidden = !(f.lost || !f.items.length);
    this.feedStatus.textContent = f.lost ? t("merchants.feed.lost") : t("merchants.feed.empty");
    this.feedOlder.hidden = f.lost || !f.items.length || (f.oldest !== null && f.oldest <= 1);
  }

  async loadFeed() {
    const version = (this.stats && this.stats.catalog && this.stats.catalog.version) || 0;
    const since = Math.max(0, version - 50);
    try {
      const feed = await get(`${this.base}/changes${qs({ since, limit: 50 })}`);
      const events = (feed.events || []).slice().reverse();
      this.feed.items = events;
      this.feed.last = feed.to_version ?? version;
      this.feed.oldest = events.length ? events[events.length - 1].version : since + 1;
      this.feed.lost = Boolean(feed.resync_required);
    } catch (err) {
      this.feedStatus.hidden = false;
      this.feedStatus.textContent = `✕ ${err.message}`;
      return;
    }
    this.paintFeed();
  }

  async pollFeed() {
    if (this.feed.last === null || this.destroyed) return;
    try {
      const feed = await get(`${this.base}/changes${qs({ since: this.feed.last, limit: 50 })}`);
      if (feed.resync_required) { this.feed.lost = true; this.paintFeed(); return; }
      const fresh = (feed.events || []).filter((e) => e.version > this.feed.last);
      if (!fresh.length) return;
      fresh.forEach((e) => { e._fresh = true; });
      this.feed.items = fresh.slice().reverse().concat(this.feed.items).slice(0, 500);
      this.feed.last = feed.to_version ?? fresh[fresh.length - 1].version;
      this.paintFeed();
      if (feed.has_more) this.pollFeed();
    } catch { /* next poll */ }
  }

  async loadOlder() {
    const oldest = this.feed.oldest ?? 1;
    const since = Math.max(0, oldest - 1 - 50);
    const limit = oldest - 1 - since;
    if (limit <= 0) { this.feedOlder.hidden = true; return; }
    const restore = busy(this.feedOlder, "Loading…");
    try {
      const feed = await get(`${this.base}/changes${qs({ since, limit })}`);
      if (feed.resync_required) this.feed.lost = true;
      const older = (feed.events || []).filter((e) => e.version < oldest).reverse();
      this.feed.items = this.feed.items.concat(older);
      this.feed.oldest = older.length ? older[older.length - 1].version : since + 1;
      if (!older.length && !feed.resync_required) this.feed.oldest = 1;
    } catch (err) {
      toast.error(err.message);
    }
    restore();
    this.paintFeed();
  }

  // ------------------------------------------------------------- orders

  async loadOrders() {
    if (this.destroyed || !this.ordersBody) return;
    if (this.ordersBody.querySelector("#tracking-number")) return; // do not repaint under an open editor
    let page;
    try {
      page = await get(`${this.base}/orders${qs({ page: 1 })}`);
    } catch (err) {
      replace(this.ordersStatus, h("p", { class: "notice-box", "data-tone": "danger", text: `✕ ${err.message}` }));
      return;
    }
    clear(this.ordersStatus);
    const items = page.items || [];
    if (!items.length) {
      clear(this.ordersBody);
      this.ordersStatus.append(h("p", { class: "empty", text: t("merchants.orders.empty") }));
      return;
    }
    replace(this.ordersBody, items.map((o) => this.orderRow(o)));
  }

  callbackLine(o) {
    let result = this.orderCallbacks.get(o.order_id);
    if (result === undefined && Array.isArray(o.callbacks) && o.callbacks.length) result = o.callbacks[o.callbacks.length - 1];
    if (result === undefined && !o.callback_url) result = null;
    if (result === undefined) return null;
    if (result === null) return h("div", { class: "callback-line muted", text: t("merchants.callback.none") });
    if (result.delivered) {
      const seq = (result.callback && result.callback.sequence) ?? result.sequence ?? "?";
      return h("div", { class: "callback-line", "data-tone": "ok", text: `✓ ${t("merchants.callback.ok", { status: result.http_status ?? "2xx", sequence: seq })}` });
    }
    return h("div", { class: "callback-line", "data-tone": "warn", text: `⚠ ${t("merchants.callback.failed", { error: result.error || "unknown error" })}` });
  }

  orderRow(o) {
    const ship = o.shipping_address || {};
    const actions = h("td", {});
    const tr = h("tr", { class: "merchant-order", dataset: { orderId: o.order_id, status: o.status } },
      h("td", { class: "mono", title: o.order_id, text: shortId(o.order_id) }),
      h("td", {}, orderStatus(o.status), o.tracking_number ? h("div", { class: "mono small muted", text: o.tracking_number }) : null),
      h("td", { class: "num", text: money(o.total, o.currency || this.cur) }),
      h("td", {}, h("div", { text: `${shortName(ship.name)}, ${ship.city || ""} ${ship.country || ""}`.trim() }), this.callbackLine(o)),
      h("td", { title: o.created_at, text: dateTime(o.created_at) }),
      actions);
    this.paintOrderActions(o, actions);
    return tr;
  }

  paintOrderActions(o, td) {
    clear(td);
    const act = (action, label, status, cls = "btn-secondary") => {
      const b = h("button", { class: `btn ${cls} btn-sm`, type: "button", dataset: { action }, text: label });
      b.addEventListener("click", () => (action === "mark-shipped" ? this.shipEditor(o, td) : this.setStatus(o, status, null, b)));
      return b;
    };
    const wrap = h("div", { class: "ship-editor" });
    if (o.status === "confirmed") wrap.append(act("mark-packed", "Mark packed", "packed"));
    if (o.status === "confirmed" || o.status === "packed") wrap.append(act("mark-shipped", "Mark shipped…", "shipped"));
    if (o.status === "shipped") wrap.append(act("mark-delivered", "Mark delivered", "delivered"));
    if (!wrap.children.length) wrap.append(h("span", { class: "muted small", text: "—" }));
    td.append(wrap);
  }

  shipEditor(o, td) {
    const existing = this.ordersBody.querySelector("#tracking-number");
    if (existing) existing.closest("td") && this.loadOrders();
    const input = h("input", { id: "tracking-number", type: "text", minlength: "4", maxlength: "40", placeholder: "Tracking number", "aria-label": `Tracking number for ${o.order_id}`, "aria-describedby": "tracking-error" });
    const err = h("span", { id: "tracking-error", class: "field-error" });
    const save = h("button", { class: "btn btn-primary btn-sm", type: "button", text: "Save" });
    const cancel = h("button", { class: "btn btn-ghost btn-sm", type: "button", text: t("generic.cancel") });
    replace(td, h("div", { class: "ship-editor" }, input, save, cancel, err));
    input.focus();
    const submit = () => {
      const value = input.value.trim();
      if (value.length < 4 || value.length > 40) { input.setAttribute("aria-invalid", "true"); err.textContent = "Enter 4–40 characters."; input.focus(); return; }
      this.setStatus(o, "shipped", value, save);
    };
    save.addEventListener("click", submit);
    input.addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); submit(); } else if (e.key === "Escape") { e.preventDefault(); this.paintOrderActions(o, td); } });
    cancel.addEventListener("click", () => this.paintOrderActions(o, td));
  }

  async setStatus(o, status, tracking, button) {
    const restore = busy(button, "Saving…");
    try {
      const out = await post(`${this.base}/orders/${encodeURIComponent(o.order_id)}/status`, { status, tracking_number: tracking, note: null });
      this.orderCallbacks.set(o.order_id, out.callback ?? null);
      toast.ok(`Order ${shortId(o.order_id)} is ${status}`);
      const tr = button.closest("tr");
      const fresh = { ...o, ...(out.order || {}), callbacks: o.callbacks };
      if (tr) tr.replaceWith(this.orderRow(fresh));
      this.loadStats();
    } catch (err) {
      restore();
      toast.error(err.message);
    }
  }

  // ------------------------------------------------------------- seasonal refresh

  async openRefresh() {
    const region = this.refreshRegion;
    const vendor = this.m.name;
    region.hidden = false;
    replace(region, h("p", { class: "muted" }, h("span", { class: "spinner", "aria-hidden": "true" }), " Checking what the refresh would change…"));
    region.focus();
    this.refreshBtn.disabled = true;
    let title = t("merchants.refresh.titleFallback", { vendor });
    let text = t("merchants.refresh.fallback");
    try {
      const dry = await post(`${this.base}/scenarios/seasonal-refresh`, { dry_run: true });
      if (dry && dry.counts) {
        title = t("merchants.refresh.title", { name: dry.name || "seasonal refresh", vendor });
        text = t("merchants.refresh.body", dry.counts);
      }
    } catch (err) {
      if (!(err instanceof ApiError) || err.status >= 500) {
        replace(region, h("p", { class: "notice-box", "data-tone": "danger", text: `✕ ${err.message}` }),
          h("div", { class: "panel-actions" }, h("button", { id: "refresh-cancel", class: "btn btn-secondary", type: "button", text: t("generic.cancel"), onclick: () => this.closeRefresh() })));
        return;
      }
    }
    const errorEl = h("p", { class: "form-error", role: "alert" });
    const cancel = h("button", { id: "refresh-cancel", class: "btn btn-secondary", type: "button", text: t("generic.cancel") });
    const apply = h("button", { id: "refresh-apply", class: "btn btn-primary", type: "button", text: t("merchants.refresh.apply") });
    replace(region, h("h2", { text: title }), h("p", { text }), errorEl, h("div", { class: "panel-actions" }, cancel, apply));
    region.focus();
    cancel.addEventListener("click", () => this.closeRefresh());
    apply.addEventListener("click", async () => {
      errorEl.textContent = "";
      const restore = busy(apply, t("merchants.refresh.applying"));
      cancel.disabled = true;
      try {
        const out = await post(`${this.base}/scenarios/seasonal-refresh`, { dry_run: false });
        const before = (out.catalog_before || {}).version ?? (this.stats && this.stats.catalog.version);
        const after = (out.catalog || {}).version ?? "?";
        toast.ok(t("merchants.refresh.done", { old: before, new: after }));
        this.closeRefresh();
        await this.loadStats();
        this.loadProducts();
        this.pollFeed();
      } catch (err) {
        restore();
        cancel.disabled = false;
        errorEl.textContent = err.message;
      }
    });
  }

  closeRefresh() {
    this.refreshRegion.hidden = true;
    clear(this.refreshRegion);
    this.refreshBtn.disabled = false;
    this.refreshBtn.focus();
  }
}

function shortName(name) {
  if (!name) return "—";
  const parts = String(name).trim().split(/\s+/);
  return parts.length > 1 ? `${parts[0]} ${parts[parts.length - 1][0]}.` : parts[0];
}
