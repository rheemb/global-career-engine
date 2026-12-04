# Workday behavior contract and regression gate

This is the maintenance contract for the shared Workday application path. It
describes observable behavior to preserve, not a promise that every live tenant
has been exercised. Chronological findings and live blockers belong in
`workday_account_access_plan.md` (especially 10w, 10x and the later audit).

## Expected behavior

| Area | Must keep working | Primary coverage |
|---|---|---|
| Employer history | Pfizer employment/services wording and Pax8 employer/affiliate wording map to `prior_employment`, using the operator-approved **No**. Conditional manager-email text must not turn the question into an email field. | `test_workday_answer_reuse.py`, `test_application_flow.py` |
| Meaning boundaries | Skills/years, relatives, dates, another employer, and negated questions do not inherit that No, even if a model misclassifies them. An unavailable No choice stays actionable. | `test_workday_answer_reuse.py` |
| Saved facts | Workflow-specific human answers retain priority; approved scoped vault facts outrank parsed defaults. No answer is manufactured when a category lacks approved data. | `test_workday_answer_reuse.py`, `test_w5_answer_vault.py`, `test_w23g_human_answers.py` |
| History data foundations | Stable record IDs/provenance, nullable current-role status and literal GPA/scale preserve legacy payloads. Extraction does not imply human approval; absent education is not “no education.” | `test_step8_preparation.py`, `test_resume_employment.py` |
| Corrected human answers and uploads | The latest durable correction wins; supersede only same-workflow/same-field cards while retaining history. Empty labels never match arbitrary saved text. Uploads always delegate to the artifact provider, never recruiting-source replay. Extended-question replay requires a full prefix, not half a shared question. | `test_w23g_human_answers.py` |
| Country scope | A legacy US workflow can reuse US-scoped names/phone code. An EU region alone does not become Germany. Other destination/profile scopes stay isolated. | `test_workday_answer_reuse.py`, `test_w5_answer_vault.py` |
| Semantic fallback | Deterministic mappings first; model returns category/confidence only. Missing facts, low confidence, sensitive labels, errors and exhausted budget stay manual. Cached repeated labels do not cause repeated calls. Meaning classification does not enable model choice selection. | `test_workday_answer_reuse.py`, `test_w6_portal_applier.py` |
| Ordinary inputs | Name, phone and postal fields cannot consume a neighboring popup; actual values read back after filling. | `WorkdayAnswerReuseTests` in `test_browser_tools_live.py` |
| Radio questions | Select a unique exact option in the source question, including visible labels around hidden native inputs. No is not Notifications. Identically labelled options across questions remain independent. Verify checked state; a rejected selection is not success. | `WorkdayAnswerReuseTests` |
| Country/State lists | Owned popup, bounded completeness proof, stable inventory and exact committed value. Partial, recycled, lazy-growing or stale neighboring lists do not become complete by count/overflow alone. | `WorkdayCountryScrollTests` and other select fixtures in `test_browser_tools_live.py` |
| Recruiting source | LinkedIn source is not LinkedIn profile URL. Preserve exact/unique source matching and abstention; never substitute a Careers website. A keyboard-only source can commit even when the unfiltered categories omit it. Require the exact committed pill, reject a containing-but-different label, and preserve an already selected pill. | `HowHeardSourceMatchTests` in `test_application_flow.py`, `WorkdayPromptOptionsTests` and Workday typeahead fixtures |
| Needs Input | Resolution is not actuation. Clear only the corresponding non-sensitive card after fresh ownership/read-back; a changed frame, failed value, conflicting human answer or sensitive choice cannot be silently reconciled. Preserve historical human answers. Commit failures remain actionable. | `test_workday_answer_reuse.py`, `test_astra_g2.py`, `test_astra_g2_ui.py` |
| Account access | Credential ownership/read-back, bounded polling, at most one credential submit per run, durable creation uncertainty and lockout stops remain intact. A saved cookie file alone is not authenticated access. | `test_account_access.py`, `test_account_access_matrix.py`, `test_workday_flow.py` |
| Post-auth redirect | Accept the exact same-job manual URL and its observed canonical `/apply` form only on the same HTTPS Workday origin/career site/posting. Re-observe the page; reject other jobs, hosts, login/userHome and autofill routes. Never resubmit credentials to recover from canonicalization. | `test_workday_flow.py` |
| Asynchronous uploads | Workday may clear its native picker after selection. Require a new exact-filename success in its own upload widget; old/neighbor successes and pending rows are not proof. The hidden chooser must inject once. Pending/unverified items must not trigger another upload. | `WorkdayUploadAcknowledgementTests` in `test_browser_tools_live.py`, `test_file_control.py` |
| Saved attachment replay | Inspect owned successful file rows independently of Delete wording and picker presence. Preserve one exact approved PDF only with same-workflow digest/attachment provenance. Duplicate, incompatible, incomplete, pending or unproven saved inventories stop without upload. A known approved file can identify its existing widget when the full widget no longer exposes a slot label/picker; it cannot authorize writing into an unknown slot. Explicit duplicate recovery binds an opaque DOM-owner reference, exact filename, successful rows and expected count; keeps the last copy and never selects a history Delete by index. | `test_step8_audit.py`, `WorkdayUploadAcknowledgementTests` |
| Preparation boundary | Preparation never invokes final submission. Duplicate/session evidence and final Review are independently observed; resolving a card or generating a PDF is not a completed application. | `test_workday_duplicate.py`, `test_application_browser_agent.py`, authorization/release tests in the full suite |
| Draft preflight | Use the exact target row/status, including dated status cells. Not Submitted can resume; other-row submission text, loading rows or incomplete target absence cannot grant clearance. Recheck after authentication before candidate/history/upload actions and preserve the active application tab. | `test_step8_preparation.py`, `test_workday_duplicate.py`, `WorkdayApplicationsSnapshotTests` |
| Requiredness/collection | SVG links/icons cannot erase the form inventory. A control's explicit required star is recognized even without native required metadata. | `WorkdayApplicationsSnapshotTests` |
| Work Experience / Education (Step 8 8A) | Only human-approved facts are written or used to add cards; extracted values are matching hints. Cards match by employer+title or institution (never index); duplicate or unmatched non-blank cards block without mutation. Adds are section-scoped; existing correct values are preserved; conflicts ask instead of overwriting. Year-only dates, empty end dates, degree upgrades, GPA conversion and school substitution are never inferred. Replay is exact per record. Absent sections are a clean no-op. | `test_workday_history.py`, `WorkdayExperienceTests` and `WorkdayHistoryCardsTests` in `test_browser_tools_live.py`, `MultiStepTests` in `test_application_browser_agent.py` |
| Questionnaire page context (Step 8 8B) | Identically worded questions on different questionnaire pages (same URL/title, "1 of 2" vs "2 of 2" counters, or a field-set change) keep distinct persisted rows and never share a workflow's page-bound human answer; every production capture (normal, draft, batch, validation) persists the observed context; fill/attempt bookkeeping is page-scoped so later identical questions are filled, not skipped; page-bound human answers never enter the global profile merge and plan relinking never resolves another page's unanswered question; legacy contextless rows and ids keep replaying unchanged; a parent answer revealing a field never recomputes the page context, including on reopen with the child already visible; the walk stops before Voluntary Disclosures / Self-Identification with honest needs, without filling those pages and without any submission click. | `test_step8_phase8b.py` (gate FOCUSED), `WorkdayAdaptivePageTests` in `test_browser_tools_live.py` |
| Resume provenance | Normal worker preparation requires current approved tailored-version/approval/PDF-byte binding. Bound artifacts and plan snapshots retain that identity; regeneration preserves previous bytes and changed bindings receive distinct references. | `test_step8_preparation.py`, `test_resume_artifacts.py` |
| Disclosures and Review boundary (Step 8 8C) | Active-content evidence decides the section; sidebar headings never establish Review or disclosures. 8B-only runs retain the disclosure stop. Authorized 8C runs use explicit sensitive choices, exact offered options, application-bound consent/signatures and verified actuators. Ordinary names, saved identity answers and semantic mappings never authorize signing. Review requires current values/checked states, available validation evidence and no unresolved required questions. Page-bound human answers stay isolated; independently reusable facts keep their policy. Conditional hiding re-observes before stale sibling actuation and retains history. Reopen reconciliation binds URL, heading and counter; ambiguous navigation stops. The normal worker stays 8B-only unless `GCE_INCLUDE_DISCLOSURES=1`. Submission is never actuated. | `test_step8_phase8c.py`, `test_step8_phase8c_review.py`, `test_step8_audit.py`, `WorkdayDisclosureTests`, `WorkdayAuditTests` (all in the focused gate) |

