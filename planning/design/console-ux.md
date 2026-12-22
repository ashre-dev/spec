# ASHRE Console — UX and API specification (v0.2)

Owner: Design · Consumers: Dev · Console (M6), Dev · Buyer (M5 integration) · Status: ready for wave 2
Normative protocol: `spec/ashre-v0.2.md` · Agent events: `ashre/buyer/events.py` (this document adopts its
envelope exactly) · Order book: `ashre/buyer/orders.py` (`OrderRecord.public_dict()` is the order shape).

The console is the web GUI at `http://localhost:8000` (`ashre.console`). A person shops, approves and
tracks orders; merchants run their catalog; an operator watches the registry. Behind every Shop click
the **buyer agent** talks to the registry, the vendor agents and the PSP over the ASHRE protocol, and
the console shows that agent-to-agent conversation live.

Keywords MUST/SHOULD/MAY are used as in RFC 2119 for things the console developer must implement.

---

## 0. Build constraints

- **No build step.** Plain HTML, CSS and ES modules served by FastAPI from `ashre/console/static/`.
  No bundler, no framework, no npm, no CDN, no web fonts fetched at runtime (the dev stack must work
  offline). Recommended layout:

  ```
  static/index.html            app shell (header, tabs, <main id="view">, dialogs, toasts)
  static/app.css               tokens + components + screens (one file)
  static/js/main.js            router, theme, bootstrap (GET /api/config)
  static/js/api.js             fetch wrapper, error envelope, SSE helper
  static/js/format.js          money, time, relative time, countdown, redaction helpers
  static/js/views/shop.js      Shop (form, timeline, approval, receipt)
  static/js/views/orders.js    Orders (list, detail, reorder)
  static/js/views/merchants.js Merchants (stats, table, dialogs, feed, orders)
  static/js/views/registry.js  Registry (vendor cards)
  static/js/ui/*.js            small components: dialog, toast, badge, chip, table, json-viewer
  ```
- Render with `document.createElement` / `textContent`. **Never** insert vendor-controlled strings
  with `innerHTML` (product names, descriptions, notices, error messages, raw JSON). The JSON viewer
  builds text nodes.
- Every interactive element listed in this document carries the **exact id or data-attribute**
  given here. Tests and the M9 screenshot run (S9) select on them.
- All money arrives as two-decimal strings; format with `Intl.NumberFormat("en-IE", {style:
  "currency", currency})` from the string (parse with `Number` only for display, never for maths).
  All times arrive as UTC `Z`; show local time with the UTC value in `title`.

## 1. Principles

1. **Show the protocol, not a toy.** Each step names the real actor, tool and HTTP status. A 402 is
   visible as a 402.
2. **Money never moves silently.** The query budget is approved before the session starts; each
   purchase needs a click on an Approve button that states the exact amount and vendor.
3. **Trust is explicit.** "Verified vendor" (registry) and "Signature verified" (quote / receipt) are
   separate, labelled indicators with icon **and** text. A failed check is red with the reason.
4. **Secrets stay hidden.** Access tokens and order tokens are never shown in full anywhere (Section
   12.1). The wire inspector shows redacted values.
5. **Dense but calm.** An app, not a landing page: 14 px base, tables and lanes, monospace for ids,
   amounts right-aligned with tabular numerals.

## 2. Information architecture and routing

Four top-level tabs. Hash routing (`location.hash`), no server routes besides `/` and `/api/*`.

| Route | Screen | Notes |
|---|---|---|
| `#/shop` | Shop — new session form; if a session is running, a "Resume session" link to it. | Default route. |
| `#/shop/{session_id}` | Shop — live session (timeline → approval → receipt). | Deep-linkable; reloading resumes the SSE stream from `Last-Event-ID`. |
| `#/orders` | Orders — list. | |
| `#/orders/{order_id}` | Orders — detail (status timeline, receipt, refresh, reorder). | |
| `#/merchants` | Redirects to `#/merchants/{first vendor_id}`. | |
| `#/merchants/{vendor_id}?q=&status=&page=` | Merchants — back-office for one vendor. | Filter state lives in the hash query, so it survives reload. |
| `#/registry` | Registry — vendor cards. | |
| anything else | "Page not found" panel with a link to `#/shop`. | |

The tab bar highlights the tab whose route prefix matches. Changing route moves focus to the
screen's `<h1>` (`tabindex="-1"`) and updates `document.title` to `"<Screen> · ASHRE Console"`.

## 3. Global shell

```
┌────────────────────────────────────────────────────────────────────────────────────────┐
│ ASHRE console     [ Shop ][ Orders ][ Merchants ][ Registry ]        ● Stack OK   [☾]  │
├────────────────────────────────────────────────────────────────────────────────────────┤
│ ⚠ Registry unreachable — discovery will fail. Retrying in 10 s.        (banner, opt.)   │
├────────────────────────────────────────────────────────────────────────────────────────┤
│ <main id="view"> … screen … </main>                                                    │
└────────────────────────────────────────────────────────────────────────────────────────┘
                                                        ┌──────────────────────────────┐
                                                        │ ✓ Price saved (v4)        ✕  │ toasts
                                                        └──────────────────────────────┘
```

| Element | id / attribute | Behaviour |
|---|---|---|
| Header | `#app-header` | Sticky. Logo text "ASHRE" (accent) + " console" (text-mid), monospace. |
| Tab bar | `#tabs` (`role="tablist"`) | Tabs are `<a role="tab">` with `id="tab-shop"`, `tab-orders`, `tab-merchants`, `tab-registry`, `href="#/shop"` etc., `aria-selected`. Left/Right arrow keys move between tabs; Enter follows. |
| Stack status | `#stack-status` | From `GET /api/config` + `GET /api/registry/vendors` every 30 s: "Stack OK" (ok dot), "Registry unreachable" (danger dot), "Checking…" (muted). |
| Theme toggle | `#theme-toggle` | Cycles light/dark; stores `ashre-console-theme` in `localStorage` (try/catch); default follows `prefers-color-scheme`. Sets `data-theme` on `<html>`. `aria-label` "Switch to light theme"/"Switch to dark theme". |
| Banner | `#global-banner` | Hidden unless a global problem exists. `role="status"`. |
| Main | `#view` | Each screen renders into it. |
| Toasts | `#toasts` (`aria-live="polite"`) | Max 3, newest on top, auto-dismiss after 5 s (errors stay until closed). Each `.toast[data-kind="ok|error|info"]`. |

## 4. Shop

### 4.1 Start a session (`#/shop`)

```
# Shop
> Ask an agent to find it. It pays for catalog access within your budget, compares verified
  vendors and asks you before it buys anything.

┌─ What do you need? ───────────────────────────────────────────────────────────────────┐
│ ┌───────────────────────────────────────────────────────────────────────────────────┐ │
│ │ waterproof jacket under 200 EUR, size M                                           │ │
│ └───────────────────────────────────────────────────────────────────────────────────┘ │
│ Try: [waterproof jacket under €200] [USB-C power bank 20000mAh] [100 × 10k ohm resistor]│
│                                                                                       │
│ Ship to            Query budget (paid catalog access)                                  │
│ [ Finland (FI) ▾]  [ € 0.50 ]  Each vendor charges a small fee to search its catalog.  │
│                    The agent never spends more than this without asking.               │
│                                                                                       │
│ [x] I approve spending up to €0.50 on catalog access for this search.                 │
│                                                                  [ Start shopping → ] │
└───────────────────────────────────────────────────────────────────────────────────────┘
```

| Element | id / attribute | Rules |
|---|---|---|
| Form | `#shop-form` | `novalidate`; validates on submit. |
| Intent | `#intent` (`<textarea>`, 2 rows, max 300 chars) | Required, trimmed, ≥ 3 chars. Label "What do you need?". |
| Example chips | `.intent-example[data-example]` | Click fills `#intent` with the chip text and focuses it. |
| Ship to | `#ships-to` (`<select>`) | Options from `config.countries` (`"Finland (FI)"`), default `config.defaults.ships_to`. |
| Budget | `#query-budget` (`<input inputmode="decimal">`) | Default `config.defaults.query_budget`; must match `^\d{1,3}(\.\d{1,2})?$` and lie within `config.budget_limits`. Shown with currency prefix. |
| Budget approval | `#budget-approve` (checkbox) | Required. Label text updates live: "I approve spending up to €{budget} on catalog access for this search." |
| Submit | `#start-session` | Disabled while submitting; label "Start shopping". |
| Field errors | `#intent-error`, `#query-budget-error`, `#budget-approve-error` | `aria-describedby` from the field; text from Section 13. |
| Resume link | `#resume-session` | Shown when the console has a non-terminal session in `sessionStorage` (`ashre-console-session`): "Resume your running session →". |

**States.** *Idle* as drawn. *Submitting*: button shows spinner + "Starting…", fields `disabled`.
*Error*: `400 invalid_request` maps `details.fields.<name>` to the field errors; other errors show an
error toast with the message. *Success*: `201` → navigate to `#/shop/{session_id}`.

### 4.2 Live session (`#/shop/{session_id}`)

```
# Shop › ses_9a3f…c2   "waterproof jacket under 200 EUR, size M" → FI
[ ● Searching ]  Budget €0.10 of €0.50 used   ·  2 vendors  ·  started 14:02:11     [Wire inspector (38)]
──────────────────────────────────────────────────────────────────────────────────────────────────
 SHOPPER        BUYER AGENT          REGISTRY          KESTREL OUTDOOR ✓   VOLTLINE ✓        PSP
 ──────         ───────────          ────────          ─────────────────   ──────────        ───
 ▣ Asked for
   "waterproof
   jacket…"
                ▣ Parsed intent
                  jacket · ≤€200 · M
                ▣ Discover ──────────▶ ▣ 2 verified vendors
                ▣ Connect ─────────────────────────────▶ ▣ initialize · catalog v121
                                                         ▣ 402 Payment Required  [402]
                                                           €0.05 to acct_kestrel ✓ matches registry
                ▣ Pay access €0.05 ─────────────────────────────────────────────────────────▶ ▣ succeeded
                                                         ▣ Access granted (at_…9fQx, 60 min)
                                                         ▣ 3 results ▸
                ▣ Quote ──────────────────────────────▶ ▣ Quote €155.90 · signed
                ▣ Signature verified ✓ (kestrel-outdoor#3fa9…)
                                                                            ▣ Skipped: no results
──────────────────────────────────────────────────────────────────────────────────────────────────
```

Layout: a CSS grid with one column per **lane**. Lanes, in order: `shopper`, `buyer-agent`,
`registry`, one lane per vendor in discovery order, `psp`. Vendor lanes appear when the vendor first
occurs in an event (`registry.discovered` lists them). Each event is one row (`grid-row` = order of
arrival); its card sits in the column of its `actor`. Arrows are drawn with a CSS border between the
actor column and the target column when the event has a target (see 10.4); no canvas or SVG needed.

