const $ = (id) => document.getElementById(id);

const state = { preview: null, facts: [], kinds: [], observed: null, factsSequence: 0, accessSequence: 0 };

function make(tag, attrs = {}, ...children) {
  const element = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs || {})) {
    if (value === null || value === undefined || value === false) continue;
    if (key === "class") element.className = value;
    else if (key === "text") element.textContent = value;
    else if (key.startsWith("on") && typeof value === "function") element.addEventListener(key.slice(2), value);
    else if (value === true) element.setAttribute(key, "");
    else element.setAttribute(key, String(value));
  }
  for (const child of children.flat()) {
    if (child === null || child === undefined) continue;
    element.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return element;
}

function badge(value) {
  const status = String(value || "unknown").toLowerCase();
  return make("span", { class: `passport-badge ${status}`, text: status.replaceAll("_", " ") });
}

async function api(path, options = {}) {
  const headers = new Headers(options.headers || {});
  const method = options.method || "GET";
  if (method !== "GET") headers.set("X-GCE-Passport-Intent", "review");
  const response = await fetch(path, {
    ...options,
    method,
    headers,
    credentials: "same-origin",
    cache: "no-store",
  });
  let payload = {};
  try {
    payload = await response.json();
  } catch {
    payload = { ok: false, error: `The server returned HTTP ${response.status}.` };
  }
  if (!response.ok || payload.ok === false) {
    const error = new Error(payload.error || `The server returned HTTP ${response.status}.`);
    error.status = response.status;
    throw error;
  }
  return payload;
}

function showAuth(message, needsAuthentication = true) {
  state.accessSequence++;
  state.factsSequence++;
  state.preview = null;
  state.facts = [];
  state.observed = null;
  finishFactsRefresh?.();
  finishFactsRefresh = null;
  $("principal").textContent = "Not authenticated";
  $("auth-title").textContent = needsAuthentication ? "Review authentication required" : "Could not check reviewer access";
  $("auth-message").textContent = message;
  $("auth-panel").hidden = false;
  $("passport-nav").hidden = true;
  $("import-panel").hidden = true;
  $("preview-panel").hidden = true;
  $("facts-panel").hidden = true;
  $("coverage-panel").hidden = true;
  $("canonical-panel").hidden = true;
  $("preview-form").reset();
  $("import-token").value = '';
  $("preview-facts").replaceChildren();
  $("facts-list").replaceChildren();
  $("facts-observed").textContent = '';
  $("coverage-counts").textContent = '';
  $("preview-status").textContent = '';
  $("preview-error").textContent = '';
  document.dispatchEvent(new CustomEvent('passport-access-lost'));
  focusPassport($("auth-title"));
}

function setStatus(element, message, isError = false) {
  element.textContent = message || "";
  element.className = isError ? "passport-error" : "passport-note";
}

function focusPassport(element) {
  if (!element) return;
  if (!element.matches('a[href], button, input, select, textarea, summary, [tabindex]')) element.tabIndex = -1;
  element.focus({ preventScroll: true });
  element.scrollIntoView({block: 'nearest'});
}

function pendingAction(button, message) {
  const label = button.textContent;
  button.disabled = true;
  button.textContent = message;
  button.setAttribute('aria-busy', 'true');
  return () => {
    button.disabled = false;
    button.textContent = label;
    button.removeAttribute('aria-busy');
  };
}

let announcementTimer;
function announcePassport(message) {
  const notice = $("passport-toast");
  notice.textContent = message;
  clearTimeout(announcementTimer);
  announcementTimer = setTimeout(() => { notice.textContent = ""; }, 6000);
}

function isPassportAuthError(error) {
  return error.status === 401 || (error.status === 503 && /authentication is not configured/i.test(error.message));
}