## One-command verification

From the repository root:

```powershell
python scripts/check_workday_regressions.py
python scripts/check_workday_regressions.py --full
```

The runner syntax-checks the shared Node tools, runs the selected tests in fresh
processes, and refuses a green result if required Chromium tests were skipped or
not collected. `--full` runs the whole test directory. Live-model feature flags
are disabled only in the test subprocess; dedicated tests inject models and
enable individual paths explicitly. The local `.env` is not edited by this gate.
No employer portal, live credential, production workflow or real mailbox is
needed for these regression checks. Install project dependencies and the local
Playwright browser dependencies as described in `RUNBOOK.md` first.

## Rules for future changes

1. Add the failing wording/widget/ownership case to an existing test matrix or
   fixture, with synthetic values. Avoid adding a parallel tenant-specific flow.
2. Fix the narrowest shared layer. An answer-category bug is not a reason to
   relax popup ownership or option completeness; a widget bug is not a reason
   to fabricate an answer or modify the owner's vault.
3. Run the focused gate, then the full gate before a shared-runtime checkpoint.
   Retain useful previous cases. Counts may grow; passing behavior is the contract.
4. Review staged paths and secrets. Confirm the checkpoint includes imports,
   SQL migrations and fixtures required by its tests. A green dirty working tree
   is not enough if the staged/committed tree cannot run independently.
