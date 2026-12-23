// Console API client: JSON fetch with the ASHRE error envelope, and the per-session SSE helper.

import { EVENT_TYPES, TERMINAL_TYPES, t } from "./copy.js";

export class ApiError extends Error {
  constructor(status, code, message, details = {}) {
    super(message);
    this.status = status;
    this.code = code;
    this.details = details || {};
  }
  get network() { return this.status === 0; }
}

export async function api(method, path, body) {
  const init = { method, headers: { Accept: "application/json" }, cache: "no-store" };
  if (body !== undefined) {
    init.headers["Content-Type"] = "application/json";
    init.body = JSON.stringify(body);
  }
  let resp;
  try {
    resp = await fetch(path, init);
  } catch {
    throw new ApiError(0, "network", t("generic.network"));
  }
  let data = null;
  try { data = await resp.json(); } catch { data = null; }
  if (!resp.ok) {
    const err = (data && data.error) || {};
    throw new ApiError(resp.status, err.code || "internal_error", err.message || `HTTP ${resp.status}`, err.details || {});
  }
  return data;
}

export const get = (path) => api("GET", path);
export const post = (path, body = {}) => api("POST", path, body);
export const patch = (path, body = {}) => api("PATCH", path, body);

export function qs(params) {
  const u = new URLSearchParams();
  for (const [k, v] of Object.entries(params)) if (v !== undefined && v !== null && v !== "") u.set(k, String(v));
  const s = u.toString();
  return s ? `?${s}` : "";
}

const BACKOFF = [1000, 2000, 5000, 10000];

/**
 * Open the session's event stream. The server replays history (seq > since), then streams live,
 * and closes after a terminal event. We listen to every event type, close ourselves on a terminal
 * event, and reconnect with backoff (1 s, 2 s, 5 s, 10 s) from the last seen seq otherwise.
 *
 * Returns {close()}. Callbacks: onEvent(event), onStatus("live" | "paused" | "ended").
 */
export function openEvents(sessionId, { onEvent, onStatus, since = 0 }) {
  let lastSeq = since;
  let es = null;
  let attempt = 0;
  let timer = null;
  let closed = false;

  const handle = (msg) => {
    let event;
    try { event = JSON.parse(msg.data); } catch { return; }
    if (typeof event.seq !== "number" || event.seq <= lastSeq) return; // de-duplicate on reconnect
    lastSeq = event.seq;
    attempt = 0;
    onEvent(event);
    if (TERMINAL_TYPES.has(event.type)) {
      closed = true;
      es.close();
      onStatus && onStatus("ended");
    }
  };

  const connect = () => {
    if (closed) return;
    es = new EventSource(`/api/sessions/${encodeURIComponent(sessionId)}/events?since=${lastSeq}`);
    for (const type of EVENT_TYPES) es.addEventListener(type, handle);
    es.addEventListener("open", () => { onStatus && onStatus("live"); });
    es.addEventListener("error", () => {
      if (closed) return;
      es.close();
      onStatus && onStatus("paused");
      const delay = BACKOFF[Math.min(attempt, BACKOFF.length - 1)];
      attempt += 1;
      clearTimeout(timer);
      timer = setTimeout(connect, delay);
    });
  };

  connect();
  return {
    close() {
      closed = true;
      clearTimeout(timer);
      if (es) es.close();
    },
    get lastSeq() { return lastSeq; },
  };
}