function factSummary(item) {
  const fact = item.fact;
  if (!fact) return null;
  const parts = [];
  parts.push(`${fact.subject} · ${fact.experience_type}`);
  if (fact.quantity !== null && fact.quantity !== undefined) {
    parts.push(`${fact.quantity} ${fact.unit || ""}`.trim());
  }
  if (Array.isArray(fact.supported_intervals) && fact.supported_intervals.length) {
    parts.push(fact.supported_intervals.map((interval) => `${interval.start || "?"}–${interval.end || "?"}`).join(", "));
  }
  parts.push(`as of ${fact.as_of || "unknown"}`);
  if (fact.conditions && Object.keys(fact.conditions).length) {
    parts.push(`scope ${JSON.stringify(fact.conditions)}`);
  }
  parts.push(`uses ${fact.allowed_uses?.length ? fact.allowed_uses.join(", ") : "none granted"}`);
  parts.push(fact.future_reuse_approved ? "future reuse allowed" : "future reuse not granted");
  parts.push(`last confirmed ${fact.last_confirmed_at || "unknown"}`);
  parts.push(`expiry ${item.latest_expires_at || "not specified"}`);
  return parts.join(" · ");
}

function proposalForm(item) {
  const form = make("form", { class: "passport-form" });
  const subject = make("input", { type: "text", maxlength: "256", required: true, placeholder: "e.g. Python" });
  const type = make("select", {},
    ["professional", "personal", "academic", "mixed", "unknown"].map((value) =>
      make("option", { value, text: value })));
  type.value = "unknown";
  const quantity = make("input", { type: "number", min: "0", step: "any", placeholder: "e.g. 3" });
  const unit = make("select", {},
    make("option", { value: "", text: "unspecified" }),
    make("option", { value: "years", text: "years" }),
    make("option", { value: "months", text: "months" }),
    make("option", { value: "hours", text: "hours" }));
  const start = make("input", { type: "text", placeholder: "2020" });
  const end = make("input", { type: "text", placeholder: "2023" });
  const asOf = make("input", { type: "text", placeholder: "ISO date/time, or leave unknown" });
  const additionalIntervals = make("textarea", {});
  const answerRefs = make("textarea", {});
  answerRefs.value = JSON.stringify(item.fact?.approved_answer_refs || []);
  const conditions = make("textarea", { placeholder: '{"country":"DE","purpose":"application"}' });
  const kind = make("select", {},
    state.kinds.map((value) =>
      make("option", { value, text: value })));
  kind.value = item.latest_kind || "EXTRACTED_UNVERIFIED_FACT";
  if (item.fact) {
    subject.value = item.fact.subject || "";
    type.value = item.fact.experience_type || "unknown";
    quantity.value = item.fact.quantity ?? "";
    unit.value = item.fact.unit || "";
    start.value = item.fact.supported_intervals?.[0]?.start || "";
    end.value = item.fact.supported_intervals?.[0]?.end || "";
    asOf.value = item.fact.as_of || "";
    conditions.value = JSON.stringify(item.fact.conditions || {});
  }
  additionalIntervals.value = JSON.stringify(item.fact?.supported_intervals?.slice(1) || []);
  const error = make("p", { class: "passport-error", role: "alert" });
  const submit = make("button", { class: "passport-button primary", type: "submit", text: "Save unverified proposal" });

  form.append(
    make("h3", { text: "Create an unverified proposal" }),
    make("p", { class: "passport-note", text: "Only enter qualifiers that the quoted source visibly supports. A correction creates a new unverified revision and requires fresh confirmation. Fact kind never grants verification or permission. Empty conditions cannot be confirmed." }),
    make("div", { class: "passport-grid" },
      make("label", { class: "passport-field" }, "Subject", subject),
      make("label", { class: "passport-field" }, "Experience type", type),
      make("label", { class: "passport-field" }, "Quantity", quantity),
      make("label", { class: "passport-field" }, "Unit", unit),
      make("label", { class: "passport-field" }, "Interval start", start),
      make("label", { class: "passport-field" }, "Interval end", end),
      make("label", { class: "passport-field" }, "As of", asOf),
      make("label", { class: "passport-field" }, "Fact kind", kind)),
    make("label", { class: "passport-field" }, "Additional intervals (JSON array)", additionalIntervals),
    make("label", { class: "passport-field" }, "Approved-answer revision references (JSON array)", answerRefs),
    make("label", { class: "passport-field" }, "Conditions (JSON object)", conditions),
    make("div", { class: "passport-actions" }, submit),
    error);

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    setStatus(error, "");
    if (submit.disabled) return;
    const done = pendingAction(submit, "Saving proposal…");
    try {
      let parsedConditions;
      try {
        parsedConditions = JSON.parse(conditions.value || "{}");
      } catch {
        throw new Error("Conditions must be a JSON object.");
      }
      if (!parsedConditions || Array.isArray(parsedConditions) || typeof parsedConditions !== "object") {
        throw new Error("Conditions must be a JSON object.");
      }
      const interval = {};
      if (start.value.trim()) interval.start = start.value.trim();
      if (end.value.trim()) interval.end = end.value.trim();
      let extraIntervals;
      try { extraIntervals = JSON.parse(additionalIntervals.value || "[]"); }
      catch { throw new Error("Additional intervals must be a JSON array."); }
      if (!Array.isArray(extraIntervals)) throw new Error("Additional intervals must be a JSON array.");
      let approvedAnswerRefs;
      try { approvedAnswerRefs = JSON.parse(answerRefs.value || "[]"); }
      catch { throw new Error("Approved-answer references must be a JSON array."); }
      if (!Array.isArray(approvedAnswerRefs)) throw new Error("Approved-answer references must be a JSON array.");
      const payload = {
        evidence_id: item.evidence_id,
        expected_revision: item.latest_revision,
        subject: subject.value.trim(),
        experience_type: type.value,
        quantity: quantity.value === "" ? null : Number(quantity.value),
        unit: unit.value || null,
        supported_intervals: [...(Object.keys(interval).length ? [interval] : []), ...extraIntervals],
        as_of: asOf.value || null,
        conditions: parsedConditions,
        kind: kind.value,
        approved_answer_refs: approvedAnswerRefs,
      };
      await api("/api/passport/experience/propose", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      await refreshAfterDecision("Unverified proposal saved.", item.evidence_id);
    } catch (err) {
      setStatus(error, err.message, true);
    } finally {
      done();
    }
  });
  return form;
}

