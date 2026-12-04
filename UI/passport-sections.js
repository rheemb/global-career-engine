/* Interaction only: ownership, schemas, receipts and all authority live in Python. */
const canonicalState = { profile: null, creating: null, sequence: 0, reading: false, retry: null };
const canonicalLabels = {
  identity: 'Identity', employment: 'Employment', education: 'Education',
  skills_projects_metrics: 'Skills, projects and metrics', eligibility: 'Eligibility',
  preferences: 'Candidate preferences', reusable_answers: 'Reusable answers', stories: 'Stories',
};

function canonicalField(label, value, type = 'text', options = []) {
  let input;
  if (type === 'boolean') {
    input = make('select', {}, ...[['', 'Unknown'], ['true', 'Yes'], ['false', 'No']].map(([v, text]) => make('option', { value: v, text })));
    input.value = value === null || value === undefined ? '' : String(value);
  } else if (type === 'choice') {
    input = make('select', {}, make('option', { value: '', text: 'Choose a supported key' }), ...options.map(v => make('option', { value: v, text: v })));
    input.value = value || '';
  } else {
    input = make(type === 'lines' || type === 'long' ? 'textarea' : 'input', { type: type === 'number' ? 'number' : 'text', placeholder: 'Unknown' });
    input.value = type === 'lines' ? (value || []).join('\n') : value ?? '';
  }
  const element = make('label', { class: 'passport-field' }, label, input);
  return { element, input, read: () => type === 'boolean' ? (input.value === '' ? null : input.value === 'true')
    : type === 'number' ? (input.value === '' ? null : Number(input.value))
    : type === 'lines' ? input.value.split('\n').map(v => v.trim()).filter(Boolean) : input.value };
}

function canonicalScopeField(id, label, value, hint, type = 'text', placeholder = '') {
  const field = canonicalField(label, value, type);
  field.input.placeholder = placeholder;
  field.input.setAttribute('aria-describedby', id);
  field.element = make('div', {class:'passport-field'}, field.element,
    make('span', {id, class:'passport-help'}, hint));
  return field;
}

function canonicalScopePermission(id, label, input, help) {
  input.setAttribute('aria-describedby', id);
  return make('div', {class:'passport-field'},
    make('label', {class:'passport-permission'}, input, label),
    make('span', {id, class:'passport-help',text:help}));
}

function canonicalRecords(label, initial, specs, choices = []) {
  const container = make('div', { class: 'passport-form' });
  const rows = [];
  const empty = make('p', { class: 'passport-note', text: 'No records in this group yet.' });
  function append(value = {}, focus = false) {
    const card = make('div', { class: 'passport-record passport-form' });
    const fields = Object.fromEntries(specs.map(([key, title, type]) => [key, canonicalField(title, value[key], type, choices)]));
    card.append(make('p', { class: 'passport-meta', text: `Record ID: ${value.record_id || 'new; assigned in preview'}` }), ...Object.values(fields).map(f => f.element));
    const row = { card, value, fields, active: true };
    card.append(make('button', { type: 'button', class: 'passport-button', text: 'Remove from proposed current section', onclick: () => {
      row.active = false;
      card.remove();
      empty.hidden = rows.some(item => item.active);
      focusPassport(add);
    } }));
    rows.push(row); container.append(card);
    empty.hidden = true;
    if (focus) focusPassport(Object.values(fields)[0]?.input);
  }
  const add = make('button', { type: 'button', class: 'passport-button', text: `Add ${label}`, onclick: () => append({}, true) });
  for (const row of initial || []) append(row);
  return { element: make('div', { class: 'passport-form' }, make('h3', { text: label }), empty, container, add), read: () => rows.filter(r => r.active).map(row => {
    const result = Object.fromEntries(Object.entries(row.fields).map(([key, field]) => [key, field.read()]));
    if ('record_id' in row.value) result.record_id = row.value.record_id;
    if ('evidence_ids' in row.value) result.evidence_ids = row.value.evidence_ids;
    return result;
  }) };
}

