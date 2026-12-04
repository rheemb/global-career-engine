/** Hold the shared SQLite authority transaction across the final browser click. */
import { DatabaseSync } from 'node:sqlite';

export async function withSubmitAuthority(authority, click) {
  if (!authority || !authority.db_path || !authority.plan_id || !authority.workflow_id ||
      !authority.plan_digest || !authority.plan_version || !authority.approval_id ||
      !authority.grant_id || !authority.intent_id) return { allowed: false, reason: 'missing submit authority' };
  let db;
  let began = false;
  try {
    db = new DatabaseSync(String(authority.db_path), { timeout: 5000 });
    db.exec('PRAGMA busy_timeout=5000');
    db.exec('BEGIN IMMEDIATE');
    began = true;
    const intent = db.prepare('SELECT * FROM application_effect_intents WHERE plan_id=?').get(authority.plan_id);
    const marker = db.prepare('SELECT status,receipt_id FROM application_submissions WHERE plan_id=?').get(authority.plan_id);
    const plan = db.prepare('SELECT plan_version,plan_digest,superseded_by FROM application_plans WHERE plan_id=?').get(authority.plan_id);
    const latest = db.prepare("SELECT plan_id FROM application_plans WHERE workflow_id=? AND superseded_by='' ORDER BY plan_version DESC,created_at DESC LIMIT 1").get(authority.workflow_id);
    const approval = db.prepare('SELECT workflow_id,status,approval_type,artifact_digest,request_revision,superseded_at FROM approvals WHERE approval_id=?').get(authority.approval_id);
    const grant = db.prepare('SELECT approval_id,workflow_id,artifact_digest,used_at,revoked_at FROM execution_grants WHERE grant_id=?').get(authority.grant_id);
    const valid = Boolean(intent && marker && plan && latest && approval && grant &&
      intent.intent_id === authority.intent_id && intent.workflow_id === authority.workflow_id &&
      intent.status === 'prepared' && intent.effect === 'submit' &&
      intent.plan_version === authority.plan_version && intent.plan_digest === authority.plan_digest &&
      intent.approval_id === authority.approval_id && intent.approval_revision === approval.request_revision &&
      intent.grant_id === authority.grant_id &&
      marker.status === 'reconciling' && !marker.receipt_id &&
      plan.plan_version === authority.plan_version && plan.plan_digest === authority.plan_digest &&
      !plan.superseded_by && latest.plan_id === authority.plan_id &&
      approval.workflow_id === authority.workflow_id && approval.status === 'APPROVED' &&
      approval.approval_type === 'APPLICATION_SUBMIT' && approval.artifact_digest === authority.plan_digest &&
      approval.request_revision === authority.plan_version && !approval.superseded_at &&
      grant.approval_id === authority.approval_id && grant.workflow_id === authority.workflow_id &&
      grant.artifact_digest === authority.plan_digest && !grant.used_at && !grant.revoked_at);
    if (!valid) return { allowed: false, reason: 'submit authority changed before final click' };
    await click();
    db.exec('COMMIT');
    began = false;
    return { allowed: true };
  } catch (error) {
    if (began) { try { db.exec('ROLLBACK'); } catch {} }
    throw error;
  } finally {
    if (began) { try { db.exec('ROLLBACK'); } catch {} }
    if (db) db.close();
  }
}