5. Record commands, failures/fixes and final results in the plan. Keep hermetic
   evidence, real-model classification evidence, and live portal evidence distinct.
6. Live fills are a separate authorized check, requiring a currently authenticated
   session and a meaningful duplicate check. A login wall is a blocker, not an
   empty applications list. Stop before submission unless separately authorized.

## Answer-policy review corrections (2026-10-20)

The active answer layer must also preserve these boundaries:

- Unknown destination countries cannot consume US profile-wide immigration
  facts. Tests aimed at US-only behavior must establish the US scope explicitly.
- Durable current-workflow human answers precede approved scoped vault facts,
  which precede stale reusable profile snapshots. Model option caches are not
  human approval and cannot supply facts or override corrections.
- Government disclosure reuse requires exact country/jurisdiction, subject
  (applicant/family) and time scope. Legacy broad scalar rows stay unresolved;
  exact workflow/page human replay works, without broad-prefix or unscoped
  cross-workflow replay. Phase 3 now stores explicitly approved structured scopes;
  unrecognized jurisdiction/intent stays unresolved rather than migrating legacy scalars.
- A valid offered label and fact reference do not prove factual support.
  Formatting requires the supplied fact value or an explicitly approved alias.
  Generic substring matching, invented equivalence, opposite-fact repair and
  fallback to model choice are forbidden. Sensitive purpose consent/signatures
  retain their explicit human-decision policy before every optional model path.
- Actual prompt/JSON Schema assets are loaded and independently enforced.
  Missing/malformed assets leave an observable configuration failure. Duplicate
  field IDs, wrong types, unknown refs and scope conflicts cannot reach a fill.
- One persistent formatter per resolver owns cache and call budget. Scope,
  workflow/page, current facts/aliases, complete options and format constraints
  are cache identity. Rejections, failures and abstentions must also be cached.

`test_answer_formatter.py`, `test_answer_policy_pack.py` and
`test_answer_policy_review_regressions.py` are now in the focused gate. See
streamlining-plan section 12 for precise runtime integration limits. Scalar
helper unit coverage does not establish arbitrary scalar-widget integration,
and no local pass establishes live saved-value or Review acceptance.

### Phase 3 learning boundary

`test_answer_learning.py` is registered in the focused gate. Scoped facts point
to durable approved human answers; meaning caches contain no applicant values or
approval authority. Country/profile/subject/time/jurisdiction/relationship and
applicable employer/workflow/page/purpose boundaries, current options, explicit
aliases, expiry and revocation are checked before reuse. Rejected scope cannot
be overridden by optional page-model fallback. Corrections preserve history and
superseded IDs cannot revive old answers. Web/Telegram use the same category
permission, promotion status and fact store.