function canonicalEditor(section, profile) {
  const values = section.edit_values;
  const elements = [], readers = {};
  const fields = (key, specs, object = values) => {
    const inputs = Object.fromEntries(specs.map(([name, title, type]) => [name, canonicalField(title, object[name], type)]));
    elements.push(make('div', { class: 'passport-grid' }, ...Object.values(inputs).map(f => f.element)));
    if (key) readers[key] = () => Object.fromEntries(Object.entries(inputs).map(([name, field]) => [name, field.read()]));
    else Object.entries(inputs).forEach(([name, field]) => readers[name] = field.read);
  };
  const records = (key, title, specs, choices = []) => {
    const editor = canonicalRecords(title, values[key], specs, choices);
    elements.push(editor.element); readers[key] = editor.read;
  };
  if (section.section === 'identity') fields(null, [['full_name','Full name'],['headline','Headline'],['emails','Emails','lines'],['phones','Phones','lines'],['locations','Locations','lines']]);
  if (section.section === 'employment') records('employment','Employment record', [['employer','Employer'],['title','Job title'],['start_date','Start date (literal)'],['end_date','End date (literal)'],['location','Location'],['summary','Summary','long'],['is_current','Current role','boolean']]);
  if (section.section === 'education') records('education','Education record', [['institution','Institution'],['degree','Degree'],['field','Field of study'],['start_date','Start date (literal)'],['end_date','End date (literal)'],['gpa','GPA (literal)'],['gpa_scale','GPA scale (literal)']]);
  if (section.section === 'skills_projects_metrics') {
    fields(null, [['skills','Skills','lines'],['certifications','Certifications','lines']]);
    records('projects','Project', [['name','Project name'],['summary','Summary','long'],['url','URL (reference only)']]);
    records('metrics','Metric', [['description','Description'],['value','Value (literal)'],['unit','Unit'],['baseline','Baseline (literal)']]);
  }
  if (section.section === 'preferences') fields('preferences', [['countries','Countries (explicit codes)','lines'],['work_modes','Work modes (remote/hybrid/onsite)','lines'],['job_types','Job types','lines'],['salary_min','Minimum salary','number'],['salary_currency','Currency'],['relocation','Relocation','boolean']], values.preferences);
  if (section.section === 'stories') records('stories','Story', [['title','Story title'],['situation','Situation','long'],['task','Task','long'],['action','Action','long'],['result','Result','long']]);
  if (section.section === 'eligibility' || section.section === 'reusable_answers') {
    const keys = profile.answer_keys.filter(key => profile.eligibility_keys.includes(key) === (section.section === 'eligibility'));
    records('answers','Answer', [['canonical_key','Canonical question key','choice'],['country_code','Exact country code'],['answer','Answer (literal)','long']], keys);
    elements.push(make('p', { class: 'passport-note', text: 'These local Vault edits do not enable automatic reuse. Existing scoped human-answer corrections below preserve their original scope and source workflow. Consent/signatures and unsupported sensitive decisions stay on their application surface.' }));
  }
  return { elements, read: () => Object.fromEntries(Object.entries(readers).map(([key, read]) => [key, read()])) };
}

function canonicalConfirmation(container, result, onSaved) {
  container.replaceChildren();
  const token = canonicalField(`Type ${result.typed_token}`, '');
  const error = make('p', { class: 'passport-error', role: 'alert' });
  const button = make('button', { type: 'button', class: 'passport-button primary', text: 'Confirm exact displayed decision' });
  container.append(make('p', { text: 'Only this displayed decision will be saved. No application or portal is changed.' }), make('pre', { text: JSON.stringify(result.proposal, null, 2) }), token.element, button, error);
  focusPassport(token.input);
  button.addEventListener('click', async () => {
    error.textContent = '';
    const done = pendingAction(button, 'Confirming decision…');
    try {
      await api('/api/passport/profiles/confirm', { method: 'POST', headers: {'Content-Type':'application/json'}, body: JSON.stringify({ decision_id:result.decision_id, decision_hash:result.decision_hash, typed_token:token.read() }) });
      container.replaceChildren();
      announcePassport('Candidate section decision recorded.');
      await onSaved();
    } catch (err) { error.textContent = err.message; }
    finally { done(); }
  });
}