function confirmationForm(item) {
  const form = make("form", { class: "passport-form" });
  const resume = make("input", { type: "checkbox" });
  const application = make("input", { type: "checkbox" });
  const future = make("input", { type: "checkbox" });
  const token = make("input", { class: "passport-token", type: "text", autocomplete: "off", spellcheck: "false", required: true });
  const error = make("p", { class: "passport-error", role: "alert" });
  const submit = make("button", { class: "passport-button primary", type: "submit", text: "Confirm exact revision and scope" });

  form.append(
    make("h3", { text: "Confirm this proposal" }),
    make("p", { class: "passport-note", text: "This creates a one-time, hash-bound decision receipt. It does not submit an application or authorize unrelated reuse." }),
    make("div", { class: "passport-actions" },
      make("label", { class: "passport-note" }, resume, " Resume use"),
      make("label", { class: "passport-note" }, application, " Application use"),
      make("label", { class: "passport-note" }, future, " Future reuse")),
    make("label", { class: "passport-field" }, `Type CONFIRM ${item.latest_revision}`, token),
    make("div", { class: "passport-actions" }, submit),
    error);

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    setStatus(error, "");
    if (submit.disabled) return;
    const done = pendingAction(submit, "Confirming revision…");
    try {
      const allowed = [];
      if (resume.checked) allowed.push("resume");
      if (application.checked) allowed.push("application");
      if (!allowed.length) throw new Error("Choose at least one permitted use.");
      await api("/api/passport/experience/confirm", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          evidence_id: item.evidence_id,
          expected_revision: item.latest_revision,
          allowed_uses: allowed,
          future_reuse_approved: future.checked,
          typed_token: token.value.trim(),
        }),
      });
      await refreshAfterDecision("Revision confirmed for the selected scope.", item.evidence_id);
    } catch (err) {
      setStatus(error, err.message, true);
    } finally {
      done();
    }
  });
  return form;
}