Native portal observations are candidates only. Approval requires explicit human
authorship/saved-readback confirmation and independently matching fresh-session
ownership/page/fieldset/options/value evidence. Metadata-only or prefilled values
cannot approve themselves; credentials, verification and upload controls are
excluded. Service seams do not navigate, Save or submit, and do not discover an
unattached external browser. See `workday_answer_learning_phase3_handoff.md`.
Final targeted verification: **447 passed**, including 41 Phase 3 cases and
fresh Python replay. Integrated focused/full gates and live validation remain
Phase 4; preceding Phase 1/2 gate counts are historical for their source state.

## Cross-phase audit

The current [8A–8C audit](workday_step8_audit.md) is authoritative for local
implementation status. History completion rechecks every value written during
the run; current radio/checkbox/toggle state and exact text matter at Review.
Active-content headings exclude navigation/sidebar chrome. Reopen identity binds
URL, heading and counter, including durable anchors and bounded legacy hash proof.
Signature decisions have distinct question identity and cannot inherit ordinary
name answers or semantic-mapping approval. Repeated independently approved
profile/vault facts retain their existing policy. Ambiguous navigation stops;
unavailable validation evidence never proves Review. These cases are maintained
in `test_step8_audit.py` and `WorkdayAuditTests`; actual fresh Python-process answer
replay and fresh browser-tool-process history save/reopen are exercised locally.

## Current live boundary

Work-log **10au** supersedes the following historical snapshots. Pfizer normal
production preparation now reports `review_verified=true` on actual Review;
six employment and one education record match with zero writes/Adds. After the
separately authorized duplicate-PDF recovery, fresh processes verified unchanged
history content, one successful approved PDF and zero validation issues; normal
replay preserved it and returned to verified Review. A later final-source replay
lost Pfizer authentication after a portal timeout. Current Pfizer/Pax8 access,
final gates and remaining tenants are open. Node Continue must recognize content-owned read-only
Review summaries while retaining the editable/sidebar traps; the existing
Chromium Review-summary case now exercises Continue, not just classification.

An obsolete unanswered record-scoped Field of Study mismatch may be superseded
only after current owned optional-blank observation and an explicit matching
workflow/record omission. Required/populated controls, different records or
workflows, and human-owned conflicting cards remain actionable. Standing
`terms_receipt_acknowledgment` reuse requires an explicitly saved human vault
choice and receipt-only meaning; no profile/country seed, mapping, agreement,
certification, signature, negation or mixed-label act may inherit it. Tests live
in `test_step8_audit.py` and `test_step8_phase8c.py`. Final-state gate results
will be recorded chronologically when complete.

The supervised Pfizer trial reached the actual Review page; chronological
entries 10an–10ar supersede the historical snapshot below. Live-discovered
placeholder catalogs, owned-popup/combobox safety, split dates, explicit workflow
corrections, guarded standing-answer semantics and upload-success validation
have maintained tests and shared fixes. Latest checkpoint gates: **619 focused
passed / 1923 full passed, 2 skipped**, with required Chromium executed; see
work-log entry 10as for verification. Production Review verification and clean save/reopen
remain blocked by read-only-summary ownership, late-loading history/card
duplication and populated-label page-context drift. The cross-tenant trial is
not complete; no final submission was actuated.

Automatic existing-account sign-in has now passed with one credential submit,
an independently authenticated My Applications view, and a saved session.
R-102283's row is **Not Submitted**. LinkedIn/No were verified, the portal
accepted My Information Save and Continue, and the approved same-workflow PDF
was attached as one verified successful upload. My Experience Save and Continue
reached **Application Questions**, where the test stopped without filling or
submitting. Step 8 Phase 1 now adds tested draft-aware guards, corrected pending
card categories and a newly bound immutable PDF. Device choice/SMS consent and
actual history/education data review remain inputs. Pfizer discovery verified its
exact Not Submitted draft and the work/education control shapes; empty inspection
cards were removed. 8A–8C have since been implemented and audited locally; no
complete live Pfizer worker flow or final Review is claimed. See the current
cross-phase audit, `workday_step8_phase1_audit.md` and the chronological work log.