| Element | id / attribute | Rules |
|---|---|---|
| Session header | `#session-header` | Shows id (`ses_9a3f…c2`, full in `title`), intent in quotes, `→ {ships_to}`. |
| State pill | `#session-state[data-state]` | Text from 13.2 ("Discovering", "Paying for access", …). Colours: info for running states, warning for `awaiting_approval`, ok for `completed`, danger for `failed`, muted for `cancelled`. |
| Budget meter | `#budget-meter` | "Budget €{spent} of €{limit} used"; a 4 px bar; turns warning at ≥ 80 %. `aria-valuenow`. |
| Cancel | `#cancel-session` | Visible in non-terminal states before `purchasing`. Inline confirm (no `confirm()`): the button turns into "Cancel this session? [Keep going] [Cancel session]" (`#cancel-confirm`). Calls decision `{approve: false}` (or `DELETE` is not used). |
| Wire toggle | `#wire-toggle` | "Wire inspector ({n})", opens the drawer (4.2.3). `aria-expanded`, `aria-controls="wire-drawer"`. |
| Timeline | `#timeline` (`role="list"`, `aria-live="polite"`, `aria-relevant="additions"`) | Grid container. |
| Lane header | `.lane-header[data-lane="{actor}"]` | `shopper` → "Shopper", `buyer-agent` → "Buyer agent", `registry` → "Registry", `psp` → "PSP", vendor → vendor name + verified badge. Sticky at the top of the timeline. |
| Event card | `.event-card[data-event-type][data-event-seq][data-lane]` (`role="listitem"`) | See 4.2.1. |
| Phone list | same cards, single column | Below 720 px (Section 11). |

#### 4.2.1 Event card

```
┌ KESTREL OUTDOOR · 14:02:13 ──────────────── [402] ┐
│ Kestrel Outdoor Co. asks €0.05 for catalog access. │
│ ✓ matches the registry manifest                    │
│ ▸ Show wire (2)                                    │
└────────────────────────────────────────────────────┘
  expanded:
│ ▾ Hide wire (2)                                    │
│ ┌ POST http://localhost:8201/mcp · tools/call search_products · 12.4 ms ── [402] ┐  │
│ │ Request                     │ Response                                         │  │
│ │ {"jsonrpc":"2.0","id":4,…}  │ {"jsonrpc":"2.0","id":4,"error":{"code":-32040,…}│  │
│ │                [Copy]       │                                        [Copy]    │  │
│ └────────────────────────────────────────────────────────────────────────────────┘  │
```

- Header: actor label (small caps, mono) · local time (`title` = `ts`) · HTTP status chip of the
  last attached wire exchange, if any.
- Body: `summary` (plain text), then a type-specific detail line (13.3).
- Wire: `wire` events are not cards by default. Each `wire` event attaches to the **next non-wire
  event whose `actor` equals the wire event's `actor`**; if the semantic event carries
  `data.wire_seqs: [int]` the console uses that list instead. Unattached wire events appear only in
  the drawer.
- The expander is a `<button class="wire-expander" aria-expanded="false" aria-controls="…">`
  labelled "Show wire ({n})" / "Hide wire ({n})". Each exchange renders `.wire-exchange[data-seq]`
  with method, endpoint, tool, `elapsed_ms`, a status chip, and two read-only JSON panes
  (`.json-pane[data-part="request|response"]`, pretty-printed, monospace, max-height 320 px, scroll)
  with a `Copy` button (`[data-action="copy"]`, copies the redacted JSON).
- Card kinds (left border colour): default border; `vendor.skipped`, `quote.rejected`,
  `session.failed` → danger; `vendor.payment_required`, `approval.required` → warning;
  `quote.verified`, `receipt.verified` (verified), `session.completed` → ok.

**HTTP status chip** `.http-chip[data-http-status]`: text "200", "402 Payment Required", "404",
"500", or "no response" (`data-http-status="none"`). Colours: 2xx ok, 402 warning, other 4xx danger,
5xx danger, none muted. Always text + colour.

#### 4.2.2 States of the live session view

| State | What shows |
|---|---|
| Loading (no events yet) | Lane headers for Shopper and Buyer agent; skeleton row; "Connecting to the agent…". |
| Running | Cards stream in; newest scrolls into view only if the user is already at the bottom (do not steal scroll). |
| Stream dropped (non-terminal) | Inline notice above the timeline `#stream-status`: "Live updates paused. Reconnecting…"; reconnect with backoff 1 s, 2 s, 5 s, 10 s using `Last-Event-ID`. |
| Unknown session (404) | Panel "This session does not exist or has expired." + link "Start a new search". |
| awaiting_approval | Approval panel (4.3) appears **above** the timeline and receives focus. |
| purchasing | Approval panel collapses to a summary line "Buying {item} from {vendor} for €{total}…"; timeline continues. |
| completed | Receipt panel (4.4) above the timeline. |
| failed | `#session-error` panel: "The agent could not finish." + `data.error.message` + "Start a new search" button (`#restart-session`, prefills the same intent). |
| cancelled | `#session-cancelled` panel: "Session cancelled. Nothing was bought." + spend line "Spent on catalog access: €0.05" + "Start a new search". |

#### 4.2.3 Wire inspector drawer

Right-hand drawer (`#wire-drawer`, `role="dialog"`, `aria-modal="false"`, width 560 px; full-screen
sheet on phones). Lists **every** `wire` event of the session in order, newest last:
`.wire-row[data-seq][data-actor][data-http-status]` showing time, actor, `METHOD tool`, status chip,
elapsed. Selecting a row expands the same request/response panes as the card. Filters at the top:
actor select (`#wire-filter-actor`) and "Only errors and 402" toggle (`#wire-filter-errors`). Esc or
`#wire-close` closes and returns focus to `#wire-toggle`. Empty state: "No wire traffic yet."

Redaction: the console server applies `ashre.mcp.client.redact` (masks `access_token`,
`order_token`) **and** masks `payment_reference` values to `pi_…3f2a` before events leave the server.
The GUI never receives an `Authorization` header value.

### 4.3 Approval panel

Appears on `approval.required` (state `awaiting_approval`). Focus moves to its heading.

```
## Choose an offer                                              Offers valid for 14:21
The agent found 2 verified offers. Nothing is bought until you approve one.

┌─ Kestrel Outdoor Co.  ✓ Verified vendor ────── Best match ┐ ┌─ Voltline Components ✓ Verified vendor ┐
│ Revonvolt 20000 USB-C PD Power Bank (Black)               │ │ Voltline 20000 mAh USB-C PD power bank │
│ KST-PB-RV20K-BLK                                          │ │ 45 W · VLT-PB-20000-PD45               │
│                                                           │ │ ⚠ Deprecated — replaced by …-G2,       │
│ Qty            1                                          │ │   sold until 14 Feb 2027               │
│ Unit price     €59.00                                     │ │ Qty            1                       │
│ Discount       −€0.00                                     │ │ Unit price     €44.90                  │
│ Shipping       €6.90                                      │ │ Discount       −€0.00                  │
│ ───────────────────────                                   │ │ Shipping       €4.90                   │
│ Total          €65.90                                     │ │ ───────────────────────                │
│                                                           │ │ Total          €49.80                  │
│ ✓ Signature verified  kestrel-outdoor#3fa9…               │ │ ✓ Signature verified voltline…#81c0…   │
│ ⏱ Quote expires in 14:21                                  │ │ ⏱ Quote expires in 14:19               │
│ Why: matches "20000mah", "usb-c"; in stock; within budget │ │ Why: cheapest; matches "20000mah"      │
│ [ Approve and pay €65.90 ]                                │ │ [ Approve and pay €49.80 ]             │
└───────────────────────────────────────────────────────────┘ └────────────────────────────────────────┘
                                                                  [ Decline all offers ]
```