function renderCanonical(profile) {
  canonicalState.profile = profile;
  $('canonical-status').textContent = `Profile ${profile.profile_id} · version ${profile.version} · observed ${new Date().toISOString()}`;
  const progress = $('canonical-progress');
  progress.textContent = `${profile.sections.filter(section => section.status === 'confirmed').length} of ${profile.sections.length} sections confirmed`;
  progress.hidden = false;
  $('canonical-keys').hidden = false;
  $('canonical-empty').hidden = true;
  const list = $('canonical-sections'); list.replaceChildren();
  for (const section of profile.sections) {
    const summary = make('summary', {}, canonicalLabels[section.section], badge(section.status));
    const panel = make('details', { class: 'passport-section', 'data-section':section.section }, summary);
    panel.open = !section.sensitive;
    const proposalId = `passport-proposal-${section.section}`;
    panel.append(make('a', {class:'passport-proposal-link',href:`#${proposalId}`,text:'Go to proposal controls'}));
    panel.append(make('p', { class:'passport-meta', text:`All fields in this section: ${section.status} · ${section.kind} · source ${section.source || 'unknown'} · confirmed ${section.confirmed_at || 'unknown'} · uses ${section.allowed_uses.join(', ') || 'none granted'} · future reuse ${section.future_reuse_approved ? 'explicitly granted for this scope' : 'not granted'} · scope ${JSON.stringify(section.scope)} · references ${JSON.stringify(section.source_refs)}` }));
    panel.append(make('details', {}, make('summary', {text:'Existing field/source provenance'}),
      make('p', {class:'passport-meta', text:`Source evidence ${section.source_verification} · hash ${section.source_hash || 'unknown'} · recorded by ${section.recorded_by || 'unknown'}. Preference and answer confirmation does not confer general résumé-claim authority.`}),
      make('pre', {text:JSON.stringify(section.source_details,null,2)})));
    const editor = canonicalEditor(section, profile);
    const form = make('form', { class:'passport-form' }, ...editor.elements);
    const country = canonicalScopeField(`${proposalId}-country`, 'Scope country code', section.scope.country || '',
      'Use the destination country of the job.', 'text', 'e.g. US');
    const purpose = canonicalScopeField(`${proposalId}-purpose`, 'Scope purpose', section.scope.purpose || '',
      'Enter application for form filling or resume for résumé-only evidence.', 'text', 'application or resume');
    const workflow = canonicalScopeField(`${proposalId}-workflow`, 'Bound workflow ID', section.scope.workflow_id || '',
      'Copy the ID from the job or application drawer to limit this decision to that run. Linking a profile to a workflow is a separate step.');
    const sources = canonicalScopeField(`${proposalId}-sources`, 'Source evidence IDs', section.source_refs,
      make('span', {}, 'Optional. Copy IDs from ', make('a', {href:'#facts-panel',text:'Imported facts'}), ' and enter one per line.'), 'lines');
    const resume = make('input', {type:'checkbox'}), application = make('input',{type:'checkbox'}), future = make('input',{type:'checkbox'});
    // Permissions are always a fresh explicit decision, not carried into a correction.
    form.append(make('fieldset', {class:'passport-scope'},
      make('legend', {text:'Where this section may be used'}),
      make('div', {class:'passport-grid'},
        canonicalScopePermission(`${proposalId}-resume`, 'Resume use', resume, 'Allow eligible evidence to support a claim when the résumé draft cites it.'),
        canonicalScopePermission(`${proposalId}-application`, 'Application use', application, 'Allow a linked workflow to read permitted fields for the matching destination.'),
        canonicalScopePermission(`${proposalId}-future`, 'Future reuse permission', future, 'Leave the workflow ID blank to allow other linked workflows with the same scope.')),
      make('div', {class:'passport-grid'}, country.element, purpose.element, workflow.element, sources.element)));
    const error = make('p',{class:'passport-error',role:'alert'}), confirmation = make('div',{class:'passport-form','data-section-confirmation':section.section});
    const preview = make('button',{type:'submit',class:'passport-button primary',text:'Preview section change'});
    const revoke = make('button',{type:'button',class:'passport-button',text:'Preview section revocation'});
    form.append(make('div', {id:proposalId, class:'passport-proposal', role:'group', 'aria-labelledby':`${proposalId}-title`, tabindex:'-1'},
      make('h3', {id:`${proposalId}-title`,text:'Propose a change'}),
      make('div', {class:'passport-actions'}, preview, revoke)), error, confirmation);
    panel.append(form);
    let draftRevision = 0;
    const invalidate = event => {
      if (confirmation.contains(event.target)) return;
      draftRevision++;
      confirmation.replaceChildren();
    };
    form.addEventListener('input', invalidate);
    form.addEventListener('change', invalidate);
    form.addEventListener('click', event => {
      const button = event.target.closest('button[type="button"]');
      if (button && button !== revoke) invalidate(event);
    });
    async function stage(action) {
      if (preview.disabled || revoke.disabled) return;
      const revision = ++draftRevision;
      const active = action === 'revoke' ? revoke : preview;
      const other = action === 'revoke' ? preview : revoke;
      const done = pendingAction(active, 'Preparing decision…');
      other.disabled = true;
      confirmation.replaceChildren();
      try {
        error.textContent = '';
        const result = await api('/api/passport/profiles/propose',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({profile_id:profile.profile_id, expected_version:profile.version, section:section.section, action, values:editor.read(), scope:{country:country.read(),purpose:purpose.read(),workflow_id:workflow.read()}, allowed_uses:[...(resume.checked?['resume']:[]),...(application.checked?['application']:[])], future_reuse_approved:future.checked,source_refs:sources.read()})});
        if (form.isConnected && draftRevision === revision) {
          canonicalConfirmation(confirmation, result, () => reloadAfterSectionDecision(profile.profile_id, section.section));
        }
      } catch (err) {
        if (draftRevision === revision) error.textContent = `${err.message} Your form values remain available for comparison.`;
      } finally {
        done();
        other.disabled = false;
      }
    }
    form.addEventListener('submit', event => {event.preventDefault();stage('change');});
    revoke.addEventListener('click', () => stage('revoke'));
    const history = make('details',{},make('summary',{text:'Section revision history'}));
    if (!section.history.length) history.append(make('p', {class:'passport-note', text:'No reviewed revisions for this section yet.'}));
    for (const entry of section.history) history.append(make('p',{text:`Version ${entry.version} · ${entry.status} · ${entry.confirmed_at} · source ${entry.source || 'revocation'}`}),make('pre',{text:JSON.stringify(entry.values,null,2)}));
    panel.append(history); list.append(panel);
  }
  const scoped = make('details',{class:'passport-section'},make('summary',{text:'Scoped approved answers: source-bound corrections'}));
  for (const row of profile.scoped_answers) {
    const field = canonicalField('Corrected answer', row.answer, 'long');
    const confirmation = make('div',{class:'passport-form'}), error = make('p',{class:'passport-error',role:'alert'});
    const button = make('button',{type:'button',class:'passport-button',text:'Preview source-answer correction'});
    const card = make('div',{class:'passport-record'},make('p',{text:`${row.canonical_key} · profile ${row.profile_id} · country ${row.country_code} · source answer ${row.source_answer_id} · expires ${row.expires_at || 'not specified'} · scope ${JSON.stringify(row.scope)} · reuse ${row.reuse_policy}`}),field.element,button,error,confirmation);
    let change = 0;
    button.addEventListener('click', async () => {
      const request = ++change;
      const done = pendingAction(button, 'Preparing correction…');
      error.textContent = '';
      confirmation.replaceChildren();
      try {
        const result = await api('/api/passport/profiles/answer-propose', {method:'POST', headers:{'Content-Type':'application/json'},
          body:JSON.stringify({profile_id:profile.profile_id, expected_version:profile.version, identity:row.identity,
            row_revision:row.row_revision, value:field.read()})});
        if (request === change && card.isConnected) {
          canonicalConfirmation(confirmation, result, () => reloadAfterSectionDecision(profile.profile_id));
        }
      } catch (err) {
        if (request === change) error.textContent = err.message;
      } finally { done(); }
    });
    field.input.addEventListener('input', () => { change++; confirmation.replaceChildren(); });
    scoped.append(card);
  }
  if (!profile.scoped_answers.length) scoped.append(make('p',{text:'Unknown: no owned scoped approved-answer records are linked to this profile.'}));
  list.append(scoped);
}