function revocationForm(item) {
  const form = make("form", { class: "passport-form" });
  const token = make("input", { class: "passport-token", type: "text", autocomplete: "off", required: true });
  const error = make("p", { class: "passport-error", role: "alert" });
  const submit = make("button", { class: "passport-button danger", type: "submit", text: "Revoke current revision" });
  form.append(make("label", { class: "passport-field" }, `Type REVOKE ${item.latest_revision}`, token), submit, error);
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (submit.disabled) return;
    setStatus(error, "");
    const done = pendingAction(submit, "Revoking revision…");
    try {
      await api("/api/passport/experience/revoke", { method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ evidence_id: item.evidence_id, expected_revision: item.latest_revision, typed_token: token.value.trim() }) });
      await refreshAfterDecision("Current revision revoked.", item.evidence_id);
    } catch (err) { setStatus(error, err.message, true); }
    finally { done(); }
  });
  return form;
}

function renderFacts(focusId = "") {
  const list = $("facts-list");
  list.replaceChildren();
  if (!state.facts.length) {
    list.append(make("div", { class: "passport-empty" },
      make("h3", { text: "No facts imported yet" }),
      make("p", {}, "Choose a PDF or DOCX to review source excerpts. ",
        make("a", { href: "#document", text: "Select a document" }))));
    return;
  }
  for (const item of state.facts) {
    const article = make("article", { class: "passport-fact", "data-evidence-id": item.evidence_id });
    article.append(
      make("header", {},
        make("div", {},
          make("h3", { text: item.evidence_id }),
          make("div", { class: "passport-meta", text: `${item.source_document} · source evidence ${item.verification_status} · fact kind ${item.latest_kind || "EXTRACTED_UNVERIFIED_FACT"}` })),
        item.fact ? badge(item.fact.status) : make("span", { class: "passport-badge new", text: "no proposal" })),
      make("blockquote", { class: "passport-quote", text: item.quote || "(no visible quote)" }));
    article.append(make("p", { class: "passport-meta", text: `Source ${item.source_span || "unknown span"} · source hash ${item.source_hash || "unknown"} · version ${item.source_version || "unknown"} · extracted ${item.extracted_at || "unknown"}` }));
    if (!item.fact) article.append(make("p", { class: "passport-meta", text: "Dates and country unknown unless supported by a reviewed proposal. Uses: none granted. Future reuse: not granted." }));

    if (item.fact) {
      article.append(make("p", { class: "passport-meta", text: factSummary(item) }));
      article.append(make("p", { class: "passport-meta", text: `revision ${item.latest_revision} · recorded by ${item.latest_actor}` }));
      if (item.blockers && item.blockers.length) {
        article.append(make("p", { class: "passport-error", text: `Cannot confirm: ${item.blockers.join("; ")}.` }));
      }
      if (item.can_confirm) article.append(confirmationForm(item));
      if (item.fact.status !== "revoked") article.append(revocationForm(item));
      const correction = make("details", {}, make("summary", { text: "Propose a correction" }));
      correction.append(proposalForm(item));
      article.append(correction);
      if (item.history && item.history.length) {
        const history = make("details", {}, make("summary", { text: "Revision history" }));
        const entries = make("ol", {});
        for (const entry of item.history) {
          entries.append(make("li", {},
            make("p", { text: `Revision ${entry.revision} · ${entry.status} · ${entry.kind} · ${entry.actor} · ${entry.created_at}` }),
            make("p", { class: "passport-meta", text: factSummary({ fact: entry.fact, latest_expires_at: entry.expires_at }) }),
            make("pre", { class: "passport-meta", text: JSON.stringify(entry.fact, null, 2) })));
        }
        history.append(entries);
        article.append(history);
      }
    } else {
      article.append(proposalForm(item));
    }
    list.append(article);
    if (item.evidence_id === focusId) focusPassport(article.querySelector('h3'));
  }
}

let finishFactsRefresh = null;