| Element | id / attribute | Rules |
|---|---|---|
| Panel | `#approval-panel` (`<section aria-labelledby="approval-title">`) | Heading `#approval-title` "Choose an offer". |
| Global countdown | `#approval-expiry` | Earliest `expires_at` among offers: "Offers valid for mm:ss". |
| Offer card | `.offer-card[data-offer-id][data-vendor-id]` | Side by side (CSS grid `repeat(auto-fit, minmax(300px, 1fr))`), ordered by `rank`. The recommended one has badge "Best match" (`.badge[data-badge="recommended"]`). |
| Vendor badge | `.badge[data-badge="verified-vendor"]` / `[data-badge="unverified-vendor"]` | "✓ Verified vendor" (ok) / "Not verified" (danger). Unverified offers are never approvable (the agent should not produce them; if it does, the Approve button is absent and the card says "Cannot buy from an unverified vendor"). |
| Lines | `.offer-line[data-sku]` | Name, SKU (mono), qty, unit price, line discount; deprecated lines show `.notice[data-status="deprecated"]` with `notice`, `replaced_by`, formatted `sunset_at`. Multi-line offers list each line, then Subtotal. |
| Amounts | `.amount[data-field="unit_price|discount|shipping|subtotal|total"]` | Right-aligned, tabular numerals; discount shown as "−€x.xx". |
| Signature | `.sig-status[data-verified="true|false"]` | "✓ Signature verified" + kid fingerprint (owner#first 4 hex…) with full kid in `title`; or "✕ Signature not verified — {reason}" (danger) and **no** Approve button. |
| Countdown | `.quote-countdown[data-expires-at]` | "Quote expires in mm:ss", updates every second; < 60 s → warning colour and text "Expires in 0:42 — approve soon"; at 0 → "Expired", card dimmed, Approve disabled, text "The agent will fetch a fresh quote." |
| Reasons | `.offer-why` | `score.reasons` joined with "; ", prefixed "Why:". |
| Substitutions (reorder) | `.substitution[data-sku]` | See 5.3. |
| Approve | `button[data-action="approve"][data-offer-id]` | Label "Approve and pay €{total}". Primary style. Click → disables all Approve buttons, shows spinner in the clicked one, calls `POST /decision {approve: true, offer_id}`. |
| Decline | `#decline-offers` | Ghost button "Decline all offers". Inline confirm: "Decline every offer and end the session? [Keep offers] [Decline]" (`#decline-confirm`). |
| Empty | `#approval-empty` | When `offers` is empty: "No vendor had a matching item within your limits." + "Start a new search". (The agent normally fails/cancels instead; this is a guard.) |

**Decision outcomes.** `200` → state becomes `purchasing` (or `cancelled` for decline); the panel
collapses as in 4.2.2. `409 quote_expired` → toast "That offer expired. The agent is fetching a fresh
quote…", re-enable the panel when the next `approval.required` arrives (replace offers). `409
conflict` (not awaiting approval) → toast "This session is no longer waiting for approval." and
refresh `GET /api/sessions/{id}`. Network error → toast "Could not reach the console. Your approval
was not sent." and re-enable buttons.

Keyboard: offers are a list of cards; Tab moves Approve → next card's Approve → Decline. No
auto-approve, no Enter-anywhere shortcut.

### 4.4 Receipt panel

Appears on `session.completed` (order placed and receipt checked).

```
## Order placed ✓
Kestrel Outdoor Co. · ord_51c2…9e · 22 Dec 2026 14:03
┌──────────────────────────────────────────────────────────────┐
│ Revonvolt 20000 USB-C PD Power Bank (Black)   1 × €59.00     │
│ Shipping                                           €6.90     │
│ Total paid                                        €65.90     │
│ Payment  card · pi_…3f2a · succeeded                         │
│ ✓ Receipt signature verified  rcpt_8d…  kestrel-outdoor#3fa9…│
│ Order token  Zq3…9fQx (kept by the console, never shown)     │
└──────────────────────────────────────────────────────────────┘
[ View order ]   [ Start a new search ]
Spent on catalog access: €0.10 of €0.50
```

| Element | id / attribute | Rules |
|---|---|---|
| Panel | `#receipt-panel` | Heading "Order placed ✓". For `pending_payment`: heading "Order placed — payment pending", line "Bank transfer is processing. The receipt arrives when the payment settles." |
| Receipt status | `#receipt-verified[data-verified]` | "✓ Receipt signature verified" or "✕ Receipt signature NOT verified — {reason}. Do not rely on this receipt." (danger, persists on the order). |
| Order token | `#order-token-hint` | Shows `order_token_hint` only. |
| View order | `#view-order` | → `#/orders/{order_id}`. |
| New search | `#new-search` | → `#/shop`. |

## 5. Orders

### 5.1 List (`#/orders`)

```
# Orders                                                             [ ⟳ Refresh all ]
[ All ][ Active ][ Delivered ][ Cancelled ]

 Order          Vendor                 Items                      Total     Status      Placed
 ord_51c2…9e    Kestrel Outdoor Co.    Revonvolt 20000 USB-C…     €65.90    ● Shipped   14:03
 ord_0aa7…41    Voltline Components    Resistor 10kΩ … × 100      €27.29    ● Confirmed 13:40
```

| Element | id / attribute | Rules |
|---|---|---|
| Table | `#orders-table` | Rows `tr.order-row[data-order-id][data-status]`, whole row clickable (link in the first cell). |
| Filter | `#orders-filter` (segmented, radio buttons `[data-filter="all|active|delivered|cancelled"]`) | Active = `pending_payment`, `confirmed`, `packed`, `shipped`. |
| Refresh all | `#orders-refresh-all` | Calls `POST /api/orders/{id}/refresh` for each active order, sequentially, max 10. |
| Status badge | `.order-status[data-status]` | Colours: pending_payment warning, confirmed info, packed info, shipped info, delivered ok, cancelled muted. |
| Receipt warning | `.receipt-warning` | ✕ icon in the Status cell when `receipt_verified` is false for a confirmed order. |

Polling: while the tab is visible, `GET /api/orders` every 10 s (vendor callbacks update the order
book server-side). States: *loading* skeleton rows; *empty* "No orders yet. Start in Shop — orders
you approve appear here." with link; *error* inline "Could not load orders. [Retry]".

### 5.2 Detail (`#/orders/{order_id}`)

```
# Order ord_51c2…9e                                   [ ⟳ Refresh status ]  [ ↻ Reorder ]
Kestrel Outdoor Co. ✓ · placed 22 Dec 2026 14:03 · Order token Zq3…9fQx

Status
 ● Confirmed      14:03:05  checkout   ✓ signed receipt
 ● Packed         15:10:42  callback   ✓ signature · seq 2
 ● Shipped        16:02:10  callback   ✓ signature · seq 3   Tracking JJFI6012345678
 ○ Replayed "packed" ignored  16:05:00  callback  ✕ replayed or out of order: sequence 2 <= last applied 3

Items                                  Qty   Unit      Total
Revonvolt 20000 USB-C PD Power Bank     1    €59.00    €59.00
Shipping                                                €6.90
Total                                                  €65.90

Receipt  rcpt_8d…  ✓ signature verified (kestrel-outdoor#3fa9…)   [ Show raw receipt ]
Ship to  Aino Virtanen, Hämeenkatu 1, 33100 Tampere, FI
```

| Element | id / attribute | Rules |
|---|---|---|
| Refresh | `#order-refresh` | `POST /api/orders/{id}/refresh`; spinner; toast "Status updated: Shipped" or "No change". Errors: 503 → "The vendor could not be reached. Try again later." |
| Reorder | `#order-reorder` | See 5.3. |
| Status timeline | `#order-timeline` | `li.status-entry[data-status][data-source="checkout|poll|callback"][data-applied]` from `history`. Not-applied entries are muted with their `reason`. |
| Items | `#order-items` | From `order.lines`. |
| Receipt | `#order-receipt[data-verified]` | Verified state + `Show raw receipt` (`#receipt-raw-toggle`) opening a JSON pane. |
| Token hint | `#order-token-hint` | `order_token_hint` only. |

States: *loading*, *not found* ("We have no order with id …"), *error* with Retry.

### 5.3 Reorder with substitutions

`#order-reorder` → `POST /api/orders/{id}/reorder`. The response contains the new session and the
substitution plan. The console shows the plan in a dialog **before** navigating:

```
┌ Reorder from Kestrel Outdoor Co. ───────────────────────────────────────────┐
│ Some items have changed since you bought them.                              │
│                                                                             │
│ Fjell 2.5L Rain Jacket (Black, M)      → Fjell 2.5L Rain Jacket 2027 (Black, M)
│ €149.00                                  €159.00                            │
│ ⓘ Kestrel says: "Replaced by the 2027 Fjell (lighter, recycled fabric).    │
│   Sold until stock runs out."                                               │
│                                                                             │
│ Lepo Self-Inflating Mat (Regular)      ✕ Discontinued, no direct successor  │
│   Pick an alternative:  ( ) Lepo Insulated Air Mat (Regular) €129.00        │
│                         ( ) Skip this item                                  │
│                                                                             │
│ The agent will get fresh signed quotes. You approve before anything is paid.│
│                                    [ Cancel ]  [ Continue to quotes → ]     │
└─────────────────────────────────────────────────────────────────────────────┘
```

| Element | id / attribute | Rules |
|---|---|---|
| Dialog | `#reorder-dialog` (`<dialog>`) | Opens with focus on the title. |
| Row | `.substitution[data-sku][data-kind="same|successor|alternatives|unavailable"]` | `same`: "Unchanged" + price; `successor`: old → new name and price, vendor notice in a quote block (`.vendor-notice`), sunset date if any; `alternatives`: radio group `name="alt-{sku}"` with each alternative (`[data-alt-sku]`) plus "Skip this item"; `unavailable`: "Not available any more" and the line is skipped. |
| Continue | `#reorder-continue` | Disabled until every `alternatives` row has a choice. Sends the choices (5.3 API) then navigates to `#/shop/{session_id}`. |
| Cancel | `#reorder-cancel` | Calls decision `{approve: false}` on the new session, closes. |

If every line is `same`, skip the dialog and go straight to the session. The approval panel of the
reorder session repeats the substitution notices on the affected offer lines.

## 6. Merchants (back-office)

### 6.1 Layout (`#/merchants/{vendor_id}`)

```
# Merchants   Vendor [ Voltline Components ▾ ]                        [ Run seasonal refresh ]
┌ Catalog v742 ┐┌ Digest      ┐┌ Active ┐┌ Deprecated ┐┌ Discontinued ┐┌ Orders ┐┌ Revenue   ┐
│ 742          ││ 5d0d4ccc65… ││ 566    ││ 30         ││ 10           ││ 12     ││ €1,234.50 │
└──────────────┘└─────────────┘└────────┘└────────────┘└──────────────┘└────────┘└───────────┘
┌ Products ───────────────────────────────────────────────────┐┌ Change feed ─────────────┐
│ [ Search SKU, name, tag…        ] [All|Active|Depr.|Disc.] ││ v742 price_changed        │
│ [Category ▾]                         606 products · p 1/13  ││   VLT-RES-025W-10K-P10    │
│ SKU                  Name            Price   Stock Status ⋯ ││   €0.35 → €0.38   14:10   │
│ VLT-PB-20000-PD45    Voltline 20…  [44.90] [ 268] ● Active ⋯││ v741 deprecated           │
│ VLT-RES-025W-10K-P10 Resistor 10k… [ 0.35] [4425] ● Active ⋯││   VLT-PB-20000-PD45 →    │
│ …                                                           ││   VLT-PB-20000-PD45-G2   │
│               [‹ Prev]  1 2 3 … 13  [Next ›]                ││ [Load older]              │
└─────────────────────────────────────────────────────────────┘└───────────────────────────┘
┌ Orders ─────────────────────────────────────────────────────────────────────────────────┐
│ ord_51c2…9e  confirmed  €65.90  Aino V., Tampere FI   [Mark packed] [Mark shipped…]      │
└──────────────────────────────────────────────────────────────────────────────────────────┘
```

| Element | id / attribute | Rules |
|---|---|---|
| Vendor switcher | `#merchant-switcher` (`<select>`) | From `GET /api/merchants`; changing it navigates to `#/merchants/{vendor_id}` (keeps no filters). Unavailable merchants are listed as disabled "(offline)". |
| Stat tiles | `#merchant-stats` with `.stat-tile[data-stat="catalog_version|digest|active|deprecated|discontinued|orders|revenue"]` | From `GET …/stats`. Digest shows first 10 hex after `sha256:` + "…", full value in `title`, click copies. Refresh after every mutation. |
| Seasonal refresh | `#run-seasonal-refresh` | 6.6. |

### 6.2 Product table

| Element | id / attribute | Rules |
|---|---|---|
| Search | `#product-search` (`type="search"`) | Debounced 250 ms → `q`. Placeholder "Search SKU, name, tag…". |
| Status filter | `#product-status-filter` (segmented radios `[data-status="all|active|deprecated|discontinued"]`) | → `status` (omit for all). |
| Category | `#product-category` (`<select>`) | Options from profile categories in stats (`catalog` counts) or the first page's categories; "All categories". |
| Count | `#product-count` | "{total} products · page {p}/{pages}". |
| Table | `#product-table` | Columns: SKU (mono), Name (truncate with `title`), Category, Price (editable), Stock (editable), Available, Status, Version, Actions. `tr.product-row[data-sku][data-status]`. Sorted by SKU (server order). |
| Pagination | `#product-pagination` | Prev/Next + page numbers with ellipsis; `page_size` 50. `aria-label="Pagination"`; current page `aria-current="page"`. |
| Row actions | `button.row-actions[data-sku]` (⋯ menu) | Menu items by status: active → Deprecate…, Discontinue…; deprecated → Reactivate, Discontinue…; discontinued → (none; shows "Tombstone — kept forever"). `[data-action="deprecate|discontinue|reactivate"]`. |

**Inline edit (price and stock).** The cell shows a button (`.cell-edit[data-field="price|stock"][data-sku]`)
with the value. Click or Enter → an input replaces it, prefilled, selected. Enter saves, Esc cancels,
blur saves if changed. Price must match `^\d{1,12}(\.\d{1,2})?$`; stock a non-negative integer.
While saving: input disabled + spinner; success → cell flashes ok background for 600 ms (no flash
under reduced motion), toast "Price saved — VLT-… now v{version}" (price) or "Stock saved" (stock, no
version bump); error → input stays open with red outline and the error message under it
(`.cell-error`). Price uses `PATCH …/products/{sku}` `{price}`; stock uses `POST …/products/{sku}/stock`
`{stock}`. Discontinued rows: price and stock are read-only.

States: *loading* 10 skeleton rows; *empty search* "No products match "{q}". [Clear filters]";
*error* "Could not load products from {vendor}. [Retry]"; *vendor offline* (503) panel "{Vendor}'s
admin API is not reachable."

### 6.3 Deprecate dialog

```
┌ Deprecate VLT-PB-20000-PD45 ────────────────────────────────────┐
│ Voltline 20000 mAh USB-C PD power bank 45 W                     │
│ It stays purchasable until the sunset date, hidden from search. │
│ Successor (optional)                                            │
│ [ Search active products…                         ]             │
│   VLT-PB-20000-PD45-G2  Voltline 20000 mAh … (Gen 2)  €49.90    │
│ Sunset date                                                     │
│ [ 2027-01-21 ]  (default: today + 30 days notice)               │
│ Note shown to buyers                                            │
│ [ Replaced by the Gen 2 model…                              ]   │
│                               [ Cancel ]  [ Deprecate product ] │
└─────────────────────────────────────────────────────────────────┘
```

| Element | id / attribute | Rules |
|---|---|---|
| Dialog | `#deprecate-dialog` (`<dialog>`) | Title includes SKU. |
| Successor | `#successor-search` (combobox, `role="combobox"`, `aria-controls="successor-options"`) + `#successor-options` (`role="listbox"`, options `[data-sku]`) | Queries `GET …/products?q=&status=active&page_size=10`, debounced 250 ms; excludes the product itself. Selected successor shown as a removable chip `#successor-chip`. |
| Sunset | `#sunset-date` (`type="date"`) | Default today + `policies.deprecation_notice_days`; min tomorrow. Sent as `{date}T23:59:59.000Z`. |
| Note | `#deprecate-note` (max 300) | Sent as `note`. |
| Submit | `#deprecate-submit` | `POST …/products/{sku}/deprecate {replaced_by, sunset_at, note}`. Errors (e.g. `409 conflict` "replaced_by would create a cycle") render in `#deprecate-error`. |

### 6.4 Discontinue dialog and reactivate

`#discontinue-dialog`: same successor combobox (`#discontinue-successor-search`), note
(`#discontinue-note`), warning block (danger tint): "Discontinuing is permanent. The SKU stays
resolvable for past orders and mirrors, but it can never be sold again." Confirm checkbox
`#discontinue-ack` "I understand this cannot be undone" required. Submit `#discontinue-submit`
(danger outline, label "Discontinue product").

Reactivate is immediate from the row menu (only for deprecated products): `POST
…/products/{sku}/reactivate`; toast "VLT-… is active again (v{version})" with an "Undo" action that
re-opens the deprecate dialog prefilled.

### 6.5 Change feed and merchant orders

**Change feed** (`#change-feed`): on load, `GET …/changes?since={max(0, catalog_version − 50)}&limit=50`;
render newest first as `li.feed-event[data-version][data-type]`: "v{version} {type without
"product."}", SKU, a compact diff from `changes` (`price: €0.35 → €0.38`, `status: active →
deprecated`), `replaced_by` as "→ SKU", time. Poll every 5 s while visible with
`since={last seen version}`; new items slide in (fade only; none under reduced motion). "Load older"
(`#feed-older`) pages backwards. If the response has `resync_required`, show "Older history is no
longer retained." Empty: "No catalog changes yet."

