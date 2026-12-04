import crypto from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';

export function isLeverHost(url) {
  try {
    const host = new URL(url).hostname.toLowerCase().replace(/\.$/, '');
    return host === 'lever.co' || host.endsWith('.lever.co');
  } catch {
    return false;
  }
}

export function observedLeverUrl(page) {
  return page.frames().find(frame => isLeverHost(frame.url()))?.url() || '';
}

function leverRoute(url) {
  const match = /^https:\/\/jobs\.lever\.co\/([a-zA-Z0-9_-]+)\/([a-zA-Z0-9_-]+)(?:\/(apply|thanks|thank-you))?\/?(?:[?#][^\s]*)?$/i.exec(url);
  if (!match || /[\s\\]/.test(url)) return null;
  const [, board, posting, stage] = match;
  if (stage && !['apply', 'thanks', 'thank-you'].includes(stage)) return null;
  return { board, posting, stage: stage || 'posting' };
}

function samePosting(route, expected) {
  return route && expected && route.board === expected.board && route.posting === expected.posting;
}

function refusal(code, reason) {
  throw Object.assign(new Error(reason), { code });
}

export async function guardLever(context, page, url) {
  const target = leverRoute(url);
  if (!target) refusal('lever_destination_unverified', 'exact hosted Lever posting is required');
  await context.route('**/*', route => {
    const request = route.request();
    if (!['GET', 'HEAD'].includes(request.method())) return route.abort();
    if (request.isNavigationRequest() &&
        (!samePosting(leverRoute(request.url()), target) || request.frame() !== page.mainFrame())) {
      return route.abort();
    }
    return route.fallback();
  });
  return target;
}

// Form and field tokens belong to this document and distinguish replaced DOM nodes.
export async function inspectOwnedNativeForm({ stage, applyPath, action, icimsRequisition, verifiedUrl }) {
  const icims = Boolean(icimsRequisition);
  const vendor = icims ? 'icims' : 'lever';
  const tokenKey = icims ? '__gceIcimsTokens' : '__gceLeverTokens';
  const tokens = window[tokenKey] ??= { prefix: crypto.randomUUID(), next: 0, nodes: new WeakMap() };
  const token = element => {
    if (!tokens.nodes.has(element)) tokens.nodes.set(element, `${tokens.prefix}:${++tokens.next}`);
    return tokens.nodes.get(element);
  };
  const tidy = text => String(text ?? '').replace(/\s+/g, ' ').trim();
  const visible = element => Boolean(element?.getClientRects().length &&
    !element.closest('[inert],[hidden],[aria-hidden="true"]') && getComputedStyle(element).visibility === 'visible');
  const mainSelector = icims ? 'main[data-icims-requisition]' : 'main, [role="main"], .content';
  const main = [...document.querySelectorAll(mainSelector)]
    .filter(visible).filter(node => !node.parentElement?.closest(mainSelector));
  const url = location.href;
  const unknown = { url, kind: 'unknown' };
  if (icims && url !== verifiedUrl) return unknown;
  const toApplication = href => {
    if (!href) return false;
    const destination = new URL(href, location.href);
    return destination.origin === location.origin && destination.pathname.replace(/\/$/, '') === applyPath &&
      !destination.username && !destination.password && !destination.hash &&
      (!destination.search || (icims && destination.search === '?mode=apply'));
  };
  if (main.length !== 1) return unknown;
  const root = main[0];
  const guards = document.querySelectorAll('iframe, [role="dialog"], [aria-modal="true"], input[type="password"], [data-sitekey]');
  if (icims && (root.dataset.icimsRequisition !== icimsRequisition || location.protocol !== 'https:')) return unknown;
  if ([...guards].some(visible)) {
    return icims ? { url, kind: 'handoff', reason: 'an account, frame, dialog or verification step requires manual action' } : unknown;
  }
  if (icims && ([...root.querySelectorAll('[data-icims-history], [data-icims-multistep]')].some(visible) ||
      window.__gceShadowClosed?.length || [...root.querySelectorAll('*')].some(node => node.shadowRoot))) {
    return { url, kind: 'handoff', reason: 'history, multistep or custom components require manual action' };
  }
  const forms = [...root.querySelectorAll('form')].filter(visible);
  if (stage === 'posting' && !forms.length) {
    const links = [...root.querySelectorAll('a[href]')].filter(link => visible(link) && toApplication(link.href) &&
      /^(apply|apply for this (job|role))$/i.test(tidy(link.textContent)));
    const destinations = new Set(links.map(link => link.href));
    if (destinations.size === 1) return { url, kind: 'posting', entry_url: links[0].href };
  }
  if ((icims ? stage === 'confirmation' : ['thanks', 'thank-you'].includes(stage)) && !forms.length) {
    const owned = root.querySelector(icims ? '[data-icims-confirmation]' : '[data-application-confirmation], .application-confirmation');
    const heading = owned?.querySelector('h1, h2');
    if (visible(heading) && /^(application submitted|thanks for applying|thank you for applying)[.!]?$/i.test(tidy(heading.textContent))) {
      return { url, kind: 'confirmation' };
    }
  }
  if (stage !== 'apply' || forms.length !== 1) return unknown;
  const [form] = forms;
  const formSelector = icims ? 'form#iCIMS_ApplyForm[data-icims-application]' : '#application-form, .application-form';
  if (!form.matches(formSelector) || !toApplication(form.getAttribute('action')) ||
      form.method !== 'post' || !['', '_self'].includes(form.target)) return unknown;
  const elements = [...form.elements];
  const submits = elements.filter(element => visible(element) &&
    (element.type === 'submit' || element.type === 'image'));
  const submit = submits[0];
  if (submits.length !== 1 || !form.contains(submit) || submit.matches(':disabled') ||
      !/^submit( application)?$/i.test(tidy(submit.value || submit.textContent)) ||
      (submit.hasAttribute('formaction') && !toApplication(submit.formAction)) ||
      (submit.hasAttribute('formmethod') && submit.formMethod !== 'post') ||
      (submit.hasAttribute('formtarget') && submit.formTarget !== '_self')) return unknown;

  const native = elements.filter(node => form.contains(node) && visible(node) &&
    node.matches('input,select,textarea') && !['hidden', 'submit', 'reset', 'button', 'image'].includes(node.type));
  // A required control declared outside the owned form or one we cannot reliably inspect blocks the form.
  if (elements.some(node => !form.contains(node)) ||
      [...form.querySelectorAll('[aria-required="true"], select[required], textarea[required], input[required]')]
        .some(node => visible(node) && !native.includes(node))) return unknown;
  const label = node => {
    const labels = [...node.labels ?? []];
    if (icims && labels.some(item => !form.contains(item))) return '';
    return tidy(labels.filter(visible).map(item => {
      const copy = item.cloneNode(true);
      copy.querySelectorAll('input,select,textarea,button').forEach(child => child.remove());
      return copy.textContent;
    }).join(' ') || node.getAttribute('aria-label'));
  };
  const legend = node => {
    const heading = node.closest('fieldset')?.querySelector(':scope > legend');
    return !icims || (form.contains(heading) && visible(heading)) ? heading : null;
  };
  const cardFor = node => icims ? null : node.closest('li.application-question');
  const cardLabel = (card, members) => {
    if (!card || !form.contains(card)) return '';
    const labels = [...card.querySelectorAll('.application-label .text')].filter(node =>
      visible(node) && cardFor(node) === card && members.every(member =>
        !node.contains(member) && !!(node.compareDocumentPosition(member) & Node.DOCUMENT_POSITION_FOLLOWING)));
    const inputs = native.filter(member => cardFor(member) === card);
    return labels.length === 1 && inputs.length === members.length &&
      members.every(member => inputs.includes(member)) ? tidy(labels[0].textContent) : '';
  };
  const required = node => node.required || node.getAttribute('aria-required') === 'true';
  const invalidLength = (node, value) => Boolean(value && (
    (node.maxLength >= 0 && value.length > node.maxLength) ||
    (node.minLength > 0 && value.length < node.minLength)
  ));
  const forbidden = field => {
    const text = [field.label, field.group_label, field.name, field.section, field.placeholder,
      ...field.options.flatMap(option => [option.label, option.value])].join(' ').toLowerCase();
    const words = text.replace(/[^a-z0-9]+/g, ' ');
    return /terms|agree|consent|signature|e-sign|certif|attest|acknowledg|perjury|privacy policy|opt[ -]?in/.test(text) ||
      /\b(?:sign)\b/.test(words) ||
      (/\b(?:accept|authorize)\b/.test(words) &&
        /\b(?:terms|conditions|privacy|processing|screening|marketing|background checks?|electronic (?:communications|records|signatures?)|personal (?:data|information)|arbitration|non ?disclosure agreements?|nda)\b/.test(words));
  };
  const catalog = options => options.length > 0 && options.every(option => option.label && option.value) &&
    new Set(options.map(option => option.value)).size === options.length;
  const fields = [];
  const inventory = new Map();
  const radioSeen = new Set();
  let resumeFieldId = '';
  for (const node of native) {
    let control = 'unknown';
    let options = [];
    let value = node.value;
    let attachmentDigest = '';
    const card = cardFor(node);
    let groupLabel = tidy(legend(node)?.textContent);
    let question = cardLabel(card, [node]) || (node.name.startsWith('cards[') ? '' : label(node));
    let members = [node];
    if (node.type === 'radio' && node.name) {
      if (radioSeen.has(node.name)) continue;
      radioSeen.add(node.name);
      members = elements.filter(item => item.type === 'radio' && item.name === node.name);
      groupLabel = card ? cardLabel(card, members) : groupLabel;
      question = groupLabel;
      if (members.every(item => native.includes(item) && cardFor(item) === card &&
          (card || legend(item) === legend(node))) && groupLabel) {
        control = 'radio';
        options = members.map(item => ({ value: item.value, label: label(item), disabled: item.matches(':disabled') }));
        value = members.find(item => item.checked)?.value ?? '';
      }
    } else if (node.type === 'checkbox') {
      control = 'checkbox';
      options = [{ value: 'true', label: 'Yes' }, { value: 'false', label: 'No' }];
      value = node.checked;
    } else if (node.matches('select:not([multiple])')) {
      control = 'select';
      options = [...node.options].filter(item => item.value !== '').map(item => ({
        value: item.value, label: tidy(item.textContent), disabled: item.matches(':disabled'),
      }));
    } else if (node.matches('textarea')) {
      control = 'textarea';
    } else if (node.type === 'file') {
      control = 'file_upload';
      const file = node.files.length === 1 ? node.files[0] : null;
      value = file?.name ?? (node.files.length ? '[multiple files]' : '');
      if (file && !action) {
        const hash = await crypto.subtle.digest('SHA-256', await file.arrayBuffer());
        attachmentDigest = 'sha256:' + [...new Uint8Array(hash)].map(byte => byte.toString(16).padStart(2, '0')).join('');
      }
    } else if (['text', 'email', 'tel', 'url', 'number'].includes(node.type)) {
      control = 'textbox';
    }
    const field = {
      field_id: token(node), label: question, group_label: groupLabel,
      section: tidy(node.closest('section')?.querySelector(':scope > h2, :scope > h3')?.textContent),
      name: node.name || '', placeholder: node.placeholder || '', control, input_type: node.type,
      required: members.some(required), disabled: members.every(item => item.matches(':disabled')),
      readonly: !!node.readOnly, visible: true, form_scoped: true, value, options, options_complete: catalog(options),
      invalid: members.some(item => !item.validity.valid || item.getAttribute('aria-invalid') === 'true' ||
        (['textbox', 'textarea'].includes(control) && invalidLength(item, item.value))),
      text_length: ['textbox', 'textarea'].includes(control) ? [node.minLength ?? -1, node.maxLength ?? -1] : null,
      member_ids: members.map(token), attachment_digest: attachmentDigest,
    };
    const acceptsPdf = tidy(node.accept).toLowerCase().split(/\s*,\s*/).some(item => ['.pdf', 'application/pdf'].includes(item));
    if (control === 'file_upload' && /^(resume|résumé|cv)(?:\s*\*)?$/i.test(field.label) &&
        !node.multiple && acceptsPdf && !field.disabled && !forbidden(field)) resumeFieldId = field.field_id;
    fields.push(field);
    inventory.set(field.field_id, { field, node, members });
  }
  const uploadCount = elements.filter(node => node.type === 'file').length;
  if (uploadCount > 1 || (uploadCount && !resumeFieldId)) return unknown;
  const validation = fields.filter(field => field.invalid).map(field => field.field_id);
  if (elements.some(node => !native.includes(node) && node.willValidate && !node.validity.valid)) {
    validation.push('unobserved-control');
  }
  if ([...form.querySelectorAll('[role="alert"], .validation-error, .field-error, .error-message')]
    .some(node => visible(node) && tidy(node.textContent))) validation.push('form-message');
  const saveObserved = elements.some(node => form.contains(node) && visible(node) &&
    node.type === 'button' && !node.matches(':disabled') && /^(save|save draft)$/i.test(tidy(node.value || node.textContent)));
  const snapshot = { url, kind: 'form', form_id: token(form), fields, validation,
    resume_field_id: resumeFieldId, save_observed: saveObserved };
  if (icims) {
    const review = [...form.querySelectorAll('[data-icims-review]')].filter(visible);
    const heading = review[0]?.querySelector('h2, h3, legend');
    snapshot.review_observed = review.length === 1 && visible(heading) && /^(review|review application)$/i.test(tidy(heading.textContent));
    if (!snapshot.review_observed) return { url, kind: 'handoff', reason: 'an owned Review section is required' };
  }
  if (!action) return snapshot;
  const item = inventory.get(action.field?.field_id);
  const stale = { code: `${vendor}_field_changed`, reason: 'the field, options or owned form changed before actuation' };
  const comparable = ({ attachment_digest, ...field }) => field;
  if (!item || url !== action.url || snapshot.form_id !== action.form_id ||
      JSON.stringify(comparable(item.field)) !== JSON.stringify(comparable(action.field)) ||
      !item.field.label || !item.field.name || item.field.disabled || item.field.readonly || forbidden(item.field)) {
    return stale;
  }

  // Keep owner/candidate checks and native assignment in the same document task.
  // Existing file digests are read only on observations, so there is no await
  // between the owned control check and these native setters.
  const { field, node, members } = item;
  const { value, upload } = action;
  const { control, options, options_complete: complete } = field;
  const assign = (prototype, property, payload) =>
    Object.getOwnPropertyDescriptor(prototype, property).set.call(node, payload);
  if (upload && snapshot.resume_field_id === field.field_id && !field.value) {
    const bytes = Uint8Array.from(atob(upload.base64), byte => byte.charCodeAt(0));
    const selection = new DataTransfer();
    selection.items.add(new File([bytes], upload.name, { type: 'application/pdf' }));
    assign(HTMLInputElement.prototype, 'files', selection.files);
  } else if (!upload && control === 'checkbox' && typeof value === 'boolean') {
    if (node.checked !== value) HTMLElement.prototype.click.call(node);
    return { acted: true };
  } else if (!upload && ['radio', 'select'].includes(control) && complete &&
             options.filter(option => !option.disabled && option.value === value).length === 1) {
    if (control === 'radio') {
      const choice = members.find(member => member.value === value && !member.matches(':disabled'));
      if (!choice || choice.form !== form) return stale;
      HTMLElement.prototype.click.call(choice);
      return { acted: true };
    }
    assign(HTMLSelectElement.prototype, 'value', value);
  } else if (!upload && ['textbox', 'textarea'].includes(control) && typeof value === 'string' &&
             value.trim() && !invalidLength(node, value)) {
    assign(control === 'textarea' ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype, 'value', value);
  } else {
    return { code: `${vendor}_value_unverified`, reason: 'the native control or exact choice is unsupported' };
  }
  node.dispatchEvent(new Event('input', { bubbles: true, composed: true }));
  if (node.isConnected && node.form === form) node.dispatchEvent(new Event('change', { bubbles: true }));
  return { acted: true };
}

async function inspect(session, params = {}) {
  const url = session.page.url();
  const route = leverRoute(url);
  if (!samePosting(route, session.leverTarget)) {
    return { url, kind: 'unknown' };
  }
  return session.page.evaluate(inspectOwnedNativeForm, {
    stage: route.stage, applyPath: `/${route.board}/${route.posting}/apply`, ...params,
  });
}

export async function observeLever(session) {
  return inspect(session);
}

export async function enterLever(session, params) {
  const snapshot = await inspect(session);
  if (snapshot.kind !== 'posting' || snapshot.url !== params.url || snapshot.entry_url !== params.entry_url) {
    refusal('lever_entry_changed', 'the owned Apply link changed');
  }
  await session.page.goto(snapshot.entry_url, { waitUntil: 'domcontentloaded' });
  return { opened: true };
}

async function commitLever(session, action) {
  const result = await inspect(session, { action });
  if (!result.acted) refusal(result.code || 'lever_field_changed', result.reason || 'the owned application changed');
  return result;
}

export async function fillLever(session, params) {
  return commitLever(session, params);
}

export function approvedResumeInput(params, vendor) {
  const file = fs.realpathSync(params.file_path);
  const roots = String(process.env.GCE_BROWSER_UPLOAD_ROOTS || '').split(path.delimiter).filter(Boolean);
  const allowed = roots.length === 0 || roots.some(root => {
    const relative = path.relative(fs.realpathSync(root), file);
    return relative && !path.isAbsolute(relative) && !relative.split(path.sep).includes('..');
  });
  if (!allowed || path.extname(file).toLowerCase() !== '.pdf' || !fs.statSync(file).isFile()) {
    refusal(`${vendor}_attachment_unverified`, 'the resume must be an approved local PDF');
  }
  const buffer = fs.readFileSync(file);
  const digest = 'sha256:' + crypto.createHash('sha256').update(buffer).digest('hex');
  if (digest !== params.approved_digest) refusal('upload_digest_mismatch', 'approved resume bytes changed');
  if (buffer.subarray(0, 5).toString() !== '%PDF-') {
    refusal(`${vendor}_attachment_unverified`, 'the file does not have a PDF header');
  }
  return { name: path.basename(params.file_path), base64: buffer.toString('base64') };
}

export async function attachLever(session, params) {
  await commitLever(session, { url: params.url, form_id: params.form_id, field: params.field,
    upload: approvedResumeInput(params, 'lever') });
  const observed = await inspect(session);
  const attached = observed.form_id === params.form_id
    ? observed.fields?.find(item => item.field_id === params.field.field_id) : null;
  return { attached_digest: attached?.attachment_digest, filename: attached?.value };
}
