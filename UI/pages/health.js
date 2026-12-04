import { escapeHTML, fetchJSON, setAlert, setBusy } from "/static/components/page-shell.js";

const alertNode = document.querySelector("#health-alert");
const statusNode = document.querySelector("#health-status");
const panelNode = document.querySelector("#health-panel");
const refresh = document.querySelector("#health-refresh");

function render(payload) {
  const components = payload.components || {};
  const rows = Object.entries(components).map(([name, component]) => {
    const detail = { ...component };
    delete detail.state;
    return `<tr>
      <th scope="row">${escapeHTML(name)}</th>
      <td><span class="state-badge state-${escapeHTML(String(component.state || "unknown").toLowerCase())}">${escapeHTML(String(component.state || "unknown").toUpperCase())}</span></td>
      <td><code>${escapeHTML(JSON.stringify(detail))}</code></td>
    </tr>`;
  }).join("");
  panelNode.innerHTML = `
    <div class="panel">
      <h2>Overall: <span class="state-badge state-${escapeHTML(String(payload.state || "unknown").toLowerCase())}">${escapeHTML(String(payload.state || "unknown").toUpperCase())}</span></h2>
      <p class="muted">Checked ${escapeHTML(payload.checked_at || "unknown")}. A degraded component is visible here even when the UI is reachable.</p>
      <table class="data-table" aria-label="Component health">
        <thead><tr><th>Component</th><th>State</th><th>Evidence</th></tr></thead>
        <tbody>${rows}</tbody>
      </table>
    </div>
  `;
}

async function load() {
  setAlert(alertNode, "");
  setAlert(statusNode, "Checking components…", "info");
  setBusy(panelNode, true);
  try {
    const payload = await fetchJSON("/api/health/components");
    render(payload);
    setAlert(statusNode, `Health checked at ${payload.checked_at || "unknown"}.`, "success");
  } catch (error) {
    setAlert(alertNode, `${error.message} No success state is shown.`);
  } finally {
    setBusy(panelNode, false);
  }
}

refresh.addEventListener("click", load);
load();