**Orders panel** (`#merchant-orders`): `GET …/orders` (refresh every 10 s). Rows
`tr.merchant-order[data-order-id][data-status]` with id, status, total, ship-to name + city +
country, created. Actions by status: confirmed → "Mark packed" (`[data-action="mark-packed"]`);
confirmed/packed → "Mark shipped…" (`[data-action="mark-shipped"]`) opening an inline row editor
with `#tracking-number` (required, 4–40 chars) and "Save"; shipped → "Mark delivered"
(`[data-action="mark-delivered"]`). Each calls `POST …/orders/{id}/status`. The result's `callback`
block shows as a small line under the row: "Callback delivered (HTTP 200, seq 3)" (ok) / "Callback
failed: {error} — the vendor will retry" (warning) / "No callback URL" (muted). Empty: "No orders
yet."

### 6.6 Run seasonal refresh (in-page confirmation, no `confirm()`)

`#run-seasonal-refresh` → the button area expands into `#refresh-confirm` (`role="region"`,
`aria-live="polite"`):

```
┌ Run "2027-Q1 range refresh" on Voltline Components? ─────────────────────────────┐
│ This changes the live catalog: 40 additions · 60 price changes · 30 deprecations   │
│ (with successors) · 10 discontinuations. Buyers' mirrors will pick it up through  │
│ the change feed.                                                                   │
│                                              [ Cancel ]  [ Apply refresh ]         │
└───────────────────────────────────────────────────────────────────────────────────┘
```

1. On open, call `POST …/scenarios/seasonal-refresh {"dry_run": true}` and show its `name` and
   `counts`. If the vendor does not support dry runs (any 4xx), show the fallback copy:
   "This applies the seasonal range refresh (additions, price changes, deprecations with successors
   and discontinuations) to the live catalog."
2. `#refresh-cancel` collapses it. `#refresh-apply` (primary) → `{"dry_run": false}`; spinner
   "Applying…"; success → toast "Refresh applied: catalog v{old} → v{new}", reload stats, table and
   feed; error → inline error in the region, buttons re-enabled.
3. Focus moves into the region on open and back to `#run-seasonal-refresh` on cancel/success.

## 7. Registry (`#/registry`)

```
# Registry   http://localhost:8100                                   [ ⟳ Reload ]
┌ Kestrel Outdoor Co. ──────────────────── ✓ Verified ┐ ┌ Voltline Components ────────── ✓ Verified ┐
│ kestrel-outdoor · http://localhost:8201/mcp          │ │ voltline-components · …:8202/mcp          │
│ Health   ● Healthy · 12 ms · checked 14:01           │ │ Health   ● Healthy · 18 ms                │
│ Catalog  v121 · 121 products · 5d0d4ccc65…           │ │ Catalog  v742 · 646 products · 9a1c…      │
│ Freshness ✓ In sync with the live catalog            │ │ Freshness ⚠ Stale: registry has v606,     │
│ Key      kestrel-outdoor # 3fa9 c2e1 7b04 d5e6       │ │           vendor is at v742 [Refresh]     │
│ Verified 22 Dec 2026 13:58                           │ │ Key      voltline-components # 81c0 …     │
│ [ Verify again ]  [ Refresh ]                        │ │ [ Verify again ]  [ Refresh ]             │
└──────────────────────────────────────────────────────┘ └───────────────────────────────────────────┘
```

| Element | id / attribute | Rules |
|---|---|---|
| Grid | `#registry-vendors` | Cards `.vendor-card[data-vendor-id][data-status]`. |
| Status badge | `.vendor-status[data-status="verified|pending|failed|suspended"]` | "✓ Verified" ok, "Pending verification" warning, "Verification failed" danger, "Suspended" muted. Failed cards show `verification_error` in a danger box. |
| Health | `.vendor-health[data-health="healthy|degraded|unreachable|unknown"]` | Dot + label + `latency_ms` (rounded) + relative `checked_at`. |
| Catalog | `.vendor-catalog` | `v{version} · {product_count} products · {digest short}` from the registry snapshot (`record.catalog`). |
| Freshness | `.vendor-freshness[data-freshness="in_sync|stale|unknown"]` | Compares the registry snapshot with the console's live `catalog_info` read (Section 12.6): in_sync ok "In sync with the live catalog"; stale warning "Stale: registry has v{a}, vendor is at v{b}"; unknown muted "Live catalog not reachable". |
| Key | `.vendor-key` | `{vendor_id} # ` + the 16 hex of the kid in groups of 4 (`key_fingerprint`); full kid in `title`. |
| Verify | `button[data-action="verify"][data-vendor-id]` | `POST /api/registry/vendors/{id}/verify`; spinner; success toast "Verified {name}"; `422 verification_failed` → card shows the failure box with `details.verification_error`. |
| Refresh | `button[data-action="refresh"][data-vendor-id]` | `POST …/refresh`; updates the card. |

States: *loading* two skeleton cards; *empty* "No vendors are registered yet. Run `uv run ashre up`
to seed and register the reference vendors."; *registry unreachable* (503) danger panel "The
registry at {url} is not reachable." + Retry.

## 8. Design tokens

The console reuses the ashre.dev brand (warm ash neutrals, signal red, JetBrains Mono for
headings/labels/ids, Inter for body) but tunes contrast for dense app text. Fonts are **local
stacks only**: `--font-sans: "Inter", system-ui, -apple-system, "Segoe UI", Roboto, sans-serif;`
`--font-mono: "JetBrains Mono", ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;`.

### 8.1 Colour

Defined on `:root` (light) and `:root[data-theme="dark"]`; when no `data-theme` is set, a
`@media (prefers-color-scheme: dark)` block applies the dark values. Contrast ratios are against
`--bg` (body text) and computed with WCAG 2.x relative luminance.

| Token | Light | Dark | Use | Contrast (L / D) |
|---|---|---|---|---|
| `--bg` | `#FFFFFF` | `#171512` | Page | — |
| `--surface` | `#F3F2F0` | `#211E1B` | Cards, table header, panels | — |
| `--surface-hi` | `#E8E6E3` | `#2B2724` | Hover, selected row, code | — |
| `--border` | `#DDD9D5` | `#332E2A` | Dividers | decorative |
| `--border-strong` | `#8C8782` | `#6B635C` | Input, select and checkbox borders; secondary button outline | 3.5 / 3.0 (non-text UI ≥ 3:1) |
| `--text` | `#171512` | `#F0EBE3` | Primary text | 18.0 / 15.6 |
| `--text-mid` | `#4A4540` | `#C2B9B0` | Secondary text | 9.6 / 10.1 |
| `--text-lo` | `#6F6964` | `#9C918A` | Meta, captions (replaces site `#9A9490` / `#7A6E66`, which fail AA) | 5.4 / 5.9 |
| `--accent` | `#D11D1F` | `#E84040` | Brand, links, focus ring, accent text | 5.4 / 4.5 |
| `--accent-bg` | `#D11D1F` | `#C42E2E` | Primary button background (white text) | white on it: 5.4 / 5.6 |
| `--accent-bg-hover` | `#A81618` | `#A82626` | Primary hover | |
| `--ok` | `#15803D` | `#3DD68C` | Verified, success, 2xx | 5.0 / 9.7 |
| `--ok-bg` | `rgba(21,128,61,.08)` | `rgba(61,214,140,.08)` | Success tint | |
| `--warn` | `#92600A` | `#E8B04A` | 402, awaiting approval, expiring | 5.4 / 9.3 |
| `--warn-bg` | `rgba(146,96,10,.08)` | `rgba(232,176,74,.10)` | | |
| `--danger` | `#B42318` | `#FF6B6B` | Errors, failed verification, destructive | 6.6 / 6.6 |
| `--danger-bg` | `rgba(180,35,24,.07)` | `rgba(255,107,107,.09)` | | |
| `--info` | `#1D4ED8` | `#7CB4FF` | Running states, links in tables | 6.7 / 8.5 |
| `--info-bg` | `rgba(29,78,216,.07)` | `rgba(124,180,255,.09)` | | |
| `--muted` | `#6F6964` | `#9C918A` | Cancelled, unknown | = text-lo |
| `--code-bg` | `#F3F2F0` | `#0F0E0C` | JSON panes | |

