import { bindDraft, escapeHTML, fetchJSON, setAlert, setBusy } from "/static/components/page-shell.js";

const form = document.querySelector("#match-form");
const result = document.querySelector("#match-result");
const alert = document.querySelector("#match-alert");
bindDraft(form, "match");

let request = 0;
form.addEventListener("submit", async (event) => {
  event.preventDefault();
  const id = form.elements.workflow_id.value.trim();
  const sequence = ++request;
  result.textContent = "Loading assessment…";
  setAlert(alert, "");
  setBusy(result, true);
  try {
    const assessment = await fetchJSON(`/api/workflows/${encodeURIComponent(id)}/match`);
    if (sequence !== request) return;
    if (!assessment.reusable) {
      result.textContent = "This assessment is out of date or could not be verified.";
      return;
    }
    const rows = assessment.explanations.map((item) =>
      `<li><strong>${escapeHTML(item.requirement)}</strong> · ${escapeHTML(item.label)}
        <p>${escapeHTML(item.reason)}</p>
        <p>Evidence: ${escapeHTML(item.fact_refs.join(", ") || "No verified reference")}</p></li>`);
    result.innerHTML = `<h2>${escapeHTML(assessment.eligibility)}</h2>
      <p>Coverage: ${escapeHTML(String(Math.round(assessment.coverage * 100)))}%</p>
      <p>Job revision: ${escapeHTML(assessment.revision.job_revision_id)}</p><ul>${rows.join("")}</ul>`;
  } catch (error) {
    if (sequence !== request) return;
    result.textContent = "";
    setAlert(alert, error.message);
  } finally {
    if (sequence === request) setBusy(result, false);
  }
});
