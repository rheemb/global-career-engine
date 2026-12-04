/**
 * label-rules.mjs - submit, continue and signup label classification for the
 * generic browser walk. Shared by browser-tools.mjs and its tests. Mirrors the
 * Python guards in src/workflow/browser_models.py (Node stays authoritative).
 */

const SUBMIT_HINTS = [
  'submit application', 'send application', 'complete application',
  'finish and submit', 'apply now', 'submit resume', 'submit',
];
const CONTINUE_HINTS = [
  'continue', 'next', 'save and continue', 'save & continue', 'proceed', 'review application', 'review',
];
export function isSubmitLabel(label, { allowEntryApply = false } = {}) {
  const t = String(label || '').toLowerCase().trim();
  // W13 (plan 10 §4 W1): the bare "Apply" control on a job-description page
  // is the flow ENTRY, not a final submission. The Python router may click it
  // only with the explicit allowEntryApply flag; every other caller keeps the
  // strict refusal.
  if (t === 'apply') return !allowEntryApply;
  // G4 session 2 (TRI/Lever live, 2026-10-11): "Apply for this job" is the
  // Lever/entry anchor text; unlike "apply now" it carries no submit hint,
  // so it never belonged in the submit class. Explicitly non-submit so the
  // mirrors in browser_models.py and the Python router agree.
  if (t === 'apply for this job' || t === 'apply for this role' || t === 'apply for this position') return false;
  // G4 session 2 (live cookie banner): consent-banner controls are never
  // submission controls — a banner dismissal must never be refused as a
  // final submit, and a banner click must never count as a fly-by submit.
  if (['dismiss', 'accept', 'accept all', 'accept all cookies', 'i accept', 'got it', 'ok', 'agree', 'allow all', 'reject all', 'deny', 'reject'].includes(t)) return false;
  // "save and continue" is a navigation control; "save and submit" (Workday's
  // final button) is NOT — only continue/next wording downgrades to continue.
  return SUBMIT_HINTS.some((h) => t === h || (t.includes(h) && !/continue|next/.test(t)));
}

// Account-creation wording is never a continue control on the generic path
// (mirrors _SIGNUP_HINTS in browser_models.py): the account step owns signup.
const SIGNUP_HINTS = ['create account', 'create an account', 'create your account', 'create workday account', 'sign up', 'sign-up', 'register', 'new user'];
// Sign-in wording is never a continue control either, even when it also says
// "continue" ("Sign In to continue"): a continue click there would submit
// credentials again, and the account step owns credential submits.
const SIGNIN_HINTS = ['sign in', 'sign-in', 'signin', 'log in', 'log-in', 'login'];

export function isContinueLabel(label) {
  const t = String(label || '').toLowerCase().trim();
  if (isSubmitLabel(t)) return false;
  if (SIGNUP_HINTS.some((hint) => t.includes(hint))) return false;
  if (SIGNIN_HINTS.some((hint) => t.includes(hint))) return false;
  return CONTINUE_HINTS.some((h) => t === h || t.includes(h));
}