Because the brand accent is red, **danger is never signalled by colour alone**: errors always carry
an ✕ icon and the words "failed", "error" or "not verified"; the brand red is used for the logo,
primary buttons, links and the focus ring, never for status.

### 8.2 Type

| Token | Value | Use |
|---|---|---|
| `--fs-xs` | 12px / 16px | Chips, lane labels, timestamps |
| `--fs-sm` | 13px / 18px | Tables, JSON panes |
| `--fs-md` | 14px / 20px | Body (base) |
| `--fs-lg` | 16px / 22px | Card titles, totals |
| `--fs-xl` | 20px / 26px | Section headings (`h2`) |
| `--fs-2xl` | 24px / 30px | Screen title (`h1`) |
| Weights | 400 body, 500 labels, 600 headings/buttons, 700 totals | |
| Mono | ids, SKUs, kids, digests, amounts in JSON, lane labels, tab labels | `font-variant-numeric: tabular-nums` on all amounts |

Headings are mono. `h1` may carry the site's `# ` prefix in `--text-lo` via `::before` (decorative,
`speak: none`); `h2` uses `## `.

### 8.3 Spacing, radius, elevation, motion

| Token | Value |
|---|---|
| `--space-1` … `--space-8` | 4, 8, 12, 16, 24, 32, 48, 64 px |
| `--radius-sm` | 4px (chips, inputs) |
| `--radius-md` | 6px (buttons, cards) |
| `--radius-lg` | 10px (panels, dialogs) |
| `--shadow-1` | `0 1px 2px rgba(0,0,0,.06)` (L) / `0 1px 2px rgba(0,0,0,.4)` (D) |
| `--shadow-2` | `0 8px 24px rgba(0,0,0,.12)` (L) / `0 12px 32px rgba(0,0,0,.5)` (D) — dialogs, drawer |
| `--focus-ring` | `0 0 0 2px var(--bg), 0 0 0 4px var(--accent)` |
| `--dur-fast` / `--dur` | 120ms / 200ms, `ease-out` |
| Layout | max content width 1440px; gutters 24px desktop, 16px phone |

### 8.4 Components (summary)

- **Button**: height 32px (36px touch on phones), padding 0 12px, radius-md, 600. Variants:
  `.btn-primary` (accent-bg, white), `.btn-secondary` (surface, border-strong), `.btn-ghost`
  (transparent, text-mid), `.btn-danger` (transparent, danger border and text). Disabled: 50 %
  opacity, `cursor: not-allowed`, still focusable only if it explains itself via `title`.
- **Badge** `.badge`: 12px mono, radius-sm, tinted background + coloured text + icon.
- **Chip** `.http-chip`, `.chip`: like badge, used for statuses and filters.
- **Card** `.card`: surface, border, radius-md, padding 12–16px.
- **Table**: sticky header, 36px rows, zebra off, hover `surface-hi`, numeric columns right-aligned.
- **Dialog**: native `<dialog>` + `showModal()`; radius-lg, shadow-2, max-width 560px; Esc closes;
  focus returns to the opener; first focus on the heading.
- **Toast**: surface-hi, shadow-2, icon + text + close; errors persist.
- **Skeleton**: `surface-hi` blocks with a 1.2 s shimmer (static under reduced motion).

## 9. Accessibility

- WCAG 2.2 AA. All text meets 4.5:1 (large text 3:1); UI component boundaries 3:1.
- **Keyboard**: everything operable with Tab/Shift-Tab/Enter/Space/Esc/arrow keys; visible focus
  ring (`--focus-ring`) on every focusable element (`:focus-visible`). Tab bar uses roving
  `tabindex` with arrow keys. Menus (`row-actions`) open with Enter/Space, arrows move, Esc closes.
  Comboboxes follow the ARIA combobox pattern (arrows, Enter selects, Esc closes).
- **Live regions**: timeline additions are announced politely using the card's `summary` only
  (not the wire); state changes announce "Session {state label}"; the approval panel heading is
  focused when it appears; countdowns are **not** live regions (announce only at 60 s and at expiry
  via a separate polite region `#countdown-announcer`).
- **Forms**: every input has a visible `<label>`; errors linked with `aria-describedby` and
  `aria-invalid="true"`; submit focuses the first invalid field.
- **Colour independence**: statuses always have text and an icon (✓, ✕, ⚠, ●, ○, ⏱).
- **Reduced motion** (`prefers-reduced-motion: reduce`): no shimmer, no slide/flash, no smooth
  scroll; countdown text still updates.
- **Zoom**: usable at 200 % zoom and 320 CSS px width without horizontal page scroll (tables and JSON
  panes scroll inside their own containers).
- Language `lang="en"`; dates via `Intl.DateTimeFormat` with the user's locale.

## 10. Agent event contract (shared with the buyer agent)

The console adopts `ashre.buyer.events.AgentEvent` unchanged.

### 10.1 Envelope

```json
{
  "seq": 7,
  "ts": "2027-01-15T10:00:02.113Z",
  "session_id": "ses_9a3f6d1e0b7c4a2e9f1d3c2b",
  "type": "vendor.payment_required",
  "actor": "kestrel-outdoor",
  "summary": "Kestrel Outdoor Co. asks €0.05 for catalog access.",
  "data": {"...": "type-specific, Section 10.3"},
  "wire": null
}
```

- `seq`: 1, 2, 3… per session, no gaps. SSE `id`.
- `actor`: `shopper`, `buyer-agent`, `registry`, `psp`, or a vendor id. It selects the lane.
- `summary`: one plain-text sentence, shown as the card body.
- `data`: JSON object, schema per type below. Every type MAY add a `state` key with the session
  state after the event; the console also derives state from the type (10.4).
- `wire`: only on `wire` events: the (redacted) `WireRecord` dict `{at, endpoint, method, tool,
  request, http_status, response, elapsed_ms, error, headers}`.

### 10.2 Event types (exact list)

`session.started`, `registry.discovered`, `vendor.connected`, `vendor.payment_required`,
`payment.access_paid`, `vendor.access_granted`, `vendor.search_results`, `vendor.skipped`,
`quote.received`, `quote.verified`, `quote.rejected`, `approval.required`, `approval.granted`,
`approval.declined`, `reservation.held`, `payment.order_paid`, `order.placed`, `receipt.verified`,
`session.completed`, `session.failed`, `session.cancelled`, `wire`.

**Terminal events**: `session.completed`, `session.failed`, `session.cancelled`. After one of them
the stream ends. (`session.cancelled` is published when the shopper declines or cancels; the buyer's
`TERMINAL_EVENT_TYPES` must include it.)

Session states: `discovering`, `connecting`, `paying_access`, `searching`, `quoting`,
`awaiting_approval`, `purchasing`, `completed`, `failed`, `cancelled`.

### 10.3 `data` per type

Amounts are two-decimal strings; ids are full (tokens are hints only).

| Type | Actor | Target lane (arrow) | `data` |
|---|---|---|---|
| `session.started` | `shopper` | `buyer-agent` | `{intent: ShoppingIntent, ships_to, query_budget: {limit, currency}, mode: "shop"\|"reorder", reorder_of: ord_…\|null}` |
| `registry.discovered` | `registry` | `buyer-agent` | `{query: {q, category, ships_to, verified: true}, count, vendors: [{vendor_id, name, verified, health, mcp_endpoint, access: {price, currency}}]}` |
| `vendor.connected` | vendor | `buyer-agent` | `{vendor_id, name, protocol_version, server_info: {name, version}, catalog: CatalogStats, access: {price, currency}}` |
| `vendor.payment_required` | vendor | `buyer-agent` | `{vendor_id, challenge: PaymentChallenge, matches_registry: bool, mismatched: [field], budget_remaining}` |
| `payment.access_paid` | `psp` | `buyer-agent` | `{vendor_id, amount, currency, method, status, payment_reference_hint: "pi_…3f2a", budget_spent, budget_remaining}` |
| `vendor.access_granted` | vendor | `buyer-agent` | `{vendor_id, payer_id, expires_at, token_hint: "at_…9fQx"}` |
| `vendor.search_results` | vendor | `buyer-agent` | `{vendor_id, query: SearchParams, total, catalog_version, results: [ProductSummary] (≤ 10)}` |
| `vendor.skipped` | `buyer-agent` | vendor | `{vendor_id, reason: "not_verified"\|"challenge_mismatch"\|"budget_exhausted"\|"unreachable"\|"ships_to_unsupported"\|"no_results"\|"error", message}` |
| `quote.received` | vendor | `buyer-agent` | `{vendor_id, quote_id, total, currency, expires_at, lines: [QuoteLine]}` |
| `quote.verified` | `buyer-agent` | — | `{vendor_id, quote_id, kid, offer_id}` |
| `quote.rejected` | `buyer-agent` (or vendor for `quote_rejected`) | — | `{vendor_id, quote_id\|null, reason: "signature_invalid"\|"pay_to_mismatch"\|"quote_rejected"\|"expired"\|"error", message, rejection: QuoteRejection\|null}` |
| `approval.required` | `buyer-agent` | `shopper` | `{offers: [Offer], recommended_offer_id, expires_at}` (Offer: 12.3) |
| `approval.granted` | `shopper` | `buyer-agent` | `{offer_id, vendor_id, total, currency, approved_by: "shopper"}` |
| `approval.declined` | `shopper` | `buyer-agent` | `{offer_id\|null, reason: "declined"\|"cancelled"}` |
| `reservation.held` | vendor | `buyer-agent` | `{vendor_id, reservation_id, quote_id, expires_at}` |
| `payment.order_paid` | `psp` | vendor | `{vendor_id, quote_id, amount, currency, method, status: "succeeded"\|"processing", payment_reference_hint}` |
| `order.placed` | vendor | `buyer-agent` | `{vendor_id, order_id, status, total, currency, order_token_hint, status_sequence}` |
| `receipt.verified` | `buyer-agent` | — | `{vendor_id, order_id, receipt_id\|null, verified: bool, kid\|null, reason\|null}` (published also when verification fails, with `verified: false`) |
| `session.completed` | `buyer-agent` | `shopper` | `{order_id, vendor_id, total, currency, access_spent}` |
| `session.failed` | `buyer-agent` | `shopper` | `{error: {code, message}, state_at_failure, access_spent}` |
| `session.cancelled` | `buyer-agent` | `shopper` | `{reason: "declined"\|"cancelled", access_spent}` |
| `wire` | vendor, `registry` or `psp` (the remote party) | — | `{endpoint, method, tool, http_status, elapsed_ms, error}` + envelope `wire` |

