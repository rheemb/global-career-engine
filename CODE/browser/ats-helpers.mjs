/**
 * Shared, deterministic ATS helpers (W12) — imported by browser-tools.mjs and
 * application-executor.mjs. No DOM access here: pure functions over field
 * metadata so both entries (and unit tests) agree on one classification.
 *
 * Safety posture (plan 10 §5): the resume slot is the ONLY slot an approved
 * resume ever goes to; cover-letter/other slots and incompatible accept
 * filters become honest Needs Input on the Python side. No LLM anywhere.
 */

/** Label/name markers for the resume slot (case-insensitive substring). */
const RESUME_MARKERS = [
  'resume',
  'cv',
  'curriculum vitae',
  'c.v.',
];

/** Markers for the cover-letter slot. */
const COVER_LETTER_MARKERS = [
  'cover letter',
  'coverletter',
  'cover-letter',
  'motivation letter',
  'motivation',
];

/** Extensions accepted for a PDF artifact. */
const PDF_EXTENSIONS = ['.pdf', '.pdf,', 'application/pdf'];

/**
 * Classify a file-upload control from its metadata.
 * @param {{label?: string, name?: string, accept?: string, ariaLabel?: string}} meta
 * @returns {{kind: 'resume'|'cover_letter'|'other', slot_confidence: 'high'|'low', accept: string, pdf_compatible: boolean}}
 */
export function classify_file_control(meta = {}) {
  const label = String(meta.label || '').toLowerCase();
  const name = String(meta.name || '').toLowerCase();
  const aria = String(meta.ariaLabel || '').toLowerCase();
  const accept = String(meta.accept || '').trim();
  const hay = ` ${label} ${name} ${aria} `;

  const sharedResumeSlot = text => {
    const roles=String(text||'').toLowerCase().replace(/^heading\s*:\s*/,'').split(/[/|]/).map(t=>t.trim());
    return roles.some(t=>['resume','cv','curriculum vitae','c.v.'].includes(t))
      && roles.some(t=>['cover letter','other attachments'].includes(t));
  };
  let kind = 'other';
  // Cover-letter markers are checked first: "cover letter for your CV" names
  // the letter slot, not the resume slot.
  if ([label,name,aria].some(sharedResumeSlot)) {
    kind = 'resume';
  } else if (COVER_LETTER_MARKERS.some((m) => hay.includes(m))) {
    kind = 'cover_letter';
  } else if (RESUME_MARKERS.some((m) => hay.includes(m))) {
    kind = 'resume';
  }
  // Slot context (nearest ancestor text, most-local-first): Workday-style
  // pickers carry no label/name/aria at all — only the section wording
  // ("Resume", "Attach your CV") can name the slot. First part containing a
  // marker wins, so the most local text decides between resume/cover-letter
  // even when a wider ancestor mentions both.
  if (kind === 'other') {
    const parts = Array.isArray(meta.contextParts) ? meta.contextParts : [];
    for (const part of parts) {
      const hayP = ` ${String(part || '').toLowerCase()} `;
      if (sharedResumeSlot(part)) {
        kind = 'resume';
        break;
      }
      if (COVER_LETTER_MARKERS.some((m) => hayP.includes(m))) {
        kind = 'cover_letter';
        break;
      }
      if (RESUME_MARKERS.some((m) => hayP.includes(m))) {
        kind = 'resume';
        break;
      }
    }
  }
  const markerHit = kind !== 'other';
  // Bare "upload a file" / "attach" with no slot marker is a low-confidence
  // classification; the Python policy treats low-confidence non-resume slots
  // as Needs Input, never as the resume slot.
  const slot_confidence = markerHit ? 'high' : 'low';

  // PDF compatibility: an empty accept means "any file" per HTML semantics.
  let pdf_compatible = true;
  if (accept) {
    pdf_compatible = PDF_EXTENSIONS.some((ext) => accept.toLowerCase().includes(ext.trim().toLowerCase()));
  }

  return { kind, slot_confidence, accept, pdf_compatible };
}

/**
 * Does the echoed filename (chip / parsed name) match the uploaded basename?
 * Case-insensitive basename comparison (plan 10 §5; Q3: basename only).
 */
export function echo_matches(echoedName, uploadedPath) {
  if (!echoedName || !uploadedPath) return null; // null = page exposes no echo
  const echoBase = String(echoedName).split(/[\\/]/).pop().trim().toLowerCase();
  const fileBase = String(uploadedPath).split(/[\\/]/).pop().trim().toLowerCase();
  if (!echoBase || !fileBase) return null;
  return echoBase === fileBase || echoBase.includes(fileBase.replace(/\.[^.]+$/, ''));
}

/** Generic submit-confirmation markers (Q2: adapter markers win, this falls back). */
const CONFIRMATION_FALLBACK = /(application| candidacy | profile ).*(submitted|received)|thank you|thanks for applying|we (have |')?received your/i;

/**
 * Match a confirmation signal in page text.
 * @param {string[]} texts visible headline/body snippets
 * @param {RegExp[]} [adapterMarkers] adapter-specific markers first
 * @returns {{matched: boolean, text: string}}
 */
export function match_confirmation(texts, adapterMarkers = []) {
  for (const text of texts || []) {
    for (const marker of adapterMarkers || []) {
      if (marker instanceof RegExp && marker.test(text)) return { matched: true, text: String(text).slice(0, 300) };
    }
  }
  for (const text of texts || []) {
    if (CONFIRMATION_FALLBACK.test(text)) return { matched: true, text: String(text).slice(0, 300) };
  }
  return { matched: false, text: String((texts || [])[0] || '').slice(0, 300) };
}

/** Test-only hook: nothing else imports these. */
export const __internals = { RESUME_MARKERS, COVER_LETTER_MARKERS, CONFIRMATION_FALLBACK };
