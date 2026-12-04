/* Shared connected-page helpers (GCE-019).
 *
 * Every page uses the shared API and keeps an unsent draft on any error. A
 * success message is rendered only after a 2xx response with `ok !== false`.
 */

export async function fetchJSON(url, options = {}) {
  const response = await fetch(url, {
    headers: { Accept: "application/json", ...(options.headers || {}) },
    ...options,
  });
  const text = await response.text();
  let payload = null;
  try {
    payload = text ? JSON.parse(text) : {};
  } catch (error) {
    payload = { ok: false, error: `Response was not JSON (${response.status})` };
  }
  if (!response.ok || payload.ok === false) {
    const message = (payload && (payload.error || payload.message)) || `Request failed (${response.status})`;
    const error = new Error(String(message));
    error.status = response.status;
    error.payload = payload;
    throw error;
  }
  return payload;
}

export function postJSON(url, body) {
  return fetchJSON(url, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
}

export function draftKey(form, suffix) {
  return `gce-draft:${location.pathname}:${form.id || "form"}:${suffix || "default"}`;
}

export function saveDraft(form, key) {
  try {
    const values = {};
    for (const field of form.querySelectorAll("input, select, textarea")) {
      if (field.name && field.type !== "file") values[field.name] = field.value;
    }
    sessionStorage.setItem(key, JSON.stringify(values));
  } catch (error) {
    /* sessionStorage can be unavailable; never fail the page for it. */
  }
}

export function restoreDraft(form, key) {
  try {
    const raw = sessionStorage.getItem(key);
    if (!raw) return false;
    const values = JSON.parse(raw);
    let restored = false;
    for (const field of form.querySelectorAll("input, select, textarea")) {
      if (field.name && Object.prototype.hasOwnProperty.call(values, field.name)) {
        field.value = values[field.name];
        restored = true;
      }
    }
    return restored;
  } catch (error) {
    return false;
  }
}

export function clearDraft(key) {
  try { sessionStorage.removeItem(key); } catch (error) { /* ignore */ }
}

export function bindDraft(form, suffix) {
  const key = draftKey(form, suffix);
  restoreDraft(form, key);
  form.addEventListener("input", () => saveDraft(form, key));
  form.addEventListener("change", () => saveDraft(form, key));
  return key;
}

export function setAlert(node, message, kind = "error") {
  if (!node) return;
  node.textContent = message || "";
  node.dataset.kind = kind;
  node.hidden = !message;
  if (message) node.focus?.();
}

export function setBusy(node, busy) {
  if (node) node.setAttribute("aria-busy", busy ? "true" : "false");
}

export function setActionState(button, reasonNode, enabled, reason) {
  if (!button) return;
  button.disabled = !enabled;
  button.setAttribute("aria-disabled", enabled ? "false" : "true");
  if (reasonNode) {
    reasonNode.textContent = enabled ? "" : (reason || "This action is not available yet.");
    reasonNode.hidden = Boolean(enabled);
  }
  if (enabled) button.removeAttribute("title");
  else button.title = reason || "This action is not available yet.";
}

export function text(value) {
  return value === null || value === undefined ? "" : String(value);
}

export function escapeHTML(value) {
  return text(value)
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#39;");
}

export function emptyState(message) {
  const p = document.createElement("p");
  p.className = "empty-state";
  p.textContent = message;
  return p;
}

export function badge(state) {
  const span = document.createElement("span");
  const normalized = text(state || "unknown").toLowerCase();
  span.className = `state-badge state-${normalized}`;
  span.textContent = text(state || "unknown").toUpperCase();
  return span;
}

export function currentTimezone() {
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC";
  } catch (error) {
    return "UTC";
  }
}