Arrows are derived by the console from this table (type → target); no `target` field is needed.

### 10.4 State derivation

| Event | State after |
|---|---|
| `session.started` | `discovering` |
| `registry.discovered`, `vendor.connected` | `connecting` |
| `vendor.payment_required`, `payment.access_paid`, `vendor.access_granted` | `paying_access` |
| `vendor.search_results`, `vendor.skipped` | `searching` (unless already later) |
| `quote.received`, `quote.verified`, `quote.rejected` | `quoting` |
| `approval.required` | `awaiting_approval` |
| `approval.granted`, `reservation.held`, `payment.order_paid`, `order.placed`, `receipt.verified` | `purchasing` |
| `approval.declined` | (unchanged until `session.cancelled`) |
| `session.completed` / `session.failed` / `session.cancelled` | `completed` / `failed` / `cancelled` |

When `data.state` is present it wins. States never move backwards in the pill except
`awaiting_approval` → `quoting` → `awaiting_approval` during a re-quote after expiry.

## 11. Responsive behaviour

| Width | Behaviour |
|---|---|
| ≥ 1200px | As drawn: timeline lanes side by side; offers side by side; merchant table + feed in two columns. |
| 720–1199px | Timeline lanes keep columns but lane width min 160px with horizontal scroll inside `#timeline` (header sticky); merchant feed moves below the table; offers wrap to two per row. |
| < 720px (phone) | Tabs become a horizontally scrollable bar; timeline becomes a **single column** list in arrival order, each card prefixed by an actor chip (`.actor-chip[data-lane]`) and an arrow text "→ Kestrel" when it has a target; approval offers stack vertically, Approve buttons full width and sticky at the bottom of each card; product table becomes cards (`.product-row` keeps its attributes) showing SKU, name, price, stock, status and the ⋯ menu; dialogs and the wire drawer become full-screen sheets; stat tiles become a 2-column grid. Touch targets ≥ 44×44px. Gutters 16px. |

## 12. Console API contract

Base path `/api`. JSON in and out (`Content-Type: application/json`), except the SSE stream. All
errors use the ASHRE envelope with the HTTP status of spec Appendix A:

```json
{"error": {"code": "invalid_request", "message": "query_budget must be between 0.01 and 5.00", "details": {"fields": {"query_budget": "must be between 0.01 and 5.00"}}}}
```

The console is a local single-user app in v0.2: no auth on `/api/*` except that `POST
/api/callbacks/orders` is authenticated by the vendor signature. Admin keys stay server-side.

### 12.1 Secrets rule

No `/api` response or SSE frame contains a full `access_token`, `order_token`, admin key or
`Authorization` header. Tokens appear only as hints (`at_…9fQx`, `Zq3…9fQx`). `payment_reference`
values in SSE wire frames are masked (`pi_…3f2a`); order records keep the full reference (it is not a
bearer secret after payer binding, and the receipt contains it). `ASHRE-SEC-004`.

### 12.2 `GET /api/config`

```json
{
  "console_version": "0.2.0",
  "protocol_version": "0.2.0",
  "registry_url": "http://localhost:8100",
  "psp_url": "http://localhost:8101",
  "currency": "EUR",
  "defaults": {"ships_to": "FI", "query_budget": "0.50"},
  "budget_limits": {"min": "0.01", "max": "5.00"},
  "countries": [{"code": "FI", "name": "Finland"}, {"code": "SE", "name": "Sweden"}, {"code": "DE", "name": "Germany"}],
  "payer_hint": "pyr_…a1b2",
  "llm_enabled": false,
  "merchants_enabled": true
}
```

`countries` is the union of the verified vendors' `ships_to` (fallback: the 15 Voltline countries),
sorted by name.

### 12.3 Sessions

**`POST /api/sessions`** — request:

```json
{"intent": "waterproof jacket under 200 EUR, size M", "ships_to": "FI", "query_budget": "0.50"}
```

`201 Created`, `Location: /api/sessions/{id}`, body `Session`:

```json
{
  "session_id": "ses_9a3f6d1e0b7c4a2e9f1d3c2b",
  "state": "discovering",
  "mode": "shop",
  "reorder_of": null,
  "intent": "waterproof jacket under 200 EUR, size M",
  "ships_to": "FI",
  "query_budget": {"limit": "0.50", "currency": "EUR"},
  "spent": {"access": "0.00", "currency": "EUR"},
  "created_at": "2027-01-15T10:00:00.000Z",
  "updated_at": "2027-01-15T10:00:00.000Z",
  "last_seq": 1,
  "vendors": [],
  "offers": [],
  "decision": null,
  "order_id": null,
  "error": null,
  "events_url": "/api/sessions/ses_9a3f6d1e0b7c4a2e9f1d3c2b/events"
}
```

Errors: `400 invalid_request` with `details.fields` for `intent` (missing/too short/too long),
`ships_to` (not an ISO country / not served by any verified vendor), `query_budget` (not a decimal,
out of limits). The session starts running immediately after the response.

`vendors[]`: `{vendor_id, name, verified, status: "discovered"|"connected"|"paying"|"searching"|"quoted"|"skipped"|"failed", access_paid, results, skip_reason}`.

`Offer` (in `offers[]` and `approval.required.data.offers`):

```json
{
  "offer_id": "qt_5f0c2b9e4d1a7c3e8b6a0f12",
  "vendor_id": "kestrel-outdoor",
  "vendor_name": "Kestrel Outdoor Co.",
  "vendor_verified": true,
  "signature": {"verified": true, "kid": "kestrel-outdoor#3fa9c2e17b04d5e6", "reason": null},
  "quote": {"object": "quote", "quote_id": "qt_5f0c2b9e4d1a7c3e8b6a0f12", "...": "the raw signed quote as received"},
  "title": "Fjell 2.5L Rain Jacket (Black, M)",
  "lines": [{"sku": "KST-RJ-FJELL-M-BLK", "name": "Fjell 2.5L Rain Jacket (Black, M)", "quantity": 1,
             "unit_price": "149.00", "line_discount": "0.00", "line_total": "149.00", "status": "active",
             "replaced_by": null, "sunset_at": null, "notice": null}],
  "subtotal": "149.00", "discount": "0.00", "shipping": "6.90", "total": "155.90", "currency": "EUR",
  "expires_at": "2027-01-15T10:15:03.000Z",
  "rank": 1,
  "recommended": true,
  "score": {"total": 0.82, "reasons": ["matches \"waterproof\", \"jacket\"", "size M in stock", "within €200"]},
  "substitutions": []
}
```

`offer_id` equals the quote's `quote_id`. `score` is a subset of `ashre.buyer.ranking.ScoreBreakdown`.
`substitutions` uses the `Substitution` shape of 12.5 (reorder sessions only).

**`GET /api/sessions/{id}`** → `200 Session` (current). `404 not_found`.

**`GET /api/sessions/{id}/events`** — Server-Sent Events.

- Response headers: `Content-Type: text/event-stream`, `Cache-Control: no-cache`,
  `X-Accel-Buffering: no`.
- Resume: `Last-Event-ID: <seq>` header or `?since=<seq>`; the server sends events with `seq >
  since`. Without either, it replays the **whole history** first, then streams live.
- Frame format (from `AgentEvent.sse()`), one per event:

  ```
  id: 7
  event: vendor.payment_required
  data: {"seq":7,"ts":"2027-01-15T10:00:02.113Z","session_id":"ses_…","type":"vendor.payment_required","actor":"kestrel-outdoor","summary":"…","data":{…},"wire":null}

  ```
- Heartbeat: a comment line `: keep-alive` every 15 s while idle.
- **The stream closes when the session reaches a terminal state**: after sending the terminal event
  (`session.completed`, `session.failed`, `session.cancelled`) the server ends the response. A
  request for an already-terminal session replays the history (from `since`) and closes.
- Client rule: because `EventSource` auto-reconnects, the GUI registers a listener for **every**
  type in 10.2 (`es.addEventListener(type, …)`) and calls `es.close()` itself when it receives a
  terminal event. `404 not_found` (JSON) for an unknown session.

**`POST /api/sessions/{id}/decision`** — approve:

```json
{"approve": true, "offer_id": "qt_5f0c2b9e4d1a7c3e8b6a0f12"}
```

decline or cancel (any non-terminal state before `purchasing`):

```json
{"approve": false, "offer_id": null}
```

`200` → `Session` (`state: "purchasing"` after approve; `"cancelled"` after decline, followed on the
stream by `approval.declined` and `session.cancelled`). Errors: `404 not_found`; `400 invalid_request`
(unknown `offer_id`, missing `offer_id` when approving); `409 conflict` with `details.state` when the
session is not awaiting approval (or already purchasing for a decline); `409 quote_expired` when the
offer expired (the session stays `awaiting_approval`, the agent re-quotes and publishes a new
`approval.required`). Approval creates `ashre.buyer.wallet.Approval.grant(<raw quote>)`, binding the
exact signed quote.

### 12.4 Orders

`ConsoleOrder` = `OrderRecord.public_dict()` plus `vendor_name`, with `order.order_token` removed:

```json
{
  "order": {"order_id": "ord_51c2…", "vendor_id": "kestrel-outdoor", "status": "shipped", "quote_id": "qt_…",
            "payer_id": "pyr_…", "lines": [], "subtotal": "59.00", "discount": "0.00", "shipping": "6.90",
            "total": "65.90", "currency": "EUR", "payment_reference": "pi_…", "shipping_address": {},
            "created_at": "…", "updated_at": "…", "receipt": {}, "tracking_number": "JJFI6012345678",
            "status_history": [], "status_sequence": 3},
  "vendor_name": "Kestrel Outdoor Co.",
  "status": "shipped",
  "receipt": {"object": "receipt", "...": "raw signed receipt"},
  "receipt_verified": true,
  "receipt_kid": "kestrel-outdoor#3fa9c2e17b04d5e6",
  "receipt_reason": null,
  "tracking_number": "JJFI6012345678",
  "session_id": "ses_9a3f…",
  "created_at": "2027-01-15T10:03:05.000Z",
  "updated_at": "2027-01-16T08:30:01.000Z",
  "callback_sequence": 3,
  "order_token_hint": "Zq3…9fQx",
  "history": [
    {"status": "confirmed", "at": "…", "source": "checkout", "verified": true, "applied": true, "reason": null, "payload": null},
    {"status": "shipped", "at": "…", "source": "callback", "verified": true, "applied": true, "reason": null, "payload": {"...": "callback"}}
  ]
}
```

