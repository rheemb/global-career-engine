import {
  bindDraft, currentTimezone, escapeHTML, fetchJSON, postJSON, setActionState, setAlert, setBusy,
} from "/static/components/page-shell.js";

const alertNode = document.querySelector("#tracking-alert");
const statusNode = document.querySelector("#tracking-status");
const panelNode = document.querySelector("#tracking-panel");
const workflowInput = document.querySelector("#workflow-id");
const lookupForm = document.querySelector("#lookup-form");

const state = { workflowId: "", updatedAt: "", projection: null };
let loadSequence = 0;

const actions = [
  ["#stage-submit", "#stage-reason"],
  ["#outcome-submit", "#outcome-reason"],
  ["#contact-submit", "#contact-reason"],
  ["#note-submit", "#note-reason"],
  ["#reminder-submit", "#reminder-reason"],
  ["#claim-submit", "#claim-reason"],
];

function setActionsEnabled(enabled) {
  for (const [buttonSelector, reasonSelector] of actions) {
    setActionState(
      document.querySelector(buttonSelector),
      document.querySelector(reasonSelector),
      enabled,
      "Load a workflow to enable this action.",
    );
  }
}

function list(items, render) {
  if (!items || !items.length) return '<p class="empty-state">None recorded.</p>';
  return `<ul class="record-list">${items.map(render).join("")}</ul>`;
}

function renderProjection() {
  const projection = state.projection;
  if (!projection) {
    panelNode.innerHTML = '<div class="panel"><p class="empty-state">No projection loaded yet.</p></div>';
    return;
  }
  const workflow = projection.workflow || {};
  const outcome = projection.outcome || {};
  const submission = projection.submission;
  panelNode.innerHTML = `
    <div class="panel">
      <h2>Separate axes</h2>
      <div class="axis-grid">
        <div><span class="eyebrow">Workflow</span><p><span class="state-badge">${escapeHTML(workflow.stage || "UNSET")}</span></p></div>
        <div><span class="eyebrow">Outcome</span><p><span class="state-badge">${escapeHTML(outcome.state || "unknown")}</span></p></div>
      </div>
      <p class="muted">An outcome change never rewrites the workflow axis.</p>
    </div>
    <div class="panel">
      <h2>Submission claim</h2>
      ${submission ? `
        <p><strong>${escapeHTML(submission.label)}</strong></p>
        <p class="muted">Kind: ${escapeHTML(submission.kind)} · verified external: ${submission.verified_external ? "yes" : "no"}</p>
        ${submission.confirmation_ref ? `<p class="mono">confirmation ${escapeHTML(submission.confirmation_ref)}</p>` : ""}
      ` : '<p class="empty-state">No submission claim recorded. Nothing on this page implies a submission.</p>'}
    </div>
    <div class="panel">
      <h2>Contacts</h2>
      ${list(projection.contacts, (contact) => `<li><strong>${escapeHTML(contact.name)}</strong> <span class="muted">${escapeHTML(contact.role)} ${escapeHTML(contact.company)}</span><br><span class="mono">${escapeHTML(contact.email)}</span></li>`)}
    </div>
    <div class="panel">
      <h2>Notes</h2>
      ${list(projection.notes, (note) => `<li>${escapeHTML(note.text)} <span class="muted">${escapeHTML(note.recorded_at)}</span></li>`)}
    </div>
    <div class="panel">
      <h2>Reminders — manual only</h2>
      ${list(projection.reminders, (reminder) => `<li><strong>${escapeHTML(reminder.label || reminder.reminder_id)}</strong> <span class="state-badge">${escapeHTML(reminder.state)}</span><br><span class="muted">${escapeHTML(reminder.due_at_local || reminder.due_at_utc)} ${escapeHTML(reminder.timezone)} · delivery ${escapeHTML(reminder.delivery)}</span></li>`)}
    </div>
    <div class="panel">
      <h2>Archived material and answers</h2>
      ${list(projection.materials, (row) => `<li>${escapeHTML(row.kind)} <span class="mono">${escapeHTML(row.digest)}</span></li>`)}
      ${list(projection.answer_archives, (row) => `<li>plan ${escapeHTML(row.plan_id)} · ${escapeHTML(row.count)} answers <span class="mono">${escapeHTML(row.answers_digest)}</span></li>`)}
    </div>
  `;
}

