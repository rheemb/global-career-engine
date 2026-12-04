import {
  bindDraft, escapeHTML, fetchJSON, setAlert, setBusy,
} from "/static/components/page-shell.js";

const alertNode = document.querySelector("#receipts-alert");
const statusNode = document.querySelector("#receipts-status");
const panelNode = document.querySelector("#receipts-panel");
const workflowInput = document.querySelector("#workflow-id");
const lookupForm = document.querySelector("#lookup-form");

function render(payload) {
  const receipts = payload.receipts || [];
  const submissions = payload.submissions || [];
  const history = (payload.outcomes && payload.outcomes.history) || [];
  const claim = payload.submission_claim;
  panelNode.innerHTML = `
    <div class="panel">
      <h2>Claim</h2>
      ${claim ? `
        <p><strong>${escapeHTML(claim.label)}</strong></p>
        <p class="muted">Kind ${escapeHTML(claim.kind)} · verified external ${claim.verified_external ? "yes" : "no"}</p>
        ${claim.attestation ? `<p class="muted">Attestation: ${escapeHTML(claim.attestation)}</p>` : ""}
        ${claim.confirmation_ref ? `<p class="mono">confirmation ${escapeHTML(claim.confirmation_ref)}</p>` : ""}
      ` : '<p class="empty-state">No submission claim recorded.</p>'}
    </div>
    <div class="panel">
      <h2>Receipts</h2>
      ${receipts.length ? `<ul class="record-list">${receipts.map((row) => `
        <li><strong>${escapeHTML(row.action || "action")}</strong> <span class="state-badge">${escapeHTML(row.status || "unknown")}</span><br>
        <span class="muted">${escapeHTML(row.receipt_id || "")} · ${escapeHTML(row.created_at || "")}</span>
        ${row.confirmation_ref ? `<br><span class="mono">${escapeHTML(row.confirmation_ref)}</span>` : ""}</li>`).join("")}</ul>`
        : '<p class="empty-state">No receipts recorded.</p>'}
    </div>
    <div class="panel">
      <h2>Submissions</h2>
      ${submissions.length ? `<ul class="record-list">${submissions.map((row) => `
        <li><strong>${escapeHTML(row.status || "unknown")}</strong> <span class="muted">${escapeHTML(row.submission_id || "")}</span></li>`).join("")}</ul>`
        : '<p class="empty-state">No submission records.</p>'}
    </div>
    <div class="panel">
      <h2>Outcome history</h2>
      ${history.length ? `<ul class="record-list">${history.map((row) => `
        <li><strong>${escapeHTML(row.state)}</strong> <span class="muted">${escapeHTML(row.occurred_at)}</span>${row.note ? `<br>${escapeHTML(row.note)}` : ""}</li>`).join("")}</ul>`
        : '<p class="empty-state">No outcome events.</p>'}
    </div>
    ${payload.requires_reconciliation ? '<p class="alert" role="alert">A submission is uncertain; reconcile before any retry.</p>' : ""}
  `;
}

async function load() {
  const workflowId = workflowInput.value.trim();
  if (!workflowId) {
    setAlert(alertNode, "Enter a workflow id first. Your draft was kept.");
    workflowInput.focus();
    return;
  }
  setAlert(alertNode, "");
  setAlert(statusNode, "Loading…", "info");
  setBusy(panelNode, true);
  try {
    const payload = await fetchJSON(`/api/workflows/${encodeURIComponent(workflowId)}/receipts`);
    render(payload);
    setAlert(statusNode, "Receipts loaded from the durable record.", "success");
  } catch (error) {
    setAlert(alertNode, `${error.message} Your draft was kept.`);
  } finally {
    setBusy(panelNode, false);
  }
}

bindDraft(lookupForm, "receipts");
lookupForm.addEventListener("submit", (event) => {
  event.preventDefault();
  load();
});