- **`GET /api/orders?status=&vendor_id=&limit=`** → `200 {"orders": [ConsoleOrder], "count": n}`,
  newest first.
- **`GET /api/orders/{id}`** → `200 ConsoleOrder` / `404 not_found`.
- **`POST /api/orders/{id}/refresh`** (no body) → calls the vendor's free `order_status` with the
  stored `order_token`, saves it (`source: "poll"`) → `200 ConsoleOrder`. Errors: `404 not_found`;
  `503 unavailable` (vendor unreachable); vendor tool errors are passed through in the envelope.

### 12.5 Reorder

**`POST /api/orders/{id}/reorder`** — request (all optional):

```json
{"ships_to": "FI", "query_budget": "0.20"}
```

`201` → the new session (paused before quoting until the plan is confirmed) and its plan:

```json
{
  "session": {"session_id": "ses_77e1…", "state": "searching", "mode": "reorder", "reorder_of": "ord_51c2…", "...": "Session"},
  "substitutions": [
    {"sku": "KST-RJ-FJELL-M-BLK", "name": "Fjell 2.5L Rain Jacket (Black, M)", "quantity": 1,
     "kind": "successor", "status": "deprecated", "previous_unit_price": "149.00",
     "replacement": {"sku": "KST-RJ-FJELL27-M-BLK", "name": "Fjell 2.5L Rain Jacket 2027 (Black, M)", "unit_price": "159.00"},
     "notice": "Replaced by the 2027 Fjell (lighter, recycled fabric). Sold until stock runs out.",
     "sunset_at": "2027-02-14T10:00:00.000Z", "alternatives": []},
    {"sku": "KST-SM-LEPOSI-REG", "name": "Lepo Self-Inflating Mat (Regular)", "quantity": 1,
     "kind": "alternatives", "status": "discontinued", "previous_unit_price": "89.00", "replacement": null,
     "notice": "Self-inflating mat discontinued; no direct successor.", "sunset_at": null,
     "alternatives": [{"sku": "KST-SM-LEPOAIR-REG", "name": "Lepo Insulated Air Mat (Regular)", "unit_price": "129.00"}]}
  ],
  "needs_choice": true
}
```

`kind`: `same` (still purchasable, same SKU), `successor` (resolved via `replaced_by`, ≤ 5 hops),
`alternatives` (no successor; shopper must choose), `unavailable` (nothing to offer). `notice` is the
vendor's `lifecycle_note` (or the quote line `notice`). The reorder session pays access within its
budget to read products (`get_product`).

**`POST /api/sessions/{id}/reorder-choices`** (only when `needs_choice`):

```json
{"choices": {"KST-SM-LEPOSI-REG": "KST-SM-LEPOAIR-REG", "KST-XX-OTHER": null}}
```

`null` skips the line. `200 Session` (the agent proceeds to quoting). When `needs_choice` is false the
session proceeds on its own. Errors: `400 invalid_request` (choice not among the offered
alternatives), `409 conflict` (session not waiting for choices).

### 12.6 Registry

**`GET /api/registry/vendors`** →

```json
{
  "registry_url": "http://localhost:8100",
  "count": 2,
  "vendors": [
    {
      "record": {"vendor_id": "kestrel-outdoor", "status": "verified", "verified": true, "manifest": {}, "health": {}, "catalog": {}, "...": "VendorRecord"},
      "key_fingerprint": "3fa9 c2e1 7b04 d5e6",
      "live": {"reachable": true, "catalog": {"version": 121, "product_count": 121, "digest": "sha256:…", "...": "CatalogStats"}, "checked_at": "…"},
      "freshness": "in_sync"
    }
  ]
}
```

`live` comes from the vendor's free `catalog_info`, fetched by the console in parallel with a 2 s
timeout (`null` when unreachable). `freshness`: `in_sync` when `record.catalog.digest ==
live.catalog.digest`, `stale` when both exist and differ, `unknown` otherwise. Registry unreachable →
`503 unavailable`.

**`POST /api/registry/vendors/{id}/verify`** → `200 {"record": VendorRecord}`; on failure the
registry's `422 verification_failed` is passed through (`details.verification_error`).
**`POST /api/registry/vendors/{id}/refresh`** → `200 {"record": VendorRecord}`. Both: `404
not_found`, `503 unavailable`.

### 12.7 Merchants (admin proxy)

**`GET /api/merchants`** →

```json
{"merchants": [
  {"vendor_id": "kestrel-outdoor", "name": "Kestrel Outdoor Co.", "origin": "http://localhost:8201", "available": true},
  {"vendor_id": "voltline-components", "name": "Voltline Components", "origin": "http://localhost:8202", "available": true}
]}
```

**Proxy rule.** `{METHOD} /api/merchants/{vendor_id}/{path}?{query}` forwards to
`{METHOD} {origin}/admin/{path}?{query}` with the same JSON body and `X-Admin-Key` added server-side,
and returns the vendor's status and body unchanged. Unknown `vendor_id` → `404 not_found`;
vendor unreachable → `503 unavailable`; a vendor `401` (misconfigured key) → `502` with code
`internal_error` and message "Console admin key rejected by {vendor}". Only the paths below are
forwarded (allow-list); anything else → `404`.

The GUI relies on these shapes (the vendor admin API, PLAN §4.11):

| Path | Request | Response |
|---|---|---|
| `GET products?q=&status=&category=&page=&page_size=` (`page_size` ≤ 100) | — | `{"total": 606, "page": 1, "page_size": 50, "items": [Product]}` (SKU order) |
| `POST products` | `ProductInput` | `201 Product` |
| `PATCH products/{sku}` | any `ProductInput` content field except `sku`, e.g. `{"price": "12.90"}` | `200 Product` |
| `POST products/{sku}/stock` | `{"stock": 40}` | `200 Product` (no version bump) |
| `POST products/{sku}/deprecate` | `{"replaced_by": "VLT-PB-20000-PD45-G2", "sunset_at": "2027-02-14T23:59:59.000Z", "note": "…"}` (all optional) | `200 Product` |
| `POST products/{sku}/discontinue` | `{"replaced_by": null, "note": "…"}` | `200 Product` |
| `POST products/{sku}/reactivate` | `{}` | `200 Product` |
| `GET changes?since=&limit=` | — | `ChangeFeed` |
| `GET orders?status=&page=` | — | `{"total": 3, "page": 1, "page_size": 50, "items": [Order]}` (no `order_token`) |
| `POST orders/{id}/status` | `{"status": "shipped", "tracking_number": "JJFI6012345678", "note": null}` | `200 {"order": Order, "callback": {"attempted": true, "delivered": true, "http_status": 200, "sequence": 3, "error": null}}` (`attempted: false` when there is no callback URL) |
| `GET stats` | — | `{"vendor_id": "voltline-components", "catalog": CatalogStats, "orders": {"count": 12, "by_status": {"confirmed": 3, "shipped": 9}}, "revenue": {"total": "1234.50", "currency": "EUR"}, "policies": Policies}` |
| `POST scenarios/seasonal-refresh` | `{"dry_run": true}` | `{"scenario": "seasonal-refresh", "name": "2027-Q1 range refresh", "dry_run": true, "counts": {"additions": 40, "price_changes": 60, "deprecations": 30, "discontinuations": 10}}` |
| | `{"dry_run": false}` | same with `"dry_run": false` plus `"catalog_before": CatalogStats, "catalog": CatalogStats` |

Admin errors arrive in the envelope (`400 invalid_request`, `404 not_found`, `409 conflict` for
lifecycle violations such as a `replaced_by` cycle or reactivating a tombstone).

### 12.8 `POST /api/callbacks/orders` (vendor → console)

Body: the raw `OrderCallback` JSON as sent by the vendor (not used by the GUI). The console verifies
the raw object with the registry key for `vendor_id` (`verify_signed`), then calls
`OrderBook.apply_callback(raw, verified)`.

| Outcome | Status | Body |
|---|---|---|
| Applied | 200 | `{"applied": true, "reason": "applied", "order_id": "ord_…", "status": "shipped", "sequence": 3}` |
| Duplicate or stale (`sequence` ≤ last applied, already-seen `event_id`) | 200 | `{"applied": false, "reason": "replayed or out of order: sequence 2 <= last applied 3", "order_id": "ord_…"}` |
| Signature missing/invalid, or vendor not verified | 401 | `{"error": {"code": "unauthorized", "message": "callback signature does not verify", "details": {}}}` |
| Malformed body | 400 | `invalid_request` |
| Unknown order | 404 | `not_found` |

The order's "last applied" starts at the `status_sequence` returned by `checkout` (1), so a callback
with `sequence` 1 is ignored (spec §12.2).

## 13. Copy deck

### 13.1 Screens and actions

