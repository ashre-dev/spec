// Formatting helpers: money (from two-decimal strings), local times with UTC titles, countdowns,
// id shortening and key/digest fingerprints.

const moneyFormats = new Map();

/** "155.90" → "€155.90". Parses with Number for display only, never for maths. */
export function money(amount, currency = "EUR") {
  if (amount === null || amount === undefined || amount === "") return "—";
  const n = Number(amount);
  if (!Number.isFinite(n)) return String(amount);
  if (!moneyFormats.has(currency)) {
    try {
      moneyFormats.set(currency, new Intl.NumberFormat("en-IE", { style: "currency", currency }));
    } catch {
      moneyFormats.set(currency, { format: (v) => `${v.toFixed(2)} ${currency}` });
    }
  }
  return moneyFormats.get(currency).format(n);
}

/** Discount shown as "−€x.xx". */
export function discount(amount, currency = "EUR") {
  return `−${money(amount, currency)}`;
}

export function currencySymbol(currency = "EUR") {
  try {
    const part = new Intl.NumberFormat("en-IE", { style: "currency", currency }).formatToParts(0).find((p) => p.type === "currency");
    return part ? part.value : currency;
  } catch { return currency; }
}

function date(iso) {
  if (!iso) return null;
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? null : d;
}

const fmtCache = {};
function dtf(key, opts) {
  if (!fmtCache[key]) fmtCache[key] = new Intl.DateTimeFormat(undefined, opts);
  return fmtCache[key];
}

/** "14:02:13" in local time. */
export function timeSec(iso) {
  const d = date(iso);
  return d ? dtf("ts", { hour: "2-digit", minute: "2-digit", second: "2-digit" }).format(d) : "—";
}

/** "14:02" in local time. */
export function time(iso) {
  const d = date(iso);
  return d ? dtf("t", { hour: "2-digit", minute: "2-digit" }).format(d) : "—";
}

/** "22 Dec 2026 14:03". */
export function dateTime(iso) {
  const d = date(iso);
  return d ? dtf("dt", { day: "numeric", month: "short", year: "numeric", hour: "2-digit", minute: "2-digit" }).format(d) : "—";
}

/** "14 Feb 2027". */
export function day(iso) {
  const d = date(iso);
  return d ? dtf("d", { day: "numeric", month: "short", year: "numeric" }).format(d) : "—";
}

/** "12 s ago", "3 min ago", "2 h ago", or the date. */
export function relative(iso, now = Date.now()) {
  const d = date(iso);
  if (!d) return "never";
  const s = Math.round((now - d.getTime()) / 1000);
  if (s < 0) return "just now";
  if (s < 60) return `${s} s ago`;
  if (s < 3600) return `${Math.floor(s / 60)} min ago`;
  if (s < 86400) return `${Math.floor(s / 3600)} h ago`;
  return day(iso);
}

/** Seconds → "mm:ss" (or "h:mm:ss"). */
export function mmss(seconds) {
  const s = Math.max(0, Math.floor(seconds));
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const r = String(s % 60).padStart(2, "0");
  return h ? `${h}:${String(m).padStart(2, "0")}:${r}` : `${m}:${r}`;
}

export function secondsUntil(iso, now = Date.now()) {
  const d = date(iso);
  return d ? (d.getTime() - now) / 1000 : 0;
}

/** "ses_9a3f6d1e0b7c4a2e9f1d3c2b" → "ses_9a3f…c2b". */
export function shortId(id) {
  if (!id || typeof id !== "string") return id || "—";
  const i = id.indexOf("_");
  const prefix = i > 0 && i < 6 ? id.slice(0, i + 1) : "";
  const rest = id.slice(prefix.length);
  return rest.length > 9 ? `${prefix}${rest.slice(0, 4)}…${rest.slice(-3)}` : id;
}

/** "kestrel-outdoor#3fa9c2e17b04d5e6" → "kestrel-outdoor#3fa9…". */
export function kidFingerprint(kid) {
  if (!kid) return "—";
  const [owner, hex] = String(kid).split("#");
  return hex ? `${owner}#${hex.slice(0, 4)}…` : String(kid);
}

/** "sha256:5d0d4ccc65…" (first 10 hex). */
export function digestShort(digest) {
  if (!digest) return "—";
  const hex = String(digest).replace(/^sha256:/, "");
  return `${hex.slice(0, 10)}…`;
}

export function titleCase(s) {
  return String(s || "").replace(/[_-]+/g, " ").replace(/\b\w/g, (c) => c.toUpperCase());
}

export function plural(n, one, many) {
  return `${n} ${n === 1 ? one : many}`;
}