async function loadFacts(focusId = "") {
  const request = ++state.factsSequence;
  const refresh = $("refresh-facts");
  const retry = $("facts-retry");
  const wasRetry = document.activeElement === retry;
  finishFactsRefresh ??= pendingAction(refresh, "Refreshing evidence…");
  retry.hidden = true;
  $("facts-loading").hidden = Boolean(state.observed);
  $("facts-list").setAttribute('aria-busy', 'true');
  setStatus($("facts-error"), "");
  try {
    const data = await api("/api/passport/evidence");
    if (request !== state.factsSequence) return;
    state.facts = data.facts || [];
    state.kinds = data.view.fact_kinds;
    state.observed = new Date().toISOString();
    const focusedFact = document.activeElement?.closest('article.passport-fact')?.dataset.evidenceId;
    renderFacts(focusId || focusedFact);
    $("coverage-counts").textContent = `${state.facts.length} imported fact(s); ${state.facts.filter((item) => item.fact).length} current proposal/revision record(s). Source evidence status and reviewed revision status are shown separately below.`;
    $("facts-observed").textContent = `Last successful refresh: ${state.observed}`;
    setStatus($("facts-error"), "");
  } catch (error) {
    if (request !== state.factsSequence) return;
    if (isPassportAuthError(error)) { showAuth(error.message); return; }
    const suffix = state.observed ? " Previous facts and observation time retained." : " Retry to load imported facts.";
    setStatus($("facts-error"), error.message + suffix, true);
    retry.hidden = false;
    if (wasRetry) focusPassport(retry);
  } finally {
    if (request === state.factsSequence) {
      $("facts-loading").hidden = true;
      $("facts-list").setAttribute('aria-busy', 'false');
      if (wasRetry && retry.hidden) focusPassport($("coverage-title"));
      finishFactsRefresh?.();
      finishFactsRefresh = null;
    }
  }
}

async function refreshAfterDecision(message, evidenceId) {
  announcePassport(message);
  await loadFacts(evidenceId);
}

function updatePreviewSelection() {
  const rows = [...document.querySelectorAll('#preview-facts input[type="checkbox"]')];
  const eligible = rows.filter(input => !input.disabled);
  const selected = eligible.filter(input => input.checked).length;
  $("preview-selection").textContent = !eligible.length
    ? "No eligible facts. Preview another document to continue."
    : `${selected} of ${eligible.length} eligible facts selected.`;
}

function renderPreview() {
  const preview = state.preview;
  if (!preview) return;
  $("preview-banner").textContent = `${preview.facts.length} extracted fact(s) from ${preview.source_label}. Source text hash ${preview.source_hash.slice(0, 20)}… Document digest ${String(preview.document_digest || "").slice(0, 28)}…`;
  const body = $("preview-facts");
  body.replaceChildren();
  for (const [index, fact] of preview.facts.entries()) {
    const checkbox = make("input", { type: "checkbox", "data-evidence-id": fact.evidence_id,
      "aria-label": `Select fact ${index + 1}: ${fact.quote || 'No visible quote'}` });
    checkbox.checked = fact.conflict === "new";
    checkbox.disabled = fact.conflict === "conflict";
    body.append(make("tr", {},
      make("td", {}, checkbox),
      make("td", { text: fact.quote || "(no visible quote)" }),
      make("td", {}, badge(fact.verification_status)),
      make("td", {}, badge(fact.conflict))));
  }
  body.closest('table').hidden = !preview.facts.length;
  updatePreviewSelection();
  $("preview-panel").hidden = false;
  focusPassport($("preview-title"));
}

