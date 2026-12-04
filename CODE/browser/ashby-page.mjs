import crypto from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';

const ASHBY_HOST = 'jobs.ashbyhq.com';

export function isAshbyHost(url) {
  try {
    const text = String(url ?? '');
    if (/[\s\\]/.test(text)) return false;
    const parsed = new URL(text);
    if (parsed.username || parsed.password) return false;
    return parsed.hostname.toLowerCase().replace(/\.$/, '') === ASHBY_HOST;
  } catch {
    return false;
  }
}

export function observedAshbyUrl(page) {
  return page.frames().find(frame => isAshbyHost(frame.url()))?.url() || '';
}

export function ashbyRoute(url) {
  try {
    const text = String(url ?? '');
    if (/[\s\\]/.test(text)) return null;
    const normalized = text.replace(/^(https:\/\/jobs\.ashbyhq\.com)\.(?=[\/?#]|$)/, '$1');
    const match = /^https:\/\/jobs\.ashbyhq\.com\/([a-zA-Z0-9_-]+)\/([a-zA-Z0-9_-]+)(?:\/(apply|review|confirmation))?\/?(?:[?#][^\s]*)?$/.exec(normalized);
    if (!match) return null;
    const [, board, posting, stage] = match;
    // `review` is an owned apply stage (the Python seam maps it identically);
    // every other segment stays unknown and never becomes a write path.
    if (stage && !['apply', 'review', 'confirmation'].includes(stage)) return null;
    return { board, posting, stage: stage === 'review' ? 'apply' : (stage || 'posting') };
  } catch {
    return null;
  }
}

function samePosting(route, expected) {
  return route && expected && route.board === expected.board && route.posting === expected.posting;
}

function refusal(code, reason) {
  throw Object.assign(new Error(reason), { code });
}

export async function guardAshby(context, page, url) {
  const target = ashbyRoute(url);
  if (!target) refusal('ashby_destination_unverified', 'exact hosted Ashby posting is required');
  await context.route('**/*', route => {
    const request = route.request();
    if (!['GET', 'HEAD'].includes(request.method())) return route.abort();
    if (request.isNavigationRequest() &&
        (!samePosting(ashbyRoute(request.url()), target) || request.frame() !== page.mainFrame())) {
      return route.abort();
    }
    return route.fallback();
  });
  return target;
}

// Form and field tokens belong to this document and distinguish replaced DOM nodes.
export async function inspectAshby({ stage, applyPath, action }) {
  const tokens = window.__gceAshbyTokens ??= { prefix: crypto.randomUUID(), next: 0, nodes: new WeakMap() };
  const token = element => {
    if (!tokens.nodes.has(element)) tokens.nodes.set(element, `${tokens.prefix}:${++tokens.next}`);
    return tokens.nodes.get(element);
  };
  const tidy = text => String(text ?? '').replace(/\s+/g, ' ').trim();
  const visible = element => Boolean(element?.getClientRects().length &&
    !element.closest('[inert],[hidden],[aria-hidden="true"],.ashby-hidden') &&
    getComputedStyle(element).visibility === 'visible');
  const url = location.href;
  const unknown = { url, kind: 'unknown' };
  const mainSelector = 'main,[role="main"],[data-ashby-main],.ashby-main';
  const main = [...document.querySelectorAll(mainSelector)]
    .filter(visible).filter(node => !node.parentElement?.closest(mainSelector));
  if (main.length !== 1) return unknown;
  const root = main[0];
  const guards = [...document.querySelectorAll(
    'iframe,frame,[role="dialog"],[aria-modal="true"],input[type="password"],' +
    '[data-sitekey],[data-ashby-captcha],.captcha,.g-recaptcha,[data-ashby-guard]',
  )];
  if (guards.some(node => node.matches('iframe,frame') || visible(node))) return unknown;

  const toApplication = href => {
    if (!href || /[\s\\]/.test(String(href))) return false;
    try {
      const destination = new URL(href, location.href);
      return destination.origin === location.origin && destination.pathname.replace(/\/$/, '') === applyPath &&
        !destination.username && !destination.password && !destination.search && !destination.hash;
    } catch {
      return false;
    }
  };

  const forms = [...root.querySelectorAll('form')].filter(visible);
  if (stage === 'posting' && !forms.length) {
    const links = [...root.querySelectorAll('a[href]')].filter(link => visible(link) && toApplication(link.href) &&
      /^(apply|apply for this (job|role))$/i.test(tidy(link.textContent)));
    const destinations = new Set(links.map(link => link.href));
    if (links.length === 1 && destinations.size === 1) {
      return { url, kind: 'posting', entry_url: links[0].href };
    }
  }
  if (stage === 'confirmation' && !forms.length) {
    // Confirmation is an active-content observation, never a URL inference.
    const owned = root.querySelector('[data-ashby-confirmation],.ashby-confirmation');
    const heading = owned?.querySelector('h1,h2');
    if (owned && root.contains(owned) && visible(owned) && visible(heading) &&
        /^(thanks for applying|thank you for applying|application submitted)[.!]?$/i.test(tidy(heading.textContent))) {
      return { url, kind: 'confirmation' };
    }
  }
  if (stage !== 'apply' || forms.length !== 1) return unknown;

  const [form] = forms;
  if (!form.matches('#ashby-application-form,.ashby-application-form') ||
      !toApplication(form.getAttribute('action')) || form.method !== 'post' ||
      !['', '_self'].includes(form.target)) return unknown;
  const elements = [...form.elements];
  const submits = elements.filter(element => visible(element) &&
    (element.type === 'submit' || element.type === 'image'));
  const submit = submits[0];
  if (submits.length !== 1 || !form.contains(submit) || submit.matches(':disabled') ||
      !/^(submit|submit application)$/i.test(tidy(submit.value || submit.textContent)) ||
      (submit.hasAttribute('formaction') && !toApplication(submit.formAction)) ||
      (submit.hasAttribute('formmethod') && submit.formMethod !== 'post') ||
      (submit.hasAttribute('formtarget') && submit.formTarget !== '_self')) return unknown;

  // The search box is part of the owned combobox, not a separate actionable field.
  const searchInputs = new Set([...form.querySelectorAll('input[data-ashby-search-input]')]
    .filter(node => visible(node) && node.form === form));
  const conditional = { visible: [], hidden: [] };
  const conditionalHidden = new Set();
  for (const node of form.querySelectorAll('input,select,textarea')) {
    const wrapper = node.closest('[data-ashby-conditional]');
    if (!wrapper || !form.contains(wrapper)) continue;
    if (visible(node) && !node.matches(':disabled')) conditional.visible.push(token(node));
    else {
      conditional.hidden.push(token(node));
      conditionalHidden.add(node);
    }
  }

  const native = elements.filter(node => form.contains(node) && visible(node) &&
    node.matches('input,select,textarea') &&
    !['hidden', 'submit', 'reset', 'button', 'image'].includes(node.type) &&
    !searchInputs.has(node) && !conditionalHidden.has(node));
  // A required control declared outside the owned form, or one we cannot reliably
  // inspect, blocks the form. Hidden conditional controls are reported separately.
  if (elements.some(node => !form.contains(node)) ||
      [...form.querySelectorAll('[aria-required="true"],select[required],textarea[required],input[required]')]
        .some(node => visible(node) && !native.includes(node) && !conditionalHidden.has(node) && !searchInputs.has(node))) {
    return unknown;
  }

  const label = node => tidy([...node.labels ?? []].filter(visible).map(item => {
    const copy = item.cloneNode(true);
    copy.querySelectorAll('input,select,textarea,button').forEach(child => child.remove());
    return copy.textContent;
  }).join(' ') || node.getAttribute('aria-label'));
  const legend = node => node.closest('fieldset')?.querySelector(':scope > legend');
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
    let optionsComplete = false;
    let searchInput = null;
    const widget = node.closest('[data-ashby-searchable]');
    const groupLabel = tidy(legend(node)?.textContent);
    let question = label(node);
    let members = [node];

    if (widget && node.matches('select:not([multiple])') && widget.querySelector('[data-ashby-search-input]')) {
      searchInput = widget.querySelector('[data-ashby-search-input]');
      control = 'searchable_select';
      question = question || tidy(widget.querySelector('label')?.textContent);
      options = [...node.options].filter(item => item.value !== '').map(item => ({
        value: item.value, label: tidy(item.textContent), disabled: item.matches(':disabled'),
      }));
      optionsComplete = catalog(options) && widget.getAttribute('data-ashby-catalog-complete') !== 'false' &&
        widget.getAttribute('aria-busy') !== 'true';
    } else if (node.type === 'radio' && node.name) {
      if (radioSeen.has(node.name)) continue;
      radioSeen.add(node.name);
      members = elements.filter(item => item.type === 'radio' && item.name === node.name);
      if (members.every(item => native.includes(item) && form.contains(item)) && groupLabel) {
        control = 'radio';
        options = members.map(item => ({ value: item.value, label: label(item), disabled: item.matches(':disabled') }));
        value = members.find(item => item.checked)?.value ?? '';
        question = groupLabel;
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
    if (control !== 'searchable_select') optionsComplete = catalog(options);

    const memberIds = members.map(token);
    if (searchInput) memberIds.push(token(searchInput));
    const field = {
      field_id: token(node), name: node.name || '', label: question, group_label: groupLabel,
      section: tidy(node.closest('section')?.querySelector(':scope > h2,:scope > h3')?.textContent),
      control, input_type: node.type, placeholder: node.placeholder || '',
      required: members.some(required), disabled: members.every(item => item.matches(':disabled')),
      readonly: !!node.readOnly, visible: true, form_scoped: true,
      value, options, options_complete: optionsComplete,
      invalid: members.some(item => !item.validity.valid || item.getAttribute('aria-invalid') === 'true' ||
        (['textbox', 'textarea'].includes(control) && invalidLength(item, item.value))),
      text_length: ['textbox', 'textarea'].includes(control) ? [node.minLength ?? -1, node.maxLength ?? -1] : null,
      member_ids: memberIds, attachment_digest: attachmentDigest,
    };
    const acceptsPdf = tidy(node.accept).toLowerCase().split(/\s*,\s*/).some(item => ['.pdf', 'application/pdf'].includes(item));
    if (control === 'file_upload' && /^(resume|résumé|cv)(?:\s*\*)?$/i.test(field.label) &&
        !node.multiple && acceptsPdf && !field.disabled && !forbidden(field)) resumeFieldId = field.field_id;
    fields.push(field);
    inventory.set(field.field_id, { field, node, members, searchInput });
  }

  const uploadCount = elements.filter(node => node.type === 'file').length;
  if (uploadCount > 1 || (uploadCount && !resumeFieldId)) return unknown;
  const validation = fields.filter(field => field.invalid).map(field => field.field_id);
  if (elements.some(node => !native.includes(node) && node.willValidate && !node.validity.valid)) {
    validation.push('unobserved-control');
  }
  if ([...form.querySelectorAll('[role="alert"],.validation-error,.field-error,.error-message,.ashby-field-error,[data-ashby-error]')]
    .some(node => visible(node) && tidy(node.textContent))) validation.push('form-message');
  const saveObserved = elements.some(node => form.contains(node) && visible(node) &&
    node.type === 'button' && !node.matches(':disabled') && /^(save|save draft)$/i.test(tidy(node.value || node.textContent)));

  const countryField = fields.find(field => ['country', 'countryCode', 'location.country'].includes(field.name));
  const countryValue = tidy(countryField?.value ?? '').toUpperCase();
  const country = /^[A-Z]{2}$/.test(countryValue) && !['XX', 'ZZ'].includes(countryValue) ? countryValue : 'unknown';
  const snapshot = {
    url, kind: 'form', form_id: token(form), fields, validation,
    save_observed: saveObserved, resume_field_id: resumeFieldId, conditional, country,
  };
  if (!action) return snapshot;

  if (conditional.hidden.includes(action.field?.field_id)) {
    return { code: 'ashby_conditional_hidden', reason: 'a hidden conditional field cannot be written' };
  }
  const item = inventory.get(action.field?.field_id);
  const stale = { code: 'ashby_field_changed', reason: 'the field, options or owned form changed before actuation' };
  const comparable = ({ attachment_digest, ...field }) => field;
  if (!item || url !== action.url || snapshot.form_id !== action.form_id ||
      JSON.stringify(comparable(item.field)) !== JSON.stringify(comparable(action.field)) ||
      !item.field.label || !item.field.name || item.field.disabled || item.field.readonly || forbidden(item.field)) {
    return stale;
  }

  // Keep owner/candidate checks and native assignment in the same document task.
  // Existing file digests are read only on observations, so there is no await
  // between the owned control check and these native setters.
  const { field, node, members, searchInput: ownedSearch } = item;
  const { value: wanted, upload } = action;
  const { control, options, options_complete: complete } = field;
  const setNative = (element, prototype, property, payload) =>
    Object.getOwnPropertyDescriptor(prototype, property).set.call(element, payload);
  if (!upload && ['select', 'searchable_select', 'radio'].includes(control) && !complete) {
    return stale;
  }
  if (upload && snapshot.resume_field_id === field.field_id && !field.value) {
    const bytes = Uint8Array.from(atob(upload.base64), byte => byte.charCodeAt(0));
    const selection = new DataTransfer();
    selection.items.add(new File([bytes], upload.name, { type: 'application/pdf' }));
    setNative(node, HTMLInputElement.prototype, 'files', selection.files);
  } else if (!upload && control === 'checkbox' && typeof wanted === 'boolean') {
    if (node.checked !== wanted) HTMLElement.prototype.click.call(node);
    return { acted: true };
  } else if (!upload && control === 'radio' && complete &&
             options.filter(option => !option.disabled && option.value === wanted).length === 1) {
    const choice = members.find(member => member.value === wanted && !member.matches(':disabled'));
    if (!choice || choice.form !== form) return stale;
    HTMLElement.prototype.click.call(choice);
    return { acted: true };
  } else if (!upload && control === 'select' && complete &&
             options.filter(option => !option.disabled && option.value === wanted).length === 1) {
    setNative(node, HTMLSelectElement.prototype, 'value', wanted);
  } else if (!upload && control === 'searchable_select' && complete &&
             options.filter(option => !option.disabled && (option.label === wanted || option.value === wanted)).length === 1) {
    const choice = options.find(option => !option.disabled && (option.label === wanted || option.value === wanted));
    const widget = node.closest('[data-ashby-searchable]');
    const search = widget?.querySelector('[data-ashby-search-input]');
    if (!search || search !== ownedSearch || search.form !== form || search.matches(':disabled')) return stale;
    const original = node.value;
    // Type the exact catalog label, then commit it with the keyboard.
    setNative(search, HTMLInputElement.prototype, 'value', choice.label);
    search.dispatchEvent(new Event('input', { bubbles: true, composed: true }));
    search.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true, composed: true }));
    const currentOptions = [...node.options].filter(item => item.value !== '').map(item => ({
      value: item.value, label: tidy(item.textContent), disabled: item.matches(':disabled'),
    }));
    const currentComplete = catalog(currentOptions) &&
      widget.getAttribute('data-ashby-catalog-complete') !== 'false' && widget.getAttribute('aria-busy') !== 'true';
    const committed = [...node.options].find(item => item.value === node.value && item.value !== '');
    if (JSON.stringify(currentOptions) !== JSON.stringify(options) || !currentComplete ||
        !committed || committed.value !== choice.value || tidy(committed.textContent) !== choice.label) {
      setNative(node, HTMLSelectElement.prototype, 'value', original);
      return stale;
    }
    return { acted: true };
  } else if (!upload && ['textbox', 'textarea'].includes(control) && typeof wanted === 'string' &&
             wanted.trim() && !invalidLength(node, wanted)) {
    setNative(node, control === 'textarea' ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype, 'value', wanted);
  } else {
    return { code: 'ashby_value_unverified', reason: 'the native control or exact choice is unsupported' };
  }
  node.dispatchEvent(new Event('input', { bubbles: true, composed: true }));
  if (node.isConnected && node.form === form) node.dispatchEvent(new Event('change', { bubbles: true }));
  return { acted: true };
}

async function inspect(session, params = {}) {
  const url = session.page.url();
  const route = ashbyRoute(url);
  if (!samePosting(route, session.ashbyTarget)) {
    return { url, kind: 'unknown' };
  }
  return session.page.evaluate(inspectAshby, {
    stage: route.stage, applyPath: `/${route.board}/${route.posting}/apply`, ...params,
  });
}

export async function observeAshby(session) {
  return inspect(session);
}

export async function enterAshby(session, params) {
  const snapshot = await inspect(session);
  if (snapshot.kind !== 'posting' || snapshot.url !== params.url || snapshot.entry_url !== params.entry_url) {
    refusal('ashby_entry_changed', 'the owned Apply link changed');
  }
  await session.page.goto(snapshot.entry_url, { waitUntil: 'domcontentloaded' });
  return { opened: true };
}

async function commitAshby(session, action) {
  const result = await inspect(session, { action });
  if (!result.acted) refusal(result.code || 'ashby_field_changed', result.reason || 'the owned application changed');
  return result;
}

export async function fillAshby(session, params) {
  return commitAshby(session, params);
}

export async function attachAshby(session, params) {
  const file = fs.realpathSync(params.file_path);
  const roots = String(process.env.GCE_BROWSER_UPLOAD_ROOTS || '').split(path.delimiter).filter(Boolean);
  const allowed = roots.length === 0 || roots.some(root => {
    const relative = path.relative(fs.realpathSync(root), file);
    return relative && !path.isAbsolute(relative) && !relative.split(path.sep).includes('..');
  });
  if (!allowed || path.extname(file).toLowerCase() !== '.pdf' || !fs.statSync(file).isFile()) {
    refusal('ashby_attachment_unverified', 'the resume must be an approved local PDF');
  }
  const buffer = fs.readFileSync(file);
  const digest = 'sha256:' + crypto.createHash('sha256').update(buffer).digest('hex');
  if (digest !== params.approved_digest) refusal('upload_digest_mismatch', 'approved resume bytes changed');
  if (buffer.subarray(0, 5).toString() !== '%PDF-') {
    refusal('ashby_attachment_unverified', 'the file does not have a PDF header');
  }
  await commitAshby(session, {
    url: params.url, form_id: params.form_id, field: params.field,
    upload: { name: path.basename(params.file_path), base64: buffer.toString('base64') },
  });
  const observed = await inspect(session);
  const attached = observed.form_id === params.form_id
    ? observed.fields?.find(item => item.field_id === params.field.field_id) : null;
  if (attached?.attachment_digest !== digest || attached?.value !== path.basename(params.file_path)) {
    refusal('upload_digest_mismatch', 'the uploaded filename or bytes were not independently verified');
  }
  return { attached_digest: attached.attachment_digest, filename: attached.value };
}