function setCanonicalBusy(busy) {
  canonicalState.reading = busy;
  $('canonical-loading').hidden = !busy;
  $('canonical-sections').setAttribute('aria-busy', String(busy));
  $('canonical-profile').disabled = busy;
  $('canonical-reload').disabled = busy || !$('canonical-profile').value;
  $('canonical-create').disabled = busy || $('canonical-create').getAttribute('aria-busy') === 'true';
}

function showCanonicalEmpty(hasProfiles) {
  canonicalState.profile = null;
  $('canonical-sections').replaceChildren();
  $('canonical-status').textContent = '';
  $('canonical-progress').hidden = true;
  $('canonical-keys').hidden = true;
  const empty = $('canonical-empty');
  empty.querySelector('h3').textContent = hasProfiles ? 'Select a profile' : 'No owned profiles yet';
  $('canonical-empty-note').textContent = hasProfiles
    ? 'Choose an owned profile to open its eight sections.'
    : 'Create an empty profile to begin. Missing values stay unknown.';
  empty.hidden = false;
  if (!hasProfiles) $('canonical-create-panel').open = true;
}

async function readCanonical(options = {}) {
  const { list = false, selected = $('canonical-profile').value, focusSection, focusAfter = false } = options;
  const request = ++canonicalState.sequence;
  const picker = $('canonical-profile');
  const retry = $('canonical-retry');
  setCanonicalBusy(true);
  retry.hidden = true;
  $('canonical-error').textContent = '';
  try {
    const profiles = list ? (await api('/api/passport/profiles')).profiles : null;
    const id = list ? selected || profiles[0]?.profile_id || '' : selected;
    const profile = id ? await api('/api/passport/profiles?profile_id=' + encodeURIComponent(id)) : null;
    if (request !== canonicalState.sequence) return;
    const openSections = canonicalState.profile?.profile_id === id
      ? [...$('canonical-sections').querySelectorAll('details[data-section][open]')].map(section => section.dataset.section)
      : null;
    if (profiles) {
      picker.replaceChildren(make('option', {value:'', text:'Choose a profile'}), ...profiles.map(item =>
        make('option', {value:item.profile_id, text: item.profile_id + ' · version ' + item.version})));
    }
    picker.value = id;
    if (profile) {
      renderCanonical(profile);
      if (openSections) {
        for (const section of $('canonical-sections').querySelectorAll('details[data-section]')) {
          if (section.dataset.section !== focusSection) section.open = openSections.includes(section.dataset.section);
        }
      }
    } else {
      showCanonicalEmpty(picker.options.length > 1);
    }
    canonicalState.retry = null;
    if (focusSection) {
      const section = $('canonical-sections').querySelector('[data-section="' + CSS.escape(focusSection) + '"]');
      focusPassport(section?.querySelector('summary') || $('canonical-title'));
    } else if (focusAfter) {
      focusPassport($('canonical-title'));
    }
  } catch (error) {
    if (request !== canonicalState.sequence) return;
    picker.value = canonicalState.profile?.profile_id || '';
    $('canonical-error').textContent = error.message + (canonicalState.profile ? ' The current profile and its drafts are still open.' : '');
    canonicalState.retry = {list, selected, focusSection, focusAfter};
    retry.hidden = false;
    if (focusSection || focusAfter) focusPassport(retry);
  } finally {
    if (request === canonicalState.sequence) setCanonicalBusy(false);
  }
}