async function loadProjection() {
  const workflowId = workflowInput.value.trim();
  const sequence = ++loadSequence;
  state.workflowId = "";
  state.projection = null;
  setActionsEnabled(false);
  renderProjection();
  if (!workflowId) {
    setAlert(alertNode, "Enter a workflow id first. Your draft was kept.");
    workflowInput.focus();
    return;
  }
  setAlert(alertNode, "");
  setAlert(statusNode, "Loading…", "info");
  setBusy(panelNode, true);
  try {
    const payload = await fetchJSON(`/api/workflows/${encodeURIComponent(workflowId)}/tracking`);
    if (sequence !== loadSequence || workflowId !== workflowInput.value.trim()) return;
    state.workflowId = workflowId;
    state.updatedAt = payload.tracking_revision;
    state.projection = payload.projection;
    renderProjection();
    setActionsEnabled(true);
    setAlert(statusNode, "Projection loaded from the durable event ledger.", "success");
  } catch (error) {
    if (sequence !== loadSequence) return;
    state.workflowId = "";
    state.projection = null;
    setActionsEnabled(false);
    renderProjection();
    setAlert(alertNode, `${error.message} Your draft was kept.`);
  } finally {
    if (sequence === loadSequence) setBusy(panelNode, false);
  }
}

async function submitTracking(kind, payload, successMessage) {
  if (!state.workflowId || state.workflowId !== workflowInput.value.trim()) {
    setAlert(alertNode, "Load a workflow first. Your draft was kept.");
    return;
  }
  setAlert(alertNode, "");
  const workflowId = state.workflowId;
  const sequence = loadSequence;
  try {
    const result = await postJSON(`/api/workflows/${encodeURIComponent(workflowId)}/tracking`, {
      kind,
      ...payload,
      expected_revision: state.updatedAt,
    });
    if (sequence !== loadSequence || workflowId !== workflowInput.value.trim()) return;
    state.updatedAt = result.tracking_revision;
    state.projection = result.projection;
    renderProjection();
    setAlert(statusNode, successMessage, "success");
  } catch (error) {
    if (sequence !== loadSequence || workflowId !== workflowInput.value.trim()) return;
    // The form is deliberately not reset: the operator keeps the draft and the
    // failure is explicit, including a stale 409.
    setAlert(alertNode, `${error.message} Your draft was kept.`);
  }
}

// Draft restoration happens before any fetch, so a reload or error never
// silently discards what the operator typed.
for (const form of document.querySelectorAll("form")) bindDraft(form, "tracking");
const timezoneInput = document.querySelector("#reminder-form [name=timezone]");
if (!timezoneInput.value) timezoneInput.value = currentTimezone() || "UTC";
setActionsEnabled(false);
renderProjection();

lookupForm.addEventListener("submit", (event) => {
  event.preventDefault();
  loadProjection();
});

document.querySelector("#stage-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  submitTracking("stage", { stage: form.stage.value, note: form.note.value }, "Stage recorded.");
});

document.querySelector("#outcome-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  submitTracking("outcome", { outcome: form.outcome.value, note: form.note.value }, "Outcome recorded separately from workflow state.");
});

document.querySelector("#contact-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  submitTracking("contact", {
    contact_id: form.contact_id.value,
    name: form.name.value,
    email: form.email.value,
    role: form.role.value,
    company: form.company.value,
  }, "Contact recorded.");
});

document.querySelector("#note-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const text = event.currentTarget.note_text.value;
  if (!text.trim()) {
    setAlert(alertNode, "Enter a note first. Your draft was kept.");
    return;
  }
  submitTracking("note", { text }, "Note recorded.");
});

document.querySelector("#reminder-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  submitTracking("reminder", {
    reminder_id: form.reminder_id.value,
    label: form.label.value,
    due_at: form.due_at.value,
    timezone: form.timezone.value,
  }, "Reminder intent recorded (pending outbox; nothing sent).");
});

document.querySelector("#claim-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const attestation = event.currentTarget.attestation.value;
  if (!attestation.trim()) {
    setAlert(alertNode, "Write the manual attestation first. Your draft was kept.");
    return;
  }
  submitTracking("submission_claim", { manual_attestation: attestation },
    "Manual attestation recorded and labelled as unverified.");
});