### Latest execution evidence (2026-10-20)

Final unchanged runtime/test state passed both required commands: focused
`python scripts/check_workday_regressions.py` → **651 passed in 710.91s**;
full `python scripts/check_workday_regressions.py --full` → **1955 passed,
2 skipped in 936.57s**. Both exit 0, required Chromium checks passed. A post-run
comparison found zero changes among the 17 recorded source/test/fixture hashes.
Pfizer again reached production verified Review after manual session recovery.
Pax8's restored exact draft reached the saved-file provenance guard, which
blocked its older PDF without reupload. New NVIDIA/Leidos workflows await human
resume decisions and do not constitute live Step 8 acceptance. Local gate
success does not close those remaining live persistence and Review obligations.

The NVIDIA trial then exposed an unsupported `JR` requisition prefix. New
Python/Chromium regressions first failed (2 failures), then passed with the
shared URL/normalization/text/table-row fix (20 passed, 123 deselected). `JR`
identity cannot alias the same digits under `R-` or a numeric identity. Both
required gates have been restarted for this newer runtime; preceding 651/1955
counts apply to the earlier receipt/attachment state only. Current live
progress: Pax8 verifies one approved replacement PDF and awaits questionnaire
answers; NVIDIA/Leidos have human-approved bound PDFs and await manual account
access. No additional live Review acceptance is inferred from these checks.


### Phase 4 integrated acceptance boundary (2026-10-20)

Same-tab Needs Input navigation must preserve unsaved choices and avoid duplicate
needs-input fetches; explicit Refresh must still fetch. Deterministic Chromium
coverage retains Save, batch Save, queued normal preparation and no-submit checks.
Phase 3 production classifier construction carries store/country context even when
model option selection is disabled; the compatibility fixture asserts that context.
Final focused gate: **811 passed in 701.17s**, required Chromium, exit 0, unchanged
420-file source/test/contract manifest. Full closing evidence is recorded below.

Offline gates do not override portal saved-value failures. In particular, Pax8's
fresh-process Review shows 01/01/2026 against approved 2026-11-01 despite READY and
zero fills: that engine defect remains OPEN. Preserve Pfizer's prior persistence
evidence. NVIDIA incomplete duplicate clearance and Leidos route-guard failure
remain blocked; manual authenticated-session recovery does not close them.


Phase 4 final gate addendum (2026-10-20): both exact commands completed, exit 0,
required Chromium executed. Focused: **811 passed in 701.17s**.
Full: **2115 passed, 2 skipped in 887.24s**;
required browser coverage was not skipped. Focused/full manifests are identical;
all 420 runtime/test/contract hashes were unchanged before/after and at closure.
The two skips are unrelated to required Chromium. Live acceptance remains
**PARTIAL**, with Pax8 saved-date verification, NVIDIA duplicate-inventory and
Leidos route-guard blockers retained. Offline gate passes do not resolve them.


## GCE-009 tenant behavior controls

- The Workday Passport import binds confirmed address components and scoped
  questionnaire facts to the current profile revision and exact Workday
  application. The browser actuates these facts in the owned main frame.
  Generic proposals cannot assert import provenance. Generic sponsorship,
  post-OPT sponsorship, and current non-compete obligations keep distinct
  meanings. An unsupported restriction or inference still requires its own
  decision.
- The approved recruiting source policy tries an exact owned search first,
  including prompts that mount their options after typing. If the preferred
  option is unavailable, the current complete root order and owned submenu
  determine the fallback. A committed source is preserved on replay.
- The CRC experience repair uses current account and posting clearance.
  An exact duplicate can be removed only inside its owned employment card
  with an independently verified retained copy. A replacement input keeps an
  approved value on the same node. Preparation compares the saved Review
  collection with the verified editable collection and stops if the Review
  owner, records, or values cannot be proved.
- Workday Terms, signature, and other purpose-specific approvals replay only
  from the applicable workflow decision. A detected reset blocks Continue
  until the current control confirms the expected value. When the retry budget
  is exhausted, the required blocker remains visible.
- These checks use synthetic local fixtures and do not access employer accounts,
  automate account activation, or actuate submission.