function reloadAfterSectionDecision(id, section) {
  if ($('canonical-profile').value === id) {
    return readCanonical({selected:id, focusSection:section, focusAfter:!section});
  }
}

document.addEventListener('passport-authenticated', () => {
  $('canonical-panel').hidden = false;
  void readCanonical({list:true});
});
document.addEventListener('passport-access-lost', () => {
  canonicalState.sequence++;
  canonicalState.retry = null;
  canonicalState.creating = null;
  $('canonical-profile').replaceChildren(make('option', {value:'', text:'Choose a profile'}));
  $('canonical-create-token').value = '';
  $('canonical-error').textContent = '';
  $('canonical-retry').hidden = true;
  showCanonicalEmpty(false);
  setCanonicalBusy(false);
});
$('canonical-profile').addEventListener('change', () => readCanonical());
$('canonical-reload').addEventListener('click', () => readCanonical());
$('canonical-retry').addEventListener('click', () => readCanonical({...canonicalState.retry, focusAfter:true}));

$('canonical-sections').addEventListener('keydown', event => {
  const headers = [...$('canonical-sections').querySelectorAll('details[data-section] > summary')];
  const index = headers.indexOf(event.target);
  if (index < 0 || event.altKey || event.ctrlKey || event.metaKey) return;
  const next = {ArrowDown:(index + 1) % headers.length, ArrowUp:(index + headers.length - 1) % headers.length,
    Home:0, End:headers.length - 1}[event.key];
  if (next === undefined) return;
  event.preventDefault();
  focusPassport(headers[next]);
});

$('canonical-create').addEventListener('click', async () => {
  const button = $('canonical-create');
  const done = pendingAction(button, 'Creating profile…');
  $('canonical-error').textContent = '';
  try {
    canonicalState.creating ||= crypto.randomUUID();
    const result = await api('/api/passport/profiles/create', {
      method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({operation_key:canonicalState.creating, typed_token:$('canonical-create-token').value}),
    });
    canonicalState.creating = null;
    $('canonical-create-token').value = '';
    announcePassport('Empty profile created.');
    await readCanonical({list:true, selected:result.profile_id, focusAfter:true});
  } catch (error) {
    $('canonical-error').textContent = error.message;
    focusPassport($('canonical-create-token'));
  } finally {
    done();
    setCanonicalBusy(canonicalState.reading);
  }
});