| Key | Text |
|---|---|
| shop.title | Shop |
| shop.lede | Ask an agent to find it. It pays for catalog access within your budget, compares verified vendors and asks you before it buys anything. |
| shop.intent.label | What do you need? |
| shop.intent.placeholder | e.g. waterproof jacket under 200 EUR, size M |
| shop.examples | waterproof jacket under €200 · USB-C power bank 20000mAh · 100 × 10k ohm resistor |
| shop.shipsTo.label | Ship to |
| shop.budget.label | Query budget (paid catalog access) |
| shop.budget.help | Each vendor charges a small fee to search its catalog. The agent never spends more than this without asking. |
| shop.budget.approve | I approve spending up to €{budget} on catalog access for this search. |
| shop.submit | Start shopping |
| shop.submitting | Starting… |
| error.intent.required | Tell the agent what you are looking for (at least 3 characters). |
| error.budget.format | Enter an amount like 0.50. |
| error.budget.range | Choose a budget between €{min} and €{max}. |
| error.budget.approve | Please approve the query budget to start. |
| session.connecting | Connecting to the agent… |
| session.paused | Live updates paused. Reconnecting… |
| session.notFound | This session does not exist or has expired. |
| session.failed | The agent could not finish. |
| session.cancelled | Session cancelled. Nothing was bought. |
| session.spent | Spent on catalog access: €{spent} of €{limit} |
| session.cancel | Cancel session |
| session.cancel.confirm | Cancel this session? |
| approval.title | Choose an offer |
| approval.lede | The agent found {n} verified offers. Nothing is bought until you approve one. |
| approval.approve | Approve and pay €{total} |
| approval.decline | Decline all offers |
| approval.decline.confirm | Decline every offer and end the session? |
| approval.expiresIn | Quote expires in {mm:ss} |
| approval.expiringSoon | Expires in {mm:ss} — approve soon |
| approval.expired | Expired. The agent will fetch a fresh quote. |
| approval.sigOk | Signature verified |
| approval.sigBad | Signature not verified — {reason} |
| approval.unverifiedVendor | Cannot buy from an unverified vendor |
| approval.why | Why: {reasons} |
| receipt.title | Order placed ✓ |
| receipt.pending | Order placed — payment pending |
| receipt.pendingHelp | Bank transfer is processing. The receipt arrives when the payment settles. |
| receipt.ok | Receipt signature verified |
| receipt.bad | Receipt signature NOT verified — {reason}. Do not rely on this receipt. |
| receipt.tokenHint | Order token {hint} (kept by the console, never shown) |
| orders.title | Orders |
| orders.empty | No orders yet. Start in Shop — orders you approve appear here. |
| orders.refresh | Refresh status |
| orders.refreshAll | Refresh all |
| orders.reorder | Reorder |
| orders.updated | Status updated: {status} |
| orders.noChange | No change |
| orders.vendorDown | The vendor could not be reached. Try again later. |
| reorder.title | Reorder from {vendor} |
| reorder.lede | Some items have changed since you bought them. |
| reorder.vendorSays | {vendor} says: "{notice}" |
| reorder.noSuccessor | Discontinued, no direct successor |
| reorder.pickAlt | Pick an alternative: |
| reorder.skip | Skip this item |
| reorder.footer | The agent will get fresh signed quotes. You approve before anything is paid. |
| reorder.continue | Continue to quotes |
| merchants.title | Merchants |
| merchants.search | Search SKU, name, tag… |
| merchants.count | {total} products · page {page}/{pages} |
| merchants.priceSaved | Price saved — {sku} now v{version} |
| merchants.stockSaved | Stock saved |
| merchants.deprecate.title | Deprecate {sku} |
| merchants.deprecate.lede | It stays purchasable until the sunset date, hidden from search. |
| merchants.deprecate.submit | Deprecate product |
| merchants.discontinue.title | Discontinue {sku} |
| merchants.discontinue.warning | Discontinuing is permanent. The SKU stays resolvable for past orders and mirrors, but it can never be sold again. |
| merchants.discontinue.ack | I understand this cannot be undone |
| merchants.discontinue.submit | Discontinue product |
| merchants.reactivated | {sku} is active again (v{version}) |
| merchants.tombstone | Tombstone — kept forever |
| merchants.feed.empty | No catalog changes yet. |
| merchants.feed.lost | Older history is no longer retained. |
| merchants.refresh.button | Run seasonal refresh |
| merchants.refresh.title | Run "{name}" on {vendor}? |
| merchants.refresh.body | This changes the live catalog: {additions} additions · {price_changes} price changes · {deprecations} deprecations (with successors) · {discontinuations} discontinuations. Buyers' mirrors will pick it up through the change feed. |
| merchants.refresh.fallback | This applies the seasonal range refresh (additions, price changes, deprecations with successors and discontinuations) to the live catalog. |
| merchants.refresh.apply | Apply refresh |
| merchants.refresh.done | Refresh applied: catalog v{old} → v{new} |
| merchants.callback.ok | Callback delivered (HTTP {status}, seq {sequence}) |
| merchants.callback.failed | Callback failed: {error} — the vendor will retry |
| merchants.callback.none | No callback URL |
| registry.title | Registry |
| registry.empty | No vendors are registered yet. Run `uv run ashre up` to seed and register the reference vendors. |
| registry.down | The registry at {url} is not reachable. |
| registry.inSync | In sync with the live catalog |
| registry.stale | Stale: registry has v{a}, vendor is at v{b} |
| registry.unknown | Live catalog not reachable |
| registry.verify | Verify again |
| registry.refresh | Refresh |
| registry.verified | Verified {name} |
| generic.retry | Retry |
| generic.cancel | Cancel |
| generic.notFound | Page not found |
| generic.network | Could not reach the console. Check that `ashre up` is running. |

### 13.2 State labels

| State | Pill text |
|---|---|
| discovering | Discovering vendors |
| connecting | Connecting to vendors |
| paying_access | Paying for access |
| searching | Searching catalogs |
| quoting | Getting signed quotes |
| awaiting_approval | Waiting for your approval |
| purchasing | Buying |
| completed | Completed |
| failed | Failed |
| cancelled | Cancelled |

### 13.3 Event detail lines (below `summary`)

| Type | Detail line |
|---|---|
| `registry.discovered` | "{count} verified vendors: {names}" |
| `vendor.connected` | "catalog v{version} · {product_count} products · access €{price}" |
| `vendor.payment_required` | "€{price} to {account_id}" + "✓ matches the registry manifest" or "✕ does not match the registry ({mismatched}) — not paid" |
| `payment.access_paid` | "{method} · {payment_reference_hint} · {status} · budget €{budget_spent}/€{limit}" |
| `vendor.access_granted` | "token {token_hint} · valid until {time}" |
| `vendor.search_results` | "{total} results" + up to 3 product names with prices; "▸ Show all" expands the list |
| `vendor.skipped` | reason label: not_verified "Not verified by the registry" · challenge_mismatch "Payment request did not match the registry" · budget_exhausted "Query budget used up" · unreachable "Vendor unreachable" · ships_to_unsupported "Does not ship to {country}" · no_results "No matching products" · error "{message}" |
| `quote.received` | "€{total} · expires {time}" |
| `quote.verified` | "✓ {kid fingerprint}" |
| `quote.rejected` | "✕ {message}" + issue list for `quote_rejected` (sku: reason, "→ successor" when present) |
| `approval.required` | "{n} offers waiting for you" |
| `approval.granted` | "Approved €{total} at {vendor}" |
| `reservation.held` | "stock held until {time}" |
| `payment.order_paid` | "€{amount} · {method} · {status}" |
| `order.placed` | "{order_id} · {status}" |
| `receipt.verified` | "✓ {kid fingerprint}" or "✕ {reason}" |
| `session.completed` | "Order {order_id} · €{total}" |
| `session.failed` | "{error.code}: {error.message}" |
| `session.cancelled` | "Nothing was bought · access spent €{access_spent}" |

## 14. Element index (for tests and screenshots)

| Screen | Ids | Repeated items (data-attributes) |
|---|---|---|
| Shell | `#app-header`, `#tabs`, `#tab-shop`, `#tab-orders`, `#tab-merchants`, `#tab-registry`, `#stack-status`, `#theme-toggle`, `#global-banner`, `#view`, `#toasts` | `.toast[data-kind]` |
| Shop form | `#shop-form`, `#intent`, `#ships-to`, `#query-budget`, `#budget-approve`, `#start-session`, `#intent-error`, `#query-budget-error`, `#budget-approve-error`, `#resume-session` | `.intent-example[data-example]` |
| Live session | `#session-header`, `#session-state`, `#budget-meter`, `#cancel-session`, `#cancel-confirm`, `#wire-toggle`, `#timeline`, `#stream-status`, `#session-error`, `#restart-session`, `#session-cancelled`, `#countdown-announcer` | `.lane-header[data-lane]`, `.event-card[data-event-type][data-event-seq][data-lane]`, `.wire-expander`, `.wire-exchange[data-seq]`, `.json-pane[data-part]`, `.http-chip[data-http-status]`, `[data-action="copy"]`, `.actor-chip[data-lane]` |
| Wire drawer | `#wire-drawer`, `#wire-filter-actor`, `#wire-filter-errors`, `#wire-close` | `.wire-row[data-seq][data-actor][data-http-status]` |
| Approval | `#approval-panel`, `#approval-title`, `#approval-expiry`, `#decline-offers`, `#decline-confirm`, `#approval-empty` | `.offer-card[data-offer-id][data-vendor-id]`, `.badge[data-badge]`, `.offer-line[data-sku]`, `.amount[data-field]`, `.sig-status[data-verified]`, `.quote-countdown[data-expires-at]`, `.offer-why`, `.substitution[data-sku]`, `button[data-action="approve"][data-offer-id]`, `.notice[data-status]` |
| Receipt | `#receipt-panel`, `#receipt-verified`, `#order-token-hint`, `#view-order`, `#new-search` | |
| Orders | `#orders-table`, `#orders-filter`, `#orders-refresh-all`, `#order-refresh`, `#order-reorder`, `#order-timeline`, `#order-items`, `#order-receipt`, `#receipt-raw-toggle`, `#order-token-hint` | `tr.order-row[data-order-id][data-status]`, `[data-filter]`, `.order-status[data-status]`, `.receipt-warning`, `li.status-entry[data-status][data-source][data-applied]` |
| Reorder | `#reorder-dialog`, `#reorder-continue`, `#reorder-cancel` | `.substitution[data-sku][data-kind]`, `.vendor-notice`, `[data-alt-sku]` |
| Merchants | `#merchant-switcher`, `#merchant-stats`, `#run-seasonal-refresh`, `#refresh-confirm`, `#refresh-cancel`, `#refresh-apply`, `#product-search`, `#product-status-filter`, `#product-category`, `#product-count`, `#product-table`, `#product-pagination`, `#change-feed`, `#feed-older`, `#merchant-orders`, `#tracking-number` | `.stat-tile[data-stat]`, `tr.product-row[data-sku][data-status]`, `.cell-edit[data-field][data-sku]`, `.cell-error`, `button.row-actions[data-sku]`, `[data-action="deprecate|discontinue|reactivate|mark-packed|mark-shipped|mark-delivered"]`, `li.feed-event[data-version][data-type]`, `tr.merchant-order[data-order-id][data-status]` |
| Dialogs | `#deprecate-dialog`, `#successor-search`, `#successor-options`, `#successor-chip`, `#sunset-date`, `#deprecate-note`, `#deprecate-submit`, `#deprecate-error`, `#discontinue-dialog`, `#discontinue-successor-search`, `#discontinue-note`, `#discontinue-ack`, `#discontinue-submit` | `#successor-options [data-sku]` |
| Registry | `#registry-vendors` | `.vendor-card[data-vendor-id][data-status]`, `.vendor-status[data-status]`, `.vendor-health[data-health]`, `.vendor-catalog`, `.vendor-freshness[data-freshness]`, `.vendor-key`, `button[data-action="verify|refresh"][data-vendor-id]` |

## 15. Dependencies and open points

1. **Buyer agent** (M5 wave 2): publish `session.cancelled` and include it in
   `TERMINAL_EVENT_TYPES`; use the `data` payloads of 10.3; optionally add `data.wire_seqs` to
   semantic events for exact wire attachment; initialise an order's last applied callback sequence
   from `Order.status_sequence` (currently `callback_sequence` starts at 0, so a `sequence: 1`
   callback would be applied); keep tokens as hints in events.
2. **Vendor admin API** (M2/M7): the response shapes in 12.7, in particular `GET products` paging,
   `POST orders/{id}/status` returning the callback delivery result, `GET stats` with revenue, and
   `scenarios/seasonal-refresh` supporting `dry_run` (the GUI degrades gracefully without it).
3. **Registry** (M4): `verify` failure as `422 verification_failed` with
   `details.verification_error` (spec §6.3).
4. **Screenshots (S9)**: capture `#/shop/{id}` during `awaiting_approval` and after completion,
   `#/orders/{id}`, the reorder dialog, `#/merchants/voltline-components` with the refresh confirmation
   open, and `#/registry`, in both themes at 1440×900 and one phone shot at 390×844.