async function previewFile(event) {
  event.preventDefault();
  const file = $("document").files[0];
  if (!file) {
    setStatus($("preview-error"), "Choose one PDF or DOCX file.", true);
    return;
  }
  const button = $("preview-form").querySelector("button[type=submit]");
  if (button.disabled || $("confirm-import").disabled) return;
  const done = pendingAction(button, "Preparing preview…");
  const access = state.accessSequence;
  $("document").disabled = true;
  $("source-label").disabled = true;
  setStatus($("preview-status"), "Parsing the selected file in private staging…");
  setStatus($("preview-error"), "");
  try {
    const form = new FormData();
    form.append("file", file, file.name);
    form.append("source_label", $("source-label").value.trim());
    const preview = await api("/api/passport/imports/preview", { method: "POST", body: form });
    if (access !== state.accessSequence) return;
    state.preview = preview;
    $("import-token").value = "";
    setStatus($("import-error"), "");
    setStatus($("preview-status"), `Preview ready: ${preview.facts.length} fact(s).`);
    renderPreview();
  } catch (error) {
    if (access !== state.accessSequence) return;
    setStatus($("preview-status"), "");
    setStatus($("preview-error"), error.message, true);
    if (isPassportAuthError(error)) showAuth(error.message);
  } finally {
    $("document").disabled = false;
    $("source-label").disabled = false;
    done();
  }
}

async function confirmImport() {
  if (!state.preview) return;
  const selected = [...document.querySelectorAll("#preview-facts input[type=checkbox]:checked")]
    .map((input) => input.dataset.evidenceId);
  const button = $("confirm-import");
  if (button.disabled || $("preview-form").querySelector('button[type="submit"]').disabled) return;
  const done = pendingAction(button, "Importing selection…");
  const access = state.accessSequence;
  setStatus($("import-error"), "");
  try {
    if (!selected.length) throw new Error("Select at least one fact.");
    const result = await api("/api/passport/imports/confirm", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        preview_id: state.preview.preview_id,
        preview_hash: state.preview.preview_hash,
        selected_ids: selected,
        typed_token: $("import-token").value.trim(),
      }),
    });
    if (access !== state.accessSequence) return;
    state.preview = null;
    $("preview-panel").hidden = true;
    $("preview-form").reset();
    setStatus($("preview-status"), `${result.evidence_ids.length} fact(s) imported as ${result.status}. They remain unverified.`);
    focusPassport($("facts-title"));
    await refreshAfterDecision("Selected facts imported for review.");
  } catch (error) {
    if (access !== state.accessSequence) return;
    setStatus($("import-error"), error.message, true);
    if (isPassportAuthError(error)) showAuth(error.message);
  } finally {
    done();
  }
}

async function checkAccess({ focusOnSuccess = false } = {}) {
  const retry = $("auth-retry");
  if (retry.disabled) return;
  const done = pendingAction(retry, "Checking access…");
  $("session-loading").hidden = false;
  $("auth-panel").hidden = true;
  $("principal").textContent = "Checking reviewer access…";
  try {
    const session = await api("/api/passport/session");
    $("principal").textContent = `Verified reviewer: ${session.principal}`;
    for (const id of ["passport-nav", "import-panel", "facts-panel", "coverage-panel"]) $(id).hidden = false;
    document.dispatchEvent(new CustomEvent('passport-authenticated'));
    if (focusOnSuccess) focusPassport($("canonical-title"));
    void loadFacts();
  } catch (error) {
    showAuth(error.message, isPassportAuthError(error));
  } finally {
    $("session-loading").hidden = true;
    done();
  }
}

function boot() {
  $("preview-form").addEventListener("submit", previewFile);
  $("confirm-import").addEventListener("click", confirmImport);
  $("refresh-facts").addEventListener("click", () => loadFacts());
  $("facts-retry").addEventListener("click", () => loadFacts());
  $("auth-retry").addEventListener("click", () => checkAccess({focusOnSuccess: true}));
  $("preview-facts").addEventListener("change", updatePreviewSelection);
  $("select-new").addEventListener("click", () => {
    document.querySelectorAll("#preview-facts input[type=checkbox]").forEach((input) => {
      input.checked = !input.disabled;
    });
    updatePreviewSelection();
  });
  $("passport-main").addEventListener('click', (event) => {
    const link = event.target.closest('a[href^="#"]');
    if (!link) return;
    const target = $(link.hash.slice(1));
    if (target && !target.hidden) focusPassport(target.querySelector('h2') || target);
  });
  void checkAccess();
}

boot();
